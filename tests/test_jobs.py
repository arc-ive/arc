"""Background jobs against a real PostgreSQL."""

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from arc.api.context import app_context
from arc.db.scope import platform_scope
from arc.domain.models import Membership, Tenant, User
from arc.main import app
from arc.repositories.jobs import PostgreSQLJobRepository
from arc.security.models import ApplicationRole
from arc.services.jobs import DoNotRetry, JobError, JobService
from tests.conftest import run_jobs

# Captured at import: the suite switches the background worker off.
_START_WORKER = JobService.start


class _Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
async def clean_jobs(db):
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM jobs")


@pytest.fixture
async def tenants(repositories):
    repo = repositories[0]
    made = [await repo.create(Tenant(id=f"job-{uuid.uuid4().hex}", name="J")) for _ in range(2)]
    yield [tenant.id for tenant in made]
    for tenant in made:
        await repo.delete(tenant.id)


def _service(db, clock, handler=None, **kwargs):
    service = JobService(PostgreSQLJobRepository(db), clock=clock, jitter=lambda: 0, **kwargs)
    if handler:
        service.register("test", handler)
    return service


async def _status(service, job):
    return await service.repository.get(job.tenant_id, job.id)


async def test_two_workers_never_run_one_job_twice(db, clean_jobs, tenants):
    ran = []

    async def handler(job):
        ran.append(job.id)

    clock = _Clock()
    first, second = _service(db, clock, handler), _service(db, clock, handler)
    ids = {(await first.enqueue("test", tenant_id=tenants[0])).id for _ in range(20)}

    async def drain(service):
        while job := await service.claim():
            await service.execute(job)

    await asyncio.gather(drain(first), drain(second), drain(first), drain(second))
    assert sorted(ran) == sorted(ids)


async def test_a_dead_workers_job_is_taken_over_and_its_late_result_ignored(
    db, clean_jobs, tenants
):
    clock = _Clock()
    service = _service(db, clock)
    await service.enqueue("test", tenant_id=tenants[0], max_attempts=2)
    dead = await service.claim()
    assert await service.claim() is None

    clock.advance(61)
    taken = await service.claim()
    assert (taken.id, taken.attempts) == (dead.id, 2)
    await service.repository.finish(dead, clock())
    assert (await _status(service, taken)).status == "running"

    # The last attempt was also lost: no third one.
    clock.advance(61)
    assert await service.claim() is None
    job = await _status(service, taken)
    assert (job.status, job.error_kind) == ("failed", "worker_lost")


async def test_retries_back_off_then_fail(db, clean_jobs, tenants):
    async def handler(job):
        raise RuntimeError("boom")

    clock = _Clock()
    service = _service(db, clock, handler)
    queued = await service.enqueue("test", tenant_id=tenants[0], max_attempts=3)
    for delay in (10, 20):
        await service.execute(await service.claim())
        job = await _status(service, queued)
        assert (job.status, job.run_at) == ("queued", clock() + timedelta(seconds=delay))
        clock.advance(delay - 1)
        assert await service.claim() is None
        clock.advance(1)
    await service.execute(await service.claim())
    job = await _status(service, queued)
    assert (job.status, job.attempts, job.error_kind) == ("failed", 3, "internal_error")


@pytest.mark.parametrize("kind,error_kind", [("test", "no_point"), ("nobody", "unknown_kind")])
async def test_do_not_retry_and_unknown_kind_fail_at_once(
    db, clean_jobs, tenants, kind, error_kind
):
    async def handler(job):
        raise DoNotRetry("no_point")

    service = _service(db, _Clock(), handler)
    queued = await service.enqueue(kind, tenant_id=tenants[0])
    await service.execute(await service.claim())
    job = await _status(service, queued)
    assert (job.status, job.attempts, job.error_kind) == ("failed", 1, error_kind)


async def test_a_handler_can_say_when_to_come_back(db, clean_jobs, tenants):
    clock = _Clock()
    midnight = clock() + timedelta(hours=9)

    async def handler(job):
        raise JobError("ai_limit_reached", retry_at=midnight)

    service = _service(db, clock, handler)
    queued = await service.enqueue("test", tenant_id=tenants[0])
    await service.execute(await service.claim())

    job = await _status(service, queued)
    assert (job.status, job.run_at) == ("queued", midnight)


