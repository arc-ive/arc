"""PostgreSQL storage of Skills and their versions.

Every query filters by ``tenant_id``. A change that depends on the state of a Skill locks its
row first, so two people cannot both publish, or overwrite each other's draft unnoticed.
"""

import json
from datetime import datetime, timezone
from typing import List, Optional

import asyncpg

from arc.db.connection import ArcDatabase, DuplicateKeyError, NotFoundError
from arc.domain.models import Skill, SkillStatus, SkillVersion, SkillVersionStatus
from arc.domain.skill_definition import SkillDefinition
from arc.repositories import DEFAULT_LIST_LIMIT

_VERSION_COLUMNS = (
    "version",
    "name",
    "purpose",
    "definition",
    "status",
    "origin",
    "created_by",
    "created_at",
    "reviewed_by",
    "reviewed_at",
    "note",
)


def _prefixed(alias: str) -> str:
    return ", ".join(f"{alias}.{column} AS {alias}_{column}" for column in _VERSION_COLUMNS)


_SELECT = f"""
    SELECT s.id, s.tenant_id, s.name, s.purpose, s.status, s.review, s.created_at, s.updated_at,
           {_prefixed("p")}, {_prefixed("d")}
    FROM skills s
    LEFT JOIN skill_versions p
        ON p.skill_id = s.id AND p.tenant_id = s.tenant_id AND p.status = 'published'
    LEFT JOIN skill_versions d
        ON d.skill_id = s.id AND d.tenant_id = s.tenant_id AND d.status = 'draft'
"""


def _version(skill_id: str, row, prefix: str = "") -> Optional[SkillVersion]:
    if row[f"{prefix}version"] is None:
        return None
    fields = {column: row[f"{prefix}{column}"] for column in _VERSION_COLUMNS}
    fields["definition"] = SkillDefinition.model_validate_json(fields["definition"])
    fields["status"] = SkillVersionStatus(fields["status"])
    return SkillVersion(skill_id=skill_id, **fields)


def _skill(row) -> Skill:
    review = json.loads(row["review"]) if row["review"] else None
    return Skill(
        id=row["id"],
        tenant_id=row["tenant_id"],
        name=row["name"],
        purpose=row["purpose"],
        status=SkillStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        published=_version(row["id"], row, "p_"),
        draft=_version(row["id"], row, "d_"),
        needs_review=review if review and "dismissed_at" not in review else None,
    )


class SkillStateError(Exception):
    """The Skill is not in a state that allows this. The message is safe to show."""


