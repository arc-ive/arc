"""SQL for background jobs.

Reads and retries take a tenant id. ``claim``, ``renew``, ``finish`` and
``release`` belong to the worker, which serves every company.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from arc.db.connection import ArcDatabase
from arc.domain.models import Job

_COLUMNS = (
    "id, tenant_id, kind, payload, result, status, attempts, max_attempts, run_at, "
    "error_kind, unique_key, repeat_seconds, created_by, created_at, updated_at, lock_token"
)

# A job going back to the queue drops its key if a newer one is already waiting with it.
_FREE_KEY = """CASE WHEN repeat_seconds IS NULL AND EXISTS (
    SELECT 1 FROM jobs other WHERE other.status = 'queued' AND other.unique_key = jobs.unique_key
      AND COALESCE(other.tenant_id, '') = COALESCE(jobs.tenant_id, '')
) THEN NULL ELSE unique_key END"""


@dataclass(frozen=True)
class JobUpload:
    """A file waiting to be ingested."""

    data: bytes
    filename: Optional[str]
    source: str
    provenance: str
    external_id: Optional[str]


def _job(row) -> Job:
    values = dict(row)
    values["payload"] = json.loads(values["payload"])
    values["result"] = json.loads(values["result"]) if values["result"] else None
    return Job(**values)


class PostgreSQLJobRepository:
    def __init__(self, db: ArcDatabase):
        self.db = db

    async def add(
        self,
        *,
        kind: str,
        tenant_id: Optional[str],
        payload: dict,
        created_by: Optional[str],
        unique_key: Optional[str],
        run_at: datetime,
        now: datetime,
        max_attempts: int,
        repeat_seconds: Optional[int],
        upload: Optional[JobUpload],
    ) -> Job:
        """Queue a job, or return the one already waiting under ``unique_key``."""
        while True:
            async with self.db.transaction() as conn:
                row = await conn.fetchrow(
                    f"""
                    INSERT INTO jobs (id, tenant_id, kind, payload, created_by, unique_key,
                        run_at, created_at, updated_at, max_attempts, repeat_seconds)
                    VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8, $8, $9, $10)
                    ON CONFLICT DO NOTHING
                    RETURNING {_COLUMNS}
                    """,
                    str(uuid.uuid4()),
                    tenant_id,
                    kind,
                    json.dumps(payload),
                    created_by,
                    unique_key,
                    run_at,
                    now,
                    max_attempts,
                    repeat_seconds,
                )
                if row is not None:
                    if upload is not None:
                        await conn.execute(
                            "INSERT INTO job_uploads (job_id, tenant_id, data, filename, "
                            "source, provenance, external_id) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                            row["id"],
                            tenant_id,
                            upload.data,
                            upload.filename,
                            upload.source,
                            upload.provenance,
                            upload.external_id,
                        )
                    return _job(row)
                # A process that starts runs its schedules now, not one interval later.
                row = await conn.fetchrow(
                    f"""
                    UPDATE jobs SET repeat_seconds = COALESCE($3::int, repeat_seconds),
                        run_at = CASE WHEN $3::int IS NULL THEN run_at
                                      ELSE LEAST(run_at, $4) END
                    WHERE COALESCE(tenant_id, '') = COALESCE($1, '') AND unique_key = $2
                      AND (status = 'queued' OR repeat_seconds IS NOT NULL)
                    RETURNING {_COLUMNS}
                    """,
                    tenant_id,
                    unique_key,
                    repeat_seconds,
                    run_at,
                )
                if row is not None:
                    return _job(row)
            # The waiting job was claimed between the two statements: queue a new one.

    async def claim(self, now: datetime, lease_seconds: float) -> Optional[Job]:
        """Take one due job, or one whose worker stopped renewing its lock.

        The company served longest ago goes first, so a long queue cannot starve
        the others. shortcut: ranks every due row, keep a per-tenant table if
        queues reach tens of thousands.
        """
        async with self.db.transaction() as conn:
            # A lost worker that used the last attempt does not get another.
            lost = await conn.fetch(
                """
                UPDATE jobs SET status = 'failed', error_kind = 'worker_lost',
                    lock_token = NULL, locked_until = NULL, updated_at = $1
                WHERE status = 'running' AND locked_until < $1
                  AND attempts >= max_attempts AND repeat_seconds IS NULL
                RETURNING id
                """,
                now,
            )
            if lost:
                await conn.execute(
                    "DELETE FROM job_uploads WHERE job_id = ANY($1::varchar[])",
                    [row["id"] for row in lost],
                )
            row = await conn.fetchrow(
                f"""
                WITH next AS (
                    SELECT j.id AS next_id FROM jobs j
                    WHERE (j.status = 'queued' AND j.run_at <= $1)
                       OR (j.status = 'running' AND j.locked_until < $1)
                    ORDER BY (SELECT max(s.started_at) FROM jobs s
                              WHERE COALESCE(s.tenant_id, '') = COALESCE(j.tenant_id, ''))
                             NULLS FIRST, j.run_at, j.created_at
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE jobs SET status = 'running', attempts = attempts + 1, started_at = $1,
                    locked_until = $2, lock_token = $3, updated_at = $1
                FROM next WHERE jobs.id = next.next_id
                RETURNING {_COLUMNS}
                """,
                now,
                now + timedelta(seconds=lease_seconds),
                str(uuid.uuid4()),
            )
            return _job(row) if row else None

    async def renew(self, job: Job, locked_until: datetime) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE jobs SET locked_until = $3 WHERE id = $1 AND lock_token = $2",
                job.id,
                job.lock_token,
                locked_until,
            )

    async def finish(
        self,
        job: Job,
        now: datetime,
        *,
        error_kind: Optional[str] = None,
        result: Optional[dict] = None,
        retry_at: Optional[datetime] = None,
    ) -> None:
        """Record an outcome. A worker that lost its lock changes nothing."""
        attempts = job.attempts
        run_at = job.run_at
        if retry_at is not None:
            status, run_at = "queued", retry_at
        elif job.repeat_seconds is not None:
            status, run_at, attempts = "queued", now + timedelta(seconds=job.repeat_seconds), 0
        else:
            status = "failed" if error_kind else "succeeded"
        async with self.db.transaction() as conn:
            done = await conn.fetchrow(
                f"""
                UPDATE jobs SET status = $3::varchar, run_at = $4, attempts = $5, error_kind = $6,
                    result = $7::jsonb, updated_at = $8, lock_token = NULL, locked_until = NULL,
                    unique_key = CASE WHEN $3::varchar = 'queued'
                        THEN {_FREE_KEY} ELSE unique_key END
                WHERE id = $1 AND lock_token = $2
                RETURNING id
                """,
                job.id,
                job.lock_token,
                status,
                run_at,
                attempts,
                error_kind,
                json.dumps(result) if result is not None else None,
                now,
            )
            if done and status != "queued":
                await conn.execute("DELETE FROM job_uploads WHERE job_id = $1", job.id)

    async def release(self, job: Job, now: datetime) -> None:
        """Hand back an unfinished job at shutdown without spending an attempt."""
        async with self.db.transaction() as conn:
            await conn.execute(
                f"""
                UPDATE jobs SET status = 'queued', attempts = attempts - 1, updated_at = $3,
                    lock_token = NULL, locked_until = NULL, unique_key = {_FREE_KEY}
                WHERE id = $1 AND lock_token = $2
                """,
                job.id,
                job.lock_token,
                now,
            )

    async def waiting_uploads(self, tenant_id: str) -> int:
        async with self.db._connection_pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT COUNT(*) FROM job_uploads WHERE tenant_id = $1", tenant_id
            )

    async def prune(self, before: datetime) -> None:
        """Forget jobs that ended before ``before``."""
        async with self.db.transaction() as conn:
            await conn.execute(
                "DELETE FROM jobs WHERE status IN ('succeeded', 'failed') AND updated_at < $1",
                before,
            )

    async def get_upload(self, tenant_id: str, job_id: str) -> Optional[JobUpload]:
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT data, filename, source, provenance, external_id FROM job_uploads "
                "WHERE job_id = $1 AND tenant_id = $2",
                job_id,
                tenant_id,
            )
            return JobUpload(**dict(row)) if row else None

    async def get(
        self, tenant_id: str, job_id: str, created_by: Optional[str] = None
    ) -> Optional[Job]:
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM jobs WHERE id = $1 AND tenant_id = $2 "
                "AND ($3::varchar IS NULL OR created_by = $3)",
                job_id,
                tenant_id,
                created_by,
            )
            return _job(row) if row else None

    async def list_recent(
        self, tenant_id: str, created_by: Optional[str], limit: int, offset: int
    ) -> tuple[list[Job], int]:
        where = "WHERE tenant_id = $1 AND ($2::varchar IS NULL OR created_by = $2)"
        async with self.db._connection_pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT COUNT(*) FROM jobs {where}", tenant_id, created_by)
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM jobs {where} "
                "ORDER BY created_at DESC, id LIMIT $3 OFFSET $4",
                tenant_id,
                created_by,
                limit,
                offset,
            )
            return [_job(row) for row in rows], total

    async def retry(
        self, tenant_id: str, job_id: str, user_id: str, now: datetime
    ) -> Optional[Job]:
        """Queue a failed job again, now run on behalf of ``user_id``."""
        async with self.db.transaction() as conn:
            row = await conn.fetchrow(
                f"""
                UPDATE jobs SET status = 'queued', attempts = 0, run_at = $4, updated_at = $4,
                    created_by = $3, error_kind = NULL, unique_key = {_FREE_KEY}
                WHERE id = $1 AND tenant_id = $2 AND status = 'failed'
                RETURNING {_COLUMNS}
                """,
                job_id,
                tenant_id,
                user_id,
                now,
            )
            return _job(row) if row else None