async def test_a_key_is_queued_once_while_waiting(db, clean_jobs, tenants):
    service = _service(db, _Clock())
    a, b = tenants
    first = await service.enqueue("test", tenant_id=a, unique_key="k")
    assert (await service.enqueue("test", tenant_id=a, unique_key="k")).id == first.id
    assert (await service.enqueue("test", tenant_id=b, unique_key="k")).id != first.id
    await service.claim()
    await service.claim()
    # Running is no longer waiting.
    assert (await service.enqueue("test", tenant_id=a, unique_key="k")).id != first.id


async def test_a_recurring_job_is_queued_again_even_after_failing(db, clean_jobs):
    ran = []

    async def handler(job):
        ran.append(1)
        raise RuntimeError("database away")

    clock = _Clock()
    service = _service(db, clock, handler)
    first = await service.enqueue("test", tenant_id=None, repeat_seconds=60)
    await service.execute(await service.claim())
    assert await service.claim() is None
    # Another process starting does not add a second copy, running or not.
    clock.advance(60)
    running = await service.claim()
    assert (await service.enqueue("test", tenant_id=None, repeat_seconds=60)).id == first.id
    await service.execute(running)
    assert len(ran) == 2
    # Asking for the same key without an interval does not end the schedule.
    again = await service.enqueue("test", tenant_id=None, unique_key="test")
    assert (again.id, again.repeat_seconds) == (first.id, 60)


async def test_one_companys_backlog_does_not_starve_another(db, clean_jobs, tenants):
    order = []

    async def handler(job):
        order.append(job.tenant_id)

    clock = _Clock()
    service = _service(db, clock, handler)
    big, small = tenants
    for _ in range(30):
        await service.enqueue("test", tenant_id=big)
    clock.advance(1)
    await service.enqueue("test", tenant_id=small)
    # One at a time, the worst case: nothing is ever running when the next is picked.
    for _ in range(2):
        await service.execute(await service.claim())
        clock.advance(1)
    assert order == [big, small]


async def test_stop_releases_an_unfinished_job(db, clean_jobs, tenants):
    started = asyncio.Event()

    async def handler(job):
        started.set()
        await asyncio.sleep(60)

    service = _service(db, _Clock(), handler, shutdown_grace=0.1)
    _START_WORKER(service)
    queued = await service.enqueue("test", tenant_id=tenants[0])
    await asyncio.wait_for(started.wait(), 5)
    await service.stop()
    job = await _status(service, queued)
    assert (job.status, job.attempts) == ("queued", 0)


