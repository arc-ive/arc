"""PostgreSQL storage of Skill runs: one row per run, in ``skill_execution_records``.

Every query filters by ``tenant_id``. The caller passes only texts that are safe to store; the
position and values of a paused run arrive encrypted.
"""

import json
from dataclasses import asdict
from typing import Optional

from arc.db.connection import ArcDatabase, NotFoundError
from arc.domain.models import SkillExecutionStatus, SkillRun, SkillRunStep, SkillStepStatus

_SELECT = """
    SELECT r.id, r.tenant_id, r.skill_id, s.name AS skill_name, r.skill_version, r.principal_id,
           r.agent_run_id, r.status, r.failure_code, r.failure_message, r.steps, r.inputs,
           r.outputs, r.metadata_json, r.created_at, r.started_at, r.completed_at
    FROM skill_execution_records r
    JOIN skills s ON s.id = r.skill_id AND s.tenant_id = r.tenant_id
"""


def _run(row) -> SkillRun:
    paused = json.loads(row["metadata_json"] or "{}")
    version = row["skill_version"]
    return SkillRun(
        id=row["id"],
        tenant_id=row["tenant_id"],
        skill_id=row["skill_id"],
        skill_name=row["skill_name"],
        # Runs from before numbered versions carry free text there.
        version=int(version) if version.isdigit() else 0,
        started_by=row["principal_id"],
        started_at=row["started_at"] or row["created_at"],
        status=SkillExecutionStatus(row["status"]),
        reason=row["failure_message"],
        error_kind=row["failure_code"],
        steps=[
            SkillRunStep(**{**step, "status": SkillStepStatus(step["status"])})
            for step in json.loads(row["steps"])
        ],
        inputs=json.loads(row["inputs"]),
        outputs=json.loads(row["outputs"]),
        agent_run_id=row["agent_run_id"],
        approval_id=paused.get("approval_id"),
        finished_at=row["completed_at"],
        state=paused.get("state"),
    )


def _stored(run: SkillRun) -> tuple:
    """The columns that change while a run goes on."""
    paused = {"approval_id": run.approval_id, "state": run.state} if run.approval_id else None
    return (
        run.status.value,
        run.finished_at,
        run.error_kind,
        run.reason,
        json.dumps([asdict(step) for step in run.steps]),
        json.dumps(run.inputs, default=str),
        json.dumps(run.outputs, default=str),
        json.dumps(paused) if paused else None,
    )


class PostgreSQLSkillExecutionRecordRepository:
    """PostgreSQL implementation of the Skill run storage."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create(self, run: SkillRun) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO skill_execution_records
                    (id, tenant_id, skill_id, skill_version, principal_id, agent_run_id,
                     started_at, created_at, status, completed_at, failure_code, failure_message,
                     steps, inputs, outputs, metadata_json)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                """,
                run.id,
                run.tenant_id,
                run.skill_id,
                str(run.version),
                run.started_by,
                run.agent_run_id,
                run.started_at,
                *_stored(run),
            )

    async def save(self, run: SkillRun) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE skill_execution_records
                SET status = $3, completed_at = $4, failure_code = $5, failure_message = $6,
                    steps = $7, inputs = $8, outputs = $9, metadata_json = $10
                WHERE id = $1 AND tenant_id = $2
                """,
                run.id,
                run.tenant_id,
                *_stored(run),
            )

    async def claim_paused(self, run_id: str, tenant_id: str, started_by: str) -> bool:
        """Take a waiting run out of its pause. Of two callers, exactly one gets it."""
        async with self.db.transaction() as conn:
            result = await conn.execute(
                """
                UPDATE skill_execution_records
                SET status = 'failed', failure_code = 'interrupted'
                WHERE id = $1 AND tenant_id = $2 AND principal_id = $3
                  AND status = 'approval_required'
                """,
                run_id,
                tenant_id,
                started_by,
            )
        return result == "UPDATE 1"

    async def get(self, run_id: str, tenant_id: str, started_by: Optional[str] = None) -> SkillRun:
        """One run. ``started_by`` hides the runs of everyone else."""
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                _SELECT
                + """
                WHERE r.id = $1 AND r.tenant_id = $2 AND ($3::text IS NULL OR r.principal_id = $3)
                """,
                run_id,
                tenant_id,
                started_by,
            )
        if row is None:
            raise NotFoundError("Skill run not found")
        return _run(row)

    async def find_paused_of_agent(self, agent_run_id: str, tenant_id: str, started_by: str) -> str:
        async with self.db._connection_pool.acquire() as conn:
            run_id = await conn.fetchval(
                """
                SELECT id FROM skill_execution_records
                WHERE agent_run_id = $1 AND tenant_id = $2 AND principal_id = $3
                  AND status = 'approval_required'
                """,
                agent_run_id,
                tenant_id,
                started_by,
            )
        if run_id is None:
            raise NotFoundError("No skill run of this agent run is waiting")
        return run_id

    async def list_paginated(
        self,
        tenant_id: str,
        limit: int,
        offset: int,
        skill_id: Optional[str] = None,
        started_by: Optional[str] = None,
    ) -> tuple:
        where = """
            WHERE r.tenant_id = $1 AND ($2::text IS NULL OR r.skill_id = $2)
              AND ($3::text IS NULL OR r.principal_id = $3)
        """
        async with self.db._connection_pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM skill_execution_records r" + where,
                tenant_id,
                skill_id,
                started_by,
            )
            rows = await conn.fetch(
                _SELECT + where + " ORDER BY r.created_at DESC, r.id LIMIT $4 OFFSET $5",
                tenant_id,
                skill_id,
                started_by,
                limit,
                offset,
            )
        return [_run(row) for row in rows], total
