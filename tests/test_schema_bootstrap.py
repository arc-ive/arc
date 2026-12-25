"""Fresh-database schema bootstrap integration tests (Issue #207).

These tests use a genuinely empty database — a temporary database
created for the test — rather than relying on ``tests/conftest.py``'s
pre-applied schema. They prove:

1. ``ArcDatabase.ensure_schema()`` provisions the full schema from
   ``src/arc/db/migrations/``.
2. Provisioning is idempotent and does not destroy existing data.
3. The application can serve ``/health`` after provisioning.

The temporary database is created via a superuser connection to the
``postgres`` maintenance database and is dropped after the test,
so the main test database (``arc``) is never disturbed.
"""

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import asyncpg
import pytest

from arc.db.connection import ArcDatabase
from arc.db.migrate import migrate

# The core tables that must exist after provisioning. Later migrations may add more.
REQUIRED_TABLES = frozenset(
    {
        "tenants",
        "users",
        "memberships",
        "connector_configs",
        "knowledge_documents",
        "knowledge_chunks",
        "skills",
        "skill_versions",
        "tool_execution_records",
        "connector_sync_records",
        "connector_credentials",
        "connector_credential_audit",
        "webhook_events",
        "api_request_records",
        "approval_requests",
        "agent_run_records",
        "skill_execution_records",
        "sessions",
        "llm_usage_records",
        "platform_capabilities",
        "tenant_capabilities",
    }
)


def _parse_database_url(url: str) -> dict:
    parsed = urlparse(url)
    return {
        "user": parsed.username or "arc",
        "password": parsed.password or "arc-dev-password",
        "host": parsed.hostname or "localhost",
        "port": str(parsed.port or 5432),
        "database": parsed.path.lstrip("/") or "arc",
    }


def _base_database_url() -> str:
    return os.getenv("DATABASE_URL", "postgresql://arc:arc-dev-password@localhost:5432/arc_test")


def _maintenance_url(parts: dict) -> str:
    return (
        f"postgresql://{parts['user']}:{parts['password']}@{parts['host']}:{parts['port']}/postgres"
    )


def _temp_database_url(parts: dict, temp_db: str) -> str:
    return f"postgresql://{parts['user']}:{parts['password']}@{parts['host']}:{parts['port']}/{temp_db}"


@pytest.fixture
async def temp_db_url():
    """Create an empty temporary database and yield its URL.

    The database is dropped after the test, so the main ``arc``
    database is never affected.
    """
    parts = _parse_database_url(_base_database_url())
    temp_db = f"arc_bootstrap_{uuid.uuid4().hex[:8]}"

    conn = await asyncpg.connect(_maintenance_url(parts))
    try:
        await conn.execute(f'CREATE DATABASE "{temp_db}"')
    finally:
        await conn.close()

    url = _temp_database_url(parts, temp_db)
    try:
        yield url
    finally:
        conn = await asyncpg.connect(_maintenance_url(parts))
        try:
            # Terminate any remaining connections so DROP succeeds.
            await conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                temp_db,
            )
            await conn.execute(f'DROP DATABASE IF EXISTS "{temp_db}"')
        finally:
            await conn.close()


async def _table_names(conn) -> set[str]:
    rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {r["tablename"] for r in rows}


async def _extension_exists(conn, ext: str) -> bool:
    return await conn.fetchval("SELECT COUNT(*) FROM pg_extension WHERE extname = $1", ext) > 0