def test_the_app_shuts_down_cleanly_with_a_job_running(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(JobService, "start", _START_WORKER)
    started = []

    async def slow(job):
        started.append(job.id)
        await asyncio.sleep(60)

    with TestClient(app) as client:
        jobs = app_context.job_service
        jobs._shutdown_grace = 0.1
        jobs.register("slow", slow)

        async def queue():
            with platform_scope():
                await jobs.enqueue("slow", tenant_id=None)

        client.portal.call(queue)
        deadline = time.monotonic() + 10
        while not started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started
        before = time.monotonic()
    assert time.monotonic() - before < 10


@pytest.fixture
async def outsider(repositories):
    """A second company with its own administrator."""
    tenant_repo, user_repo, membership_repo = repositories
    tenant = await tenant_repo.create(Tenant(id=f"job-{uuid.uuid4().hex}", name="Other"))
    user = await user_repo.create(
        User(id=f"job-{uuid.uuid4().hex}", email=f"{uuid.uuid4().hex}@example.com", username="o")
    )
    membership = await membership_repo.create(
        Membership(id=f"job-{uuid.uuid4().hex}", user_id=user.id, tenant_id=tenant.id)
    )
    yield tenant, user
    await membership_repo.delete(membership.id)
    await user_repo.delete(user.id)
    await tenant_repo.delete(tenant.id)


def _upload(client, tenant_id, headers, content=b"Employees receive 26 days of leave."):
    return client.post(
        f"/tenants/{tenant_id}/knowledge/upload",
        files={"file": ("leave.txt", content, "text/plain")},
        data={"source": "policy"},
        headers=headers,
    )


async def _uploads_stored(db, job_id):
    async with db._connection_pool.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM job_uploads WHERE job_id = $1", job_id)


async def test_an_upload_runs_as_a_job_and_the_file_is_deleted(
    client, db, clean_jobs, seeded, outsider, make_token, authorization_override
):
    tenant, user, _ = seeded
    other, other_user = outsider
    authorization_override(
        {
            user.id: ApplicationRole.COMPANY_ADMINISTRATOR,
            other_user.id: ApplicationRole.COMPANY_ADMINISTRATOR,
        }
    )
    headers = {"Authorization": f"Bearer {make_token(user.id)}"}
    other_headers = {"Authorization": f"Bearer {make_token(other_user.id)}"}

    accepted = _upload(client, tenant.id, headers, b"Mail jane@example.com about leave.")
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["job_id"]
    assert await _uploads_stored(db, job_id) == 1
    run_jobs(client)

    job = client.get(f"/tenants/{tenant.id}/jobs/{job_id}", headers=headers).json()
    assert job["status"] == "succeeded", job
    document = client.get(
        f"/tenants/{tenant.id}/knowledge/{job['result']['document_id']}", headers=headers
    ).json()
    assert "about leave" in document["content"]
    assert "jane@example.com" not in document["content"]
    assert await _uploads_stored(db, job_id) == 0

    # Another company can neither read nor retry it.
    base = f"/tenants/{other.id}/jobs"
    assert client.get(f"{base}/{job_id}", headers=other_headers).status_code == 404
    assert client.post(f"{base}/{job_id}/retry", headers=other_headers).status_code == 404
    assert client.get(base, headers=other_headers).json()["items"] == []
    assert client.get(f"/tenants/{tenant.id}/jobs", headers=other_headers).status_code == 403


async def test_one_company_cannot_queue_files_without_end(
    client, clean_jobs, seeded, make_token, authorization_override, monkeypatch
):
    monkeypatch.setattr("arc.api.routes.knowledge.MAX_WAITING_UPLOADS", 1)
    tenant, user, _ = seeded
    authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
    headers = {"Authorization": f"Bearer {make_token(user.id)}"}

    assert _upload(client, tenant.id, headers, b"First file.").status_code == 202
    assert _upload(client, tenant.id, headers, b"Second file.").status_code == 429


async def test_prune_forgets_only_jobs_that_ended_long_ago(db, clean_jobs, tenants):
    clock = _Clock()
    service = _service(db, clock, handler=lambda job: asyncio.sleep(0))
    ended = await service.enqueue("test", tenant_id=tenants[0])
    await service.execute(await service.claim())
    clock.advance(100)
    recent = await service.enqueue("test", tenant_id=tenants[0])
    await service.execute(await service.claim())
    waiting = await service.enqueue("test", tenant_id=tenants[0])

    await service.repository.prune(clock() - timedelta(seconds=50))

    assert await _status(service, ended) is None
    assert (await _status(service, recent)).status == "succeeded"
    assert (await _status(service, waiting)).status == "queued"


async def test_without_the_company_wide_read_a_person_sees_only_their_own_jobs(
    client, db, clean_jobs, seeded, make_token, authorization_override
):
    tenant, user, _ = seeded
    service = JobService(PostgreSQLJobRepository(db))
    mine = await service.enqueue("test", tenant_id=tenant.id, created_by=user.id)
    await service.enqueue("test", tenant_id=tenant.id, created_by="someone-else")
    authorization_override({user.id: ApplicationRole.EMPLOYEE})
    headers = {"Authorization": f"Bearer {make_token(user.id)}"}

    listed = client.get(f"/tenants/{tenant.id}/jobs", headers=headers).json()
    assert [job["id"] for job in listed["items"]] == [mine.id]


async def test_a_removed_members_job_does_not_run(
    client, db, clean_jobs, seeded, repositories, make_token, authorization_override
):
    tenant, user, membership = seeded
    authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
    headers = {"Authorization": f"Bearer {make_token(user.id)}"}
    job_id = _upload(client, tenant.id, headers).json()["job_id"]
    await repositories[2].delete(membership.id)
    run_jobs(client)

    job = await PostgreSQLJobRepository(db).get(tenant.id, job_id)
    assert (job.status, job.error_kind) == ("failed", "not_permitted")
    assert await _uploads_stored(db, job_id) == 0
    async with db._connection_pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT count(*) FROM knowledge_documents WHERE tenant_id = $1", tenant.id
        )
    assert stored == 0


