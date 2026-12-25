"""Postgres refuses cross-tenant reads and writes even when a query forgets its tenant filter."""

import asyncio
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from conftest import DATABASE_URL

from arc.api.middleware import RequestTelemetryMiddleware
from arc.db.connection import ArcDatabase
from arc.db.scope import (
    _scope,
    apply_scope,
    enter_tenant_scope,
    no_scope,
    platform_scope,
    tenant_scope,
)
from arc.domain.models import ConnectorConfig, ConnectorProvider, ConnectorStatus
from arc.repositories.approvals import PostgreSQLApprovalRequestRepository
from arc.repositories.connectors import PostgreSQLConnectorRepository
from arc.repositories.jobs import PostgreSQLJobRepository
from arc.repositories.retrieval import PostgreSQLKnowledgeChunkRepository
from arc.repositories.webhook_events import PostgreSQLWebhookEventRepository
from arc.security.authorization import KNOWLEDGE_READ
from arc.security.dependencies import require_permission
from arc.security.models import ApplicationRole
from arc.services.approvals import HumanApprovalService
from arc.services.embeddings import DeterministicEmbeddingProvider
from arc.services.jobs import JobService
from arc.services.retrieval import RetrievalService
from arc.services.webhook_pipeline import sweep_webhooks

# Captured at import: the suite switches the background worker off.
_START_WORKER = JobService.start


@pytest.fixture
async def tenants(db):
    """Two companies, each with one member, connector, due webhook event and lapsed approval."""
    ids = [f"rls-{label}-{uuid.uuid4().hex[:8]}" for label in ("a", "b")]
    async with db._connection_pool.acquire() as conn:
        for tenant in ids:
            await conn.execute("INSERT INTO tenants (id, name) VALUES ($1, $1)", tenant)
            await conn.execute("INSERT INTO users (id, email) VALUES ($1, $1)", tenant)
            await conn.execute(
                "INSERT INTO memberships (id, user_id, tenant_id) VALUES ($1, $1, $1)", tenant
            )
            await conn.execute(
                "INSERT INTO connector_configs (id, tenant_id, provider, name)"
                " VALUES ($1, $1, 'github', 'n')",
                tenant,
            )
            await conn.execute(
                "INSERT INTO knowledge_documents (id, tenant_id, source, provenance, content)"
                " VALUES ('d-' || $1, $1, 'policy', 'p', 'Annual leave')",
                tenant,
            )
            await conn.execute(
                "INSERT INTO webhook_events (id, tenant_id, endpoint_id, event_id, event_type,"
                " status, next_retry_at) VALUES ($1, $1, 'e', $1, 'x', 'retrying', now())",
                tenant,
            )
            await conn.execute(
                "INSERT INTO approval_requests (id, tenant_id, requester_user_id, tool_name,"
                " tool_version, risk_level, input_summary, arguments_digest, created_at,"
                " expires_at) VALUES ($1, $1, 'u', 't', '1', 'high', '{}', repeat('a', 64),"
                " now() - interval '2 hours', now() - interval '1 hour')",
                tenant,
            )
    yield ids
    async with db._connection_pool.acquire() as conn:
        await conn.execute("DELETE FROM tenants WHERE id = ANY($1)", ids)
        await conn.execute("DELETE FROM users WHERE id = ANY($1)", ids)


async def _restricted(pool_max: int = 1) -> ArcDatabase:
    database = ArcDatabase(DATABASE_URL, pool_min=1, pool_max=pool_max, row_level_security=True)
    await database.connect()
    return database


@pytest.fixture
async def restricted():
    """The database as the application opens it, on one connection that every test step reuses."""
    database = await _restricted()
    yield database
    await database.disconnect()


async def _fetch(database, sql, *args):
    async with database._connection_pool.acquire() as conn:
        return [row[0] for row in await conn.fetch(sql, *args)]


async def _refused(conn, sql):
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        async with conn.transaction():
            await conn.execute(sql)