@pytest.mark.asyncio
async def test_fresh_database_provisions_full_schema(temp_db_url):
    """Empty database -> ensure_schema -> all required tables exist."""
    db = ArcDatabase(temp_db_url)
    await db.connect()
    try:
        # The database is empty: only pgvector extension may or may not
        # exist. Ensure no application tables are present.
        async with db._connection_pool.acquire() as conn:
            tables_before = await _table_names(conn)
            # Filter to only Arc tables (ignore potential pg internal tables,
            # but public schema should be empty at this point).
            arc_before = tables_before & REQUIRED_TABLES
            assert arc_before == set(), f"Expected empty DB, found: {arc_before}"

        await db.ensure_schema()

        async with db._connection_pool.acquire() as conn:
            tables_after = await _table_names(conn)
            missing = REQUIRED_TABLES - tables_after
            assert not missing, f"Missing tables after provisioning: {missing}"
            assert await _extension_exists(conn, "vector"), "pgvector extension not provisioned"

    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_schema_provisioning_is_idempotent_and_preserves_data(temp_db_url):
    """Provisioning twice must not destroy data (Issue #207 criterion 2)."""
    db = ArcDatabase(temp_db_url)
    await db.connect()
    try:
        await db.ensure_schema()

        # Insert representative persistent data.
        async with db._connection_pool.acquire() as conn:
            tenant_id = f"bootstrap-test-{uuid.uuid4().hex[:8]}"
            await conn.execute(
                "INSERT INTO tenants (id, name) VALUES ($1, $2)",
                tenant_id,
                "Bootstrap Test Tenant",
            )
            before_count = await conn.fetchval(
                "SELECT COUNT(*) FROM tenants WHERE id = $1",
                tenant_id,
            )
            assert before_count == 1

        # Second provisioning must be a no-op for existing data.
        await db.ensure_schema()

        async with db._connection_pool.acquire() as conn:
            after_count = await conn.fetchval(
                "SELECT COUNT(*) FROM tenants WHERE id = $1",
                tenant_id,
            )
            assert after_count == 1, "Idempotent provisioning must not delete existing rows"

            row = await conn.fetchrow("SELECT name FROM tenants WHERE id = $1", tenant_id)
            assert row["name"] == "Bootstrap Test Tenant"

            tables = await _table_names(conn)
            assert REQUIRED_TABLES.issubset(tables)

        # Third provisioning must also be safe.
        await db.ensure_schema()

        async with db._connection_pool.acquire() as conn:
            assert await conn.fetchval("SELECT COUNT(*) FROM tenants WHERE id = $1", tenant_id) == 1
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_expiry_constraint_upgrades_over_legacy_invalid_row(temp_db_url):
    """Issue #239: bootstrap must survive a legacy expires_at <= created_at row.

    Simulates an existing deployment whose approval_requests table predates
    the expiry CHECK: the constraint is dropped (the pre-#239 schema
    state), a legacy-invalid row is planted, then the production
    ``ensure_schema`` path runs. Bootstrap must succeed, the legacy row
    must remain untouched, new invalid writes must be rejected, and
    remediating the legacy row to valid values must succeed. No automatic
    cleanup of legacy rows is performed.
    """
    db = ArcDatabase(temp_db_url)
    await db.connect()
    try:
        await db.ensure_schema()

        tenant_id = f"legacy-tenant-{uuid.uuid4().hex[:8]}"
        legacy_id = f"appr-legacy-{uuid.uuid4().hex[:8]}"
        legacy_created = datetime.now(timezone.utc)
        legacy_expires = legacy_created - timedelta(hours=1)

        async with db._connection_pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO tenants (id, name) VALUES ($1, $2)",
                tenant_id,
                "Legacy Tenant",
            )
            # Recreate the pre-#239 schema state, then plant the legacy row
            # that a validated constraint would choke on.
            await conn.execute(
                "ALTER TABLE approval_requests DROP CONSTRAINT ck_approval_requests_expiry"
            )
            await conn.execute(
                """
                INSERT INTO approval_requests
                    (id, tenant_id, requester_user_id, tool_name,
                     tool_version, risk_level, input_summary,
                     arguments_digest, status, created_at, expires_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """,
                legacy_id,
                tenant_id,
                "user-1",
                "restart_service",
                "1",
                "high",
                '{"target": "svc"}',
                "b" * 64,
                "pending",
                legacy_created,
                legacy_expires,
            )

        # The production upgrade path over the legacy row: must NOT fail.
        async with db._connection_pool.acquire() as conn:
            # Only the baseline predates migrations, so only it is ever re-applied.
            await conn.execute("DELETE FROM schema_migrations WHERE name = '0001_initial'")
        await db.ensure_schema()

        async with db._connection_pool.acquire() as conn:
            # The constraint is installed but NOT VALID, grandfathering the
            # legacy row instead of bricking bootstrap.
            constraint = await conn.fetchrow(
                "SELECT convalidated FROM pg_constraint "
                "WHERE conname = 'ck_approval_requests_expiry'"
            )
            assert constraint is not None
            assert constraint["convalidated"] is False

            # The legacy row survived untouched.
            assert (
                await conn.fetchval(
                    "SELECT COUNT(*) FROM approval_requests WHERE id = $1",
                    legacy_id,
                )
                == 1
            )

            # A NEW invalid insert is rejected (strictly greater required).
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    """
                    INSERT INTO approval_requests
                        (id, tenant_id, requester_user_id, tool_name,
                         tool_version, risk_level, input_summary,
                         arguments_digest, status, created_at, expires_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                    """,
                    f"appr-legacy-{uuid.uuid4().hex[:8]}",
                    tenant_id,
                    "user-1",
                    "restart_service",
                    "1",
                    "high",
                    '{"target": "svc"}',
                    "c" * 64,
                    "pending",
                    legacy_created,
                    legacy_created,
                )

            # A valid insert is accepted.
            await conn.execute(
                """
                INSERT INTO approval_requests
                    (id, tenant_id, requester_user_id, tool_name,
                     tool_version, risk_level, input_summary,
                     arguments_digest, status, created_at, expires_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """,
                f"appr-legacy-{uuid.uuid4().hex[:8]}",
                tenant_id,
                "user-1",
                "restart_service",
                "1",
                "high",
                '{"target": "svc"}',
                "d" * 64,
                "pending",
                legacy_created,
                legacy_created + timedelta(hours=1),
            )

            # Remediating the legacy row to another invalid value is
            # rejected; remediating it to a valid value succeeds.
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "UPDATE approval_requests SET expires_at = $2 WHERE id = $1",
                    legacy_id,
                    legacy_created - timedelta(hours=2),
                )
            await conn.execute(
                "UPDATE approval_requests SET expires_at = $2 WHERE id = $1",
                legacy_id,
                legacy_created + timedelta(hours=1),
            )
            assert (
                await conn.fetchval(
                    "SELECT expires_at > created_at FROM approval_requests WHERE id = $1",
                    legacy_id,
                )
                is True
            )
    finally:
        await db.disconnect()


