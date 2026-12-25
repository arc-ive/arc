"""PostgreSQL implementation of the ConnectorSyncRepository contract.

Follows the same conventions as ``arc.repositories.connectors``: the
repository receives an ``ArcDatabase`` instance and issues raw SQL via
asyncpg. Every query includes a ``tenant_id`` condition so that
cross-tenant access is impossible at the SQL level. Records store only
safe summaries (item counts and generic error kinds); credentials and
raw external payloads never reach this repository.
"""

from typing import Dict, List

from arc.db.connection import ArcDatabase
from arc.domain.models import (
    ConnectorProvider,
    ConnectorSyncRecord,
    ConnectorSyncStatus,
)
from arc.repositories import DEFAULT_LIST_LIMIT


class PostgreSQLConnectorSyncRepository:
    """PostgreSQL implementation of the ConnectorSyncRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create_record(self, record: ConnectorSyncRecord) -> ConnectorSyncRecord:
        """Persist a connector synchronization record."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO connector_sync_records
                    (id, tenant_id, connector_id, provider, status,
                     items_fetched, error_kind, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                record.id,
                record.tenant_id,
                record.connector_id,
                record.provider.value,
                record.status.value,
                record.items_fetched,
                record.error_kind,
                record.created_at,
            )
            return record

    async def list_for_tenant(
        self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[ConnectorSyncRecord]:
        """List all connector synchronization records for a tenant."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, tenant_id, connector_id, provider, status,
                       items_fetched, error_kind, created_at
                FROM connector_sync_records
                WHERE tenant_id = $1
                ORDER BY created_at DESC, id ASC
                LIMIT $2
                """,
                tenant_id,
                limit,
            )
            return [
                ConnectorSyncRecord(
                    id=row["id"],
                    tenant_id=row["tenant_id"],
                    connector_id=row["connector_id"],
                    provider=ConnectorProvider(row["provider"]),
                    status=ConnectorSyncStatus(row["status"]),
                    items_fetched=row["items_fetched"],
                    error_kind=row["error_kind"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]

    async def status_by_connector(
        self, tenant_id: str, connector_ids: List[str]
    ) -> Dict[str, dict]:
        """Whether each connector is syncing, when it last worked and why it last failed."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT c.id,
                    EXISTS (SELECT 1 FROM jobs j WHERE j.tenant_id = $1
                            AND j.unique_key = 'connector.sync:' || c.id
                            AND j.status IN ('queued', 'running')) AS running,
                    (SELECT max(r.created_at) FROM connector_sync_records r
                     WHERE r.tenant_id = $1 AND r.connector_id = c.id
                       AND r.status = 'success') AS last_success_at,
                    (SELECT r.error_kind FROM connector_sync_records r
                     WHERE r.tenant_id = $1 AND r.connector_id = c.id
                     ORDER BY r.created_at DESC LIMIT 1) AS error_kind
                FROM unnest($2::varchar[]) AS c(id)
                """,
                tenant_id,
                connector_ids,
            )
            return {row["id"]: dict(row) for row in rows}