async def test_every_table_is_isolated(db):
    """Reads the tables from the catalog, so a later table without a policy fails here."""
    async with db._connection_pool.acquire() as conn:
        unprotected = await conn.fetch(
            "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
            " AND relkind IN ('r', 'p') AND NOT relrowsecurity"
        )
        assert [row["relname"] for row in unprotected] == ["schema_migrations"]

        tables = [
            row["name"]
            for row in await conn.fetch(
                "SELECT quote_ident(table_name) AS name FROM information_schema.columns"
                " JOIN information_schema.tables USING (table_schema, table_name)"
                " WHERE table_schema = 'public' AND column_name = 'tenant_id'"
                " AND table_type = 'BASE TABLE'"
            )
        ]
        assert "skills" in tables

        # Without constraints, one INSERT fits every table. All of it is rolled back.
        transaction = conn.transaction()
        await transaction.start()
        try:
            for table in tables:
                for row in await conn.fetch(
                    "SELECT quote_ident(conname) AS name FROM pg_constraint"
                    " WHERE conrelid = $1::text::regclass",
                    table,
                ):
                    await conn.execute(
                        f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {row['name']} CASCADE"
                    )
                for row in await conn.fetch(
                    "SELECT quote_ident(attname) AS name FROM pg_attribute WHERE attnotnull"
                    " AND attidentity = '' AND attnum > 0 AND attrelid = $1::text::regclass",
                    table,
                ):
                    await conn.execute(f"ALTER TABLE {table} ALTER {row['name']} DROP NOT NULL")
                await conn.execute(f"DELETE FROM {table}")
                await conn.execute(f"INSERT INTO {table} (tenant_id) VALUES ('a'), ('b'), (NULL)")

            await conn.execute("SET LOCAL ROLE arc_app")
            for table in tables:
                with no_scope():
                    await apply_scope(conn)
                assert await conn.fetch(f"SELECT * FROM {table}") == [], table
                assert await conn.execute(f"DELETE FROM {table}") == "DELETE 0", table
                await _refused(conn, f"INSERT INTO {table} (tenant_id) VALUES ('a')")
                await _refused(conn, f"INSERT INTO {table} (tenant_id) VALUES (NULL)")

                with tenant_scope("a"):
                    await apply_scope(conn)
                seen = await conn.fetch(f"SELECT * FROM {table}")
                assert [row["tenant_id"] for row in seen] == ["a"], table
                await _refused(conn, f"INSERT INTO {table} (tenant_id) VALUES ('b')")
                await _refused(conn, f"UPDATE {table} SET tenant_id = 'b'")
                assert await conn.execute(f"DELETE FROM {table}") == "DELETE 1", table
                await conn.execute(f"INSERT INTO {table} (tenant_id) VALUES ('a')")

                with platform_scope():
                    await apply_scope(conn)
                await conn.execute(f"INSERT INTO {table} (tenant_id) VALUES ('b')")
                assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 4, table
        finally:
            await transaction.rollback()


async def test_tables_without_a_tenant_id(db, restricted, tenants):
    a, _ = tenants
    async with db._connection_pool.acquire() as conn:
        await conn.execute("INSERT INTO platform_capabilities (capability_id) VALUES ('rls')")
        await conn.execute(
            "INSERT INTO sessions (id, user_id, csrf_token, expires_at)"
            " VALUES ($1, $1, 'x', now() + interval '1 hour')",
            a,
        )

    for table in ("tenants", "users", "sessions"):
        assert await _fetch(restricted, f"SELECT id FROM {table}") == [], table
        with platform_scope():
            assert a in await _fetch(restricted, f"SELECT id FROM {table}"), table

    with tenant_scope(a):
        assert await _fetch(restricted, "SELECT id FROM tenants") == [a]
        assert await _fetch(restricted, "SELECT id FROM users") == [a]
        assert await _fetch(restricted, "SELECT id FROM sessions") == []
        assert await _fetch(restricted, "SELECT capability_id FROM platform_capabilities") == [
            "rls"
        ]
        async with restricted._connection_pool.acquire() as conn:
            assert await conn.execute("UPDATE users SET is_platform_admin = true") == "UPDATE 0"
            assert await conn.execute("UPDATE platform_capabilities SET enabled = true") == (
                "UPDATE 0"
            )
            await _refused(conn, "INSERT INTO tenants (id, name) VALUES ('rls-new', 'n')")
            await _refused(conn, "INSERT INTO platform_capabilities VALUES ('rls-new')")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("TRUNCATE skills")