class PostgreSQLSkillRepository:
    """PostgreSQL implementation of the SkillRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def _one(self, conn, skill_id: str, tenant_id: str, lock: bool = False) -> Skill:
        if lock:
            # A statement of its own: the versions must be read after the wait, not before.
            await conn.execute(
                "SELECT 1 FROM skills WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                skill_id,
                tenant_id,
            )
        row = await conn.fetchrow(
            _SELECT + " WHERE s.id = $1 AND s.tenant_id = $2", skill_id, tenant_id
        )
        if row is None:
            raise NotFoundError("Skill not found")
        return _skill(row)

    @staticmethod
    async def _insert_version(conn, tenant_id: str, version: SkillVersion) -> None:
        await conn.execute(
            """
            INSERT INTO skill_versions
                (tenant_id, skill_id, version, name, purpose, definition, status, origin,
                 created_by, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, 'draft', $7, $8, $9)
            """,
            tenant_id,
            version.skill_id,
            version.version,
            version.name,
            version.purpose,
            version.definition.model_dump_json(),
            version.origin,
            version.created_by,
            version.created_at,
        )

    async def create(self, tenant_id: str, draft: SkillVersion) -> Skill:
        """Create a Skill with its first draft."""
        try:
            async with self.db.transaction() as conn:
                await conn.execute(
                    """
                    INSERT INTO skills
                        (id, tenant_id, name, purpose, status, created_at, updated_at)
                    VALUES ($1, $2, $3, $4, 'active', $5, $5)
                    """,
                    draft.skill_id,
                    tenant_id,
                    draft.name,
                    draft.purpose,
                    draft.created_at,
                )
                await self._insert_version(conn, tenant_id, draft)
                return await self._one(conn, draft.skill_id, tenant_id)
        except (asyncpg.UniqueViolationError, DuplicateKeyError) as exc:
            raise DuplicateKeyError("A skill with this name already exists") from exc

    async def get_by_id(self, skill_id: str, tenant_id: str) -> Skill:
        async with self.db._connection_pool.acquire() as conn:
            return await self._one(conn, skill_id, tenant_id)

    async def list_for_tenant(self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT) -> List[Skill]:
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                _SELECT + " WHERE s.tenant_id = $1 ORDER BY s.created_at DESC, s.id LIMIT $2",
                tenant_id,
                limit,
            )
        return [_skill(row) for row in rows]

    async def list_for_tenant_paginated(self, tenant_id: str, limit: int, offset: int) -> tuple:
        async with self.db._connection_pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM skills WHERE tenant_id = $1", tenant_id
            )
            rows = await conn.fetch(
                _SELECT
                + " WHERE s.tenant_id = $1 ORDER BY s.created_at DESC, s.id LIMIT $2 OFFSET $3",
                tenant_id,
                limit,
                offset,
            )
        return [_skill(row) for row in rows], total

    async def list_citing(self, tenant_id: str, document_id: str) -> List[Skill]:
        """Skills whose draft or published version quotes the document."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                _SELECT
                + """
                WHERE s.tenant_id = $1 AND EXISTS (
                    SELECT 1 FROM skill_versions v
                    WHERE v.skill_id = s.id AND v.tenant_id = s.tenant_id
                      AND v.status IN ('draft', 'published')
                      AND jsonb_path_exists(
                          v.definition, '$.steps[*].sources[*].document_id ? (@ == $id)',
                          jsonb_build_object('id', $2::text)))
                ORDER BY s.created_at DESC, s.id
                """,
                tenant_id,
                document_id,
            )
        return [_skill(row) for row in rows]

    async def replace_draft(self, tenant_id: str, draft: SkillVersion) -> SkillVersion:
        """Store ``draft`` as the next version, in place of the current draft.

        The number always moves on, so publishing a number publishes exactly what was read.
        """
        async with self.db.transaction() as conn:
            skill = await self._one(conn, draft.skill_id, tenant_id, lock=True)
            if draft.origin == "extracted" and skill.draft and skill.draft.origin == "person":
                raise SkillStateError("A person is working on a draft of this skill.")
            draft.version = 1 + await conn.fetchval(
                "SELECT COALESCE(MAX(version), 0) FROM skill_versions "
                "WHERE skill_id = $1 AND tenant_id = $2",
                skill.id,
                tenant_id,
            )
            await conn.execute(
                "DELETE FROM skill_versions "
                "WHERE skill_id = $1 AND tenant_id = $2 AND status = 'draft'",
                skill.id,
                tenant_id,
            )
            await self._insert_version(conn, tenant_id, draft)
            if skill.published is None:
                await self._rename(conn, tenant_id, draft)
            else:
                await self._touch(conn, tenant_id, skill.id)
        return draft

    @staticmethod
    async def _touch(conn, tenant_id: str, skill_id: str) -> None:
        await conn.execute(
            "UPDATE skills SET updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND tenant_id = $2",
            skill_id,
            tenant_id,
        )

    @staticmethod
    async def _rename(conn, tenant_id: str, version: SkillVersion) -> None:
        try:
            await conn.execute(
                """
                UPDATE skills SET name = $3, purpose = $4, updated_at = CURRENT_TIMESTAMP
                WHERE id = $1 AND tenant_id = $2
                """,
                version.skill_id,
                tenant_id,
                version.name,
                version.purpose,
            )
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateKeyError("A skill with this name already exists") from exc

    async def review(
        self,
        skill_id: str,
        tenant_id: str,
        version: int,
        status: SkillVersionStatus,
        reviewer: str,
        note: Optional[str],
    ) -> Skill:
        """Publish or reject the draft with this number. Publishing replaces what runs."""
        async with self.db.transaction() as conn:
            skill = await self._one(conn, skill_id, tenant_id, lock=True)
            if skill.draft is None or skill.draft.version != version:
                raise SkillStateError(
                    f"Version {version} is not the current draft. Read the skill again."
                )
            if status is SkillVersionStatus.PUBLISHED:
                await conn.execute(
                    "UPDATE skill_versions SET status = 'superseded' "
                    "WHERE skill_id = $1 AND tenant_id = $2 AND status = 'published'",
                    skill_id,
                    tenant_id,
                )
                await conn.execute(
                    "UPDATE skills SET review = NULL WHERE id = $1 AND tenant_id = $2",
                    skill_id,
                    tenant_id,
                )
                await self._rename(conn, tenant_id, skill.draft)
            else:
                await self._touch(conn, tenant_id, skill_id)
            await conn.execute(
                """
                UPDATE skill_versions
                SET status = $4, reviewed_by = $5, reviewed_at = CURRENT_TIMESTAMP, note = $6
                WHERE skill_id = $1 AND tenant_id = $2 AND version = $3
                """,
                skill_id,
                tenant_id,
                version,
                status.value,
                reviewer,
                note,
            )
            return await self._one(conn, skill_id, tenant_id)

    async def list_versions(self, skill_id: str, tenant_id: str) -> List[SkillVersion]:
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {", ".join(_VERSION_COLUMNS)} FROM skill_versions
                WHERE skill_id = $1 AND tenant_id = $2 ORDER BY version DESC
                """,
                skill_id,
                tenant_id,
            )
        return [_version(skill_id, row) for row in rows]

    async def get_version(self, skill_id: str, tenant_id: str, version: int) -> SkillVersion:
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {", ".join(_VERSION_COLUMNS)} FROM skill_versions
                WHERE skill_id = $1 AND tenant_id = $2 AND version = $3
                """,
                skill_id,
                tenant_id,
                version,
            )
        if row is None:
            raise NotFoundError("Skill version not found")
        return _version(skill_id, row)

    async def set_status(self, skill_id: str, tenant_id: str, status: SkillStatus) -> Skill:
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE skills SET status = $3, updated_at = CURRENT_TIMESTAMP
                WHERE id = $1 AND tenant_id = $2
                """,
                skill_id,
                tenant_id,
                status.value,
            )
            return await self._one(conn, skill_id, tenant_id)

    async def flag(self, skill_id: str, tenant_id: str, reason: str, document_id: str) -> None:
        """Ask a person to look at the Skill. An open question keeps its date."""
        async with self.db.transaction() as conn:
            await self._one(conn, skill_id, tenant_id, lock=True)
            await conn.execute(
                """
                UPDATE skills SET review = jsonb_build_object(
                    'reason', $3::text, 'document_id', $4::text,
                    'since', CASE WHEN review ? 'since' AND NOT review ? 'dismissed_at'
                                  THEN review->>'since' ELSE $5::text END)
                WHERE id = $1 AND tenant_id = $2
                """,
                skill_id,
                tenant_id,
                reason,
                document_id,
                _now(),
            )

    async def dismiss_flag(
        self, skill_id: str, tenant_id: str, user_id: str, note: Optional[str]
    ) -> Skill:
        """Close the question, and keep who did it and why."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE skills SET review = review || jsonb_build_object(
                    'dismissed_by', $3::text, 'dismissed_at', $4::text, 'note', $5::text)
                WHERE id = $1 AND tenant_id = $2
                  AND review IS NOT NULL AND NOT review ? 'dismissed_at'
                """,
                skill_id,
                tenant_id,
                user_id,
                _now(),
                note,
            )
            return await self._one(conn, skill_id, tenant_id)

    async def delete(self, skill_id: str, tenant_id: str) -> None:
        """Delete a Skill that never ran. The record of past runs must survive its author."""
        async with self.db.transaction() as conn:
            await self._one(conn, skill_id, tenant_id, lock=True)
            # Runs of the old free-text skills have no version, so they are looked up too.
            has_history = await conn.fetchval(
                """
                SELECT EXISTS (SELECT 1 FROM skill_versions WHERE skill_id = $1
                               AND tenant_id = $2 AND status IN ('published', 'superseded'))
                    OR EXISTS (SELECT 1 FROM skill_execution_records
                               WHERE skill_id = $1 AND tenant_id = $2)
                """,
                skill_id,
                tenant_id,
            )
            if has_history:
                raise SkillStateError(
                    "This skill was published. Archive it instead, so its past runs stay readable."
                )
            await conn.execute(
                "DELETE FROM skills WHERE id = $1 AND tenant_id = $2", skill_id, tenant_id
            )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