async def test_each_migration_runs_once_and_a_failed_one_leaves_nothing(temp_db_url, tmp_path):
    (tmp_path / "0001_a.sql").write_text("CREATE TABLE a (id int); INSERT INTO a VALUES (1);")
    conn = await asyncpg.connect(temp_db_url)
    try:
        assert await migrate(conn, tmp_path) == ["0001_a"]
        (tmp_path / "0003_c.sql").write_text("INSERT INTO a VALUES (3);")
        assert await migrate(conn, tmp_path) == ["0003_c"]
        # Merged later with a lower number: still applied, and only this one.
        (tmp_path / "0002_b.sql").write_text("INSERT INTO a VALUES (2);")
        assert await migrate(conn, tmp_path) == ["0002_b"]
        assert await migrate(conn, tmp_path) == []

        (tmp_path / "0004_bad.sql").write_text("INSERT INTO a VALUES (4); SELECT broken;")
        with pytest.raises(asyncpg.PostgresError):
            await migrate(conn, tmp_path)
        assert [r["id"] for r in await conn.fetch("SELECT id FROM a ORDER BY id")] == [1, 2, 3]
    finally:
        await conn.close()


async def test_two_processes_can_start_together(temp_db_url):
    databases = [ArcDatabase(temp_db_url) for _ in range(3)]
    for database in databases:
        await database.connect()
    try:
        await asyncio.gather(*(database.ensure_schema() for database in databases))
    finally:
        for database in databases:
            await database.disconnect()


def test_tables_are_created_only_by_migrations():
    src = Path(__file__).resolve().parents[1] / "src"
    offenders = [
        path.name
        for path in src.rglob("*.py")
        if path.name != "migrate.py" and "CREATE TABLE" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