async def test_the_owner_function_for_search_checks_the_scope_too(db, restricted, tenants):
    a, b = tenants
    async with db._connection_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO knowledge_chunks"
            " (id, document_id, tenant_id, content, sequence, embedding, search_vector)"
            " SELECT 'c-' || t, 'd-' || t, t, 'Annual leave', 0,"
            " array_fill(0.1, ARRAY[1024])::vector, to_tsvector('english', 'Annual leave')"
            " FROM unnest($1::text[]) AS t",
            tenants,
        )
    matching = "SELECT arc_matching_chunks($1, plainto_tsquery('english', 'leave'))"
    assert await _fetch(restricted, matching, a) == []
    with tenant_scope(a):
        assert await _fetch(restricted, matching, a) == [f"c-{a}"]
        assert await _fetch(restricted, matching, b) == []


async def test_scope_does_not_reach_the_next_user_of_a_connection(restricted, tenants):
    """RESET ALL on release clears the scope and leaves the role."""
    everything = "SELECT tenant_id FROM connector_configs"

    with pytest.raises(asyncpg.UndefinedColumnError):
        with tenant_scope(tenants[0]):
            await _fetch(restricted, "SELECT nope FROM connector_configs")
    assert await _fetch(restricted, everything) == []

    async with restricted._connection_pool.acquire() as conn:
        await conn.execute("RESET ROLE")
        await conn.execute("SELECT set_config('app.platform', 'on', false)")
        assert await conn.fetchval("SELECT current_user") == "arc_app"
    assert await _fetch(restricted, "SELECT current_user::text") == ["arc_app"]
    assert await _fetch(restricted, everything) == []

    with platform_scope(), tenant_scope(tenants[1]):
        assert await _fetch(restricted, everything) == [tenants[1]]
    with pytest.raises(ValueError):
        tenant_scope("")


@pytest.mark.parametrize("pool_max", [1, 2])
async def test_concurrent_tasks_keep_their_own_scope(tenants, pool_max):
    database = await _restricted(pool_max)

    async def work(tenant):
        with tenant_scope(tenant):
            for _ in range(5):
                rows = await _fetch(
                    database, "SELECT tenant_id FROM connector_configs, pg_sleep(0.001)"
                )
                assert rows == [tenant]

    try:
        await asyncio.gather(*(work(tenants[n % 2]) for n in range(20)))
    finally:
        await database.disconnect()


