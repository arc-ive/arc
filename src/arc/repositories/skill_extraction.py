"""SQL for skill extraction: what was already read, and contradictions between documents."""

import json
import uuid
from typing import Optional

from arc.db.connection import ArcDatabase

_CONFLICT = "id, topic, status, skill_id, sides, found_at, resolved_at, resolved_by, note"


def _conflict(row) -> dict:
    return {**dict(row), "sides": json.loads(row["sides"])}


class PostgreSQLSkillExtractionRepository:
    def __init__(self, db: ArcDatabase):
        self.db = db

    async def get_run(self, tenant_id: str, source_key: str) -> Optional[tuple[str, dict]]:
        """The job that last read these document versions, and what came of it."""
        async with self.db.transaction() as conn:
            row = await conn.fetchrow(
                "SELECT job_id, result FROM skill_extraction_runs "
                "WHERE tenant_id = $1 AND source_key = $2",
                tenant_id,
                source_key,
            )
        return (row["job_id"], json.loads(row["result"])) if row else None

    async def save_run(self, tenant_id: str, source_key: str, job_id: str, result: dict) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO skill_extraction_runs (tenant_id, source_key, job_id, result)
                VALUES ($1, $2, $3, $4::jsonb)
                ON CONFLICT (tenant_id, source_key) DO UPDATE
                SET job_id = EXCLUDED.job_id, result = EXCLUDED.result, finished_at = now()
                """,
                tenant_id,
                source_key,
                job_id,
                json.dumps(result),
            )

    async def add_conflict(
        self, tenant_id: str, topic: str, skill_id: Optional[str], sides: list, fingerprint: str
    ) -> None:
        """Store a contradiction once, also when a person already resolved it."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO skill_conflicts (id, tenant_id, topic, skill_id, sides, fingerprint)
                VALUES ($1, $2, $3, $4, $5::jsonb, $6)
                ON CONFLICT (tenant_id, fingerprint) DO NOTHING
                """,
                str(uuid.uuid4()),
                tenant_id,
                topic,
                skill_id,
                json.dumps(sides),
                fingerprint,
            )

    async def known_conflicts(self, tenant_id: str, fingerprints: list[str]) -> set[str]:
        async with self.db.transaction() as conn:
            rows = await conn.fetch(
                "SELECT fingerprint FROM skill_conflicts "
                "WHERE tenant_id = $1 AND fingerprint = ANY($2::varchar[])",
                tenant_id,
                fingerprints,
            )
        return {row["fingerprint"] for row in rows}

    async def list_conflicts(self, tenant_id: str, limit: int, offset: int) -> tuple:
        """Open contradictions first, newest first, and the total count."""
        async with self.db.transaction() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM skill_conflicts WHERE tenant_id = $1", tenant_id
            )
            rows = await conn.fetch(
                f"""
                SELECT {_CONFLICT} FROM skill_conflicts WHERE tenant_id = $1
                ORDER BY status = 'resolved', found_at DESC, id LIMIT $2 OFFSET $3
                """,
                tenant_id,
                limit,
                offset,
            )
        return [_conflict(row) for row in rows], total

    async def resolve_conflict(
        self, tenant_id: str, conflict_id: str, user_id: str, note: str
    ) -> Optional[dict]:
        """Close an open contradiction. ``None`` when there is no open one with this id."""
        async with self.db.transaction() as conn:
            row = await conn.fetchrow(
                f"""
                UPDATE skill_conflicts SET status = 'resolved', resolved_at = now(),
                    resolved_by = $3, note = $4
                WHERE tenant_id = $1 AND id = $2 AND status = 'open'
                RETURNING {_CONFLICT}
                """,
                tenant_id,
                conflict_id,
                user_id,
                note,
            )
        return _conflict(row) if row else None