@pytest.mark.parametrize(
    "role,outcome",
    [
        (ApplicationRole.COMPANY_ADMINISTRATOR, ("succeeded", None)),
        (ApplicationRole.EMPLOYEE, ("failed", "not_permitted")),
    ],
)
async def test_the_stored_role_decides_when_the_job_runs(
    client, db, clean_jobs, seeded, make_token, authorization_override, role, outcome
):
    tenant, user, membership = seeded
    authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
    headers = {"Authorization": f"Bearer {make_token(user.id)}"}
    job_id = _upload(client, tenant.id, headers).json()["job_id"]
    async with db._connection_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memberships SET application_role = $2 WHERE id = $1", membership.id, role.value
        )
    # Without the override the worker reads the role from the database.
    app.dependency_overrides.clear()
    run_jobs(client)

    job = await PostgreSQLJobRepository(db).get(tenant.id, job_id)
    assert (job.status, job.error_kind) == outcome


async def test_a_sync_runs_as_a_job_and_a_failed_one_can_be_retried(
    client, clean_jobs, seeded, make_token, authorization_override
):
    tenant, user, _ = seeded
    authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
    headers = {"Authorization": f"Bearer {make_token(user.id)}"}
    connectors = f"/tenants/{tenant.id}/connectors"
    connector_id = client.post(
        connectors,
        headers=headers,
        json={"provider": "github", "name": "n", "target": "example/acme"},
    ).json()["id"]
    sync = f"{connectors}/{connector_id}/sync"
    state = lambda: client.get(connectors, headers=headers).json()["items"][0]["sync"]  # noqa: E731

    job_id = client.post(sync, headers=headers).json()["job_id"]
    assert client.post(sync, headers=headers).json()["job_id"] == job_id
    assert state()["running"] is True
    run_jobs(client)
    assert state() == {
        "running": False,
        "last_success_at": None,
        "last_error": "No credential is configured for this connector.",
    }

    os.environ["CONNECTOR_CREDENTIALS"] = json.dumps({tenant.id: {"github": "dev-token"}})
    try:
        retried = client.post(f"/tenants/{tenant.id}/jobs/{job_id}/retry", headers=headers)
        assert retried.status_code == 200, retried.text
        run_jobs(client)
    finally:
        os.environ.pop("CONNECTOR_CREDENTIALS", None)

    job = client.get(f"/tenants/{tenant.id}/jobs/{job_id}", headers=headers).json()
    assert (job["status"], job["result"]) == ("succeeded", {"items_fetched": 3})
    assert state()["last_error"] is None and state()["last_success_at"]


def test_the_app_schedules_the_sweeps_once_and_they_run(clean_jobs, client):
    run_jobs(client)

    async def scheduled():
        pool = app_context.job_service.repository.db._connection_pool
        with platform_scope():
            async with pool.acquire() as conn:
                return await conn.fetch(
                    "SELECT kind, status, error_kind, run_at > now() AS later "
                    "FROM jobs WHERE tenant_id IS NULL ORDER BY kind"
                )

    rows = [dict(row) for row in client.portal.call(scheduled)]
    done = {"status": "queued", "error_kind": None, "later": True}
    assert rows == [
        {"kind": "approvals.expire", **done},
        {"kind": "jobs.prune", **done},
        {"kind": "knowledge.reindex", **done},
        {"kind": "webhooks.retry", **done},
    ]