async def test_endpoint_with_a_forgotten_filter_returns_only_the_callers_tenant(
    client, db, tenants, make_token, authorization_override, monkeypatch
):
    async def unfiltered(self, tenant_id, limit, offset):
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM connector_configs")
        items = [
            ConnectorConfig(
                **{
                    **row,
                    "provider": ConnectorProvider(row["provider"]),
                    "status": ConnectorStatus(row["status"]),
                }
            )
            for row in rows
        ]
        return items, len(items)

    monkeypatch.setattr(PostgreSQLConnectorRepository, "list_for_tenant_paginated", unfiltered)
    leaked, _ = await PostgreSQLConnectorRepository(db).list_for_tenant_paginated(tenants[0], 9, 0)
    assert set(tenants) <= {item.tenant_id for item in leaked}

    authorization_override({tenants[0]: ApplicationRole.COMPANY_ADMINISTRATOR})
    response = client.get(
        f"/tenants/{tenants[0]}/connectors",
        headers={"Authorization": f"Bearer {make_token(tenants[0])}"},
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [tenants[0]]


async def test_a_request_starts_and_ends_without_a_scope():
    """Uvicorn starts a pipelined request in the context of the one before it."""
    seen = []

    async def app(scope, receive, send):
        seen.append(_scope.get())
        enter_tenant_scope("a")

    middleware = RequestTelemetryMiddleware(app, lambda: None)
    with tenant_scope("previous-request"):
        await middleware({"type": "http"}, None, None)
        assert _scope.get() == ("previous-request", "")
    assert seen == [("", "")]


def test_a_company_permission_never_opens_the_platform():
    with pytest.raises(ValueError, match="not a platform permission"):
        require_permission(KNOWLEDGE_READ)


async def test_jobs_and_sweeps_run_in_the_scope_of_their_tenant(db, tenants, monkeypatch):
    database = await _restricted(pool_max=2)
    everything = "SELECT id FROM connector_configs WHERE id = ANY($1) ORDER BY id"
    seen = {}

    class Pipeline:
        _webhook_repository = PostgreSQLWebhookEventRepository(database)

        async def process(self, tenant_id, event_id):
            seen[event_id] = await _fetch(database, everything, tenants)

    class Chunks(PostgreSQLKnowledgeChunkRepository):
        async def documents_without_chunks(self, embedding_model):
            # Other tests leave documents behind in this database.
            found = await super().documents_without_chunks(embedding_model)
            return [document for document in found if document.tenant_id in tenants]

        async def index_document(self, document, *args):
            await super().index_document(document, *args)
            seen[document.id] = await _fetch(
                database, "SELECT DISTINCT tenant_id FROM knowledge_chunks"
            )

    retrieval = RetrievalService(
        Chunks(database), embedding_provider=DeterministicEmbeddingProvider()
    )

    async def company(job):
        seen["job"] = await _fetch(database, everything, tenants)

    async def platform(job):
        await sweep_webhooks(Pipeline())
        repository = PostgreSQLApprovalRequestRepository(database)
        await HumanApprovalService(repository).sweep_expired_approvals()
        await retrieval.rebuild_missing_chunks()
        seen["platform"] = await _fetch(database, everything, tenants)

    monkeypatch.setattr("arc.services.webhook_pipeline._get_configured_tenant_ids", lambda: tenants)
    async with db._connection_pool.acquire() as conn:
        await conn.execute("DELETE FROM jobs")
    jobs = JobService(PostgreSQLJobRepository(database))
    jobs.register("rls_company", company)
    jobs.register("rls_platform", platform)
    with tenant_scope(tenants[1]):  # whatever scope starts it, the worker serves every company
        _START_WORKER(jobs)
    try:
        with platform_scope():
            platform_job = await jobs.enqueue("rls_platform", tenant_id=None)
        # As a request does: the scope of the one that wakes the worker must not reach the jobs.
        with tenant_scope(tenants[0]):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await jobs.enqueue("rls_company", tenant_id=tenants[1])
            await jobs.enqueue("rls_company", tenant_id=tenants[0])
            async with asyncio.timeout(20):
                while not {"job", "platform"} <= seen.keys():
                    await asyncio.sleep(0.05)
        await jobs.stop()
        assert seen == {
            f"d-{tenants[0]}": [tenants[0]],
            f"d-{tenants[1]}": [tenants[1]],
            tenants[0]: [tenants[0]],
            tenants[1]: [tenants[1]],
            "job": [tenants[0]],
            "platform": sorted(tenants),
        }
        statuses = "SELECT status FROM approval_requests WHERE tenant_id = ANY($1)"
        assert await _fetch(db, statuses, tenants) == ["expired", "expired"]
        done = "SELECT status FROM jobs WHERE kind LIKE 'rls\\_%'"
        assert await _fetch(db, done) == ["succeeded", "succeeded"]
    finally:
        await database.disconnect()
        async with db._connection_pool.acquire() as conn:
            await conn.execute("DELETE FROM jobs WHERE id = $1", platform_job.id)


async def test_migrates_and_restricts_without_a_superuser(db):
    """Managed Postgres: the login owns the database but is no superuser."""
    name = f"rls_owner_{uuid.uuid4().hex[:8]}"
    parts = urlsplit(DATABASE_URL)
    host = parts.netloc.rpartition("@")[2]
    admin_url = urlunsplit(parts._replace(path=f"/{name}"))
    owner_url = urlunsplit(parts._replace(path=f"/{name}", netloc=f"{name}:x@{host}"))

    async with db._connection_pool.acquire() as conn:
        await conn.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'x'")
        await conn.execute(f"GRANT arc_app TO {name}")
        await conn.execute(f"CREATE DATABASE {name} OWNER {name}")
    try:
        admin = await asyncpg.connect(admin_url)
        await admin.execute("CREATE EXTENSION vector")
        await admin.close()

        database = ArcDatabase(owner_url, pool_min=1, pool_max=1, row_level_security=True)
        await database.ensure_schema()
        await database.connect()
        try:
            with platform_scope():
                async with database._connection_pool.acquire() as conn:
                    await conn.execute("INSERT INTO tenants (id, name) VALUES ('t', 't')")
            assert await _fetch(database, "SELECT id FROM tenants") == []
            with tenant_scope("t"):
                assert await _fetch(database, "SELECT id FROM tenants") == ["t"]
        finally:
            await database.disconnect()
    finally:
        async with db._connection_pool.acquire() as conn:
            await conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
            await conn.execute(f"DROP ROLE {name}")
