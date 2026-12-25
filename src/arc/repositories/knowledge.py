"""PostgreSQL implementation of the KnowledgeRepository contract.

Follows the same conventions as ``arc.repositories.connectors``: the
repository receives an ``ArcDatabase`` instance and issues raw SQL via
asyncpg. Every query that reads or modifies a knowledge document includes
a ``tenant_id`` condition so that cross-tenant access is impossible at
the SQL level.

The repository performs no authorization. The trusted ``tenant_id`` must
come from an X-10 validated ``TenantContext`` established by the
application layer, never from an arbitrary request payload.
"""

from datetime import datetime
from typing import List, Optional

import asyncpg

from arc.db.connection import (
    ArcDatabase,
    ConcurrentUpdateError,
    DuplicateKeyError,
    NotFoundError,
)
from arc.domain.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeSource,
    KnowledgeStatus,
)
from arc.repositories import DEFAULT_LIST_LIMIT
from arc.repositories.retrieval import insert_chunks

# Single source of truth for every knowledge_documents SELECT projection so
# column additions (e.g. ADR-003 external_id) cannot drift between queries.
_DOCUMENT_COLUMNS = (
    "id, tenant_id, source, provenance, version, "
    "status, content, external_id, created_at, updated_at"
)

_VERSIONS = """
    SELECT version, changed_at, changed_by, content FROM knowledge_document_versions
    WHERE document_id = $1 AND tenant_id = $2
    UNION ALL
    SELECT version, CASE version WHEN 1 THEN created_at ELSE updated_at END, NULL, content
    FROM knowledge_documents d
    WHERE id = $1 AND tenant_id = $2 AND NOT EXISTS (
        SELECT 1 FROM knowledge_document_versions v
        WHERE v.document_id = d.id AND v.version = d.version
    )
"""


class PostgreSQLKnowledgeRepository:
    """PostgreSQL implementation of the KnowledgeRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create(self, document: KnowledgeDocument) -> KnowledgeDocument:
        """Create a new knowledge document."""
        async with self.db.transaction() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO knowledge_documents (
                        id, tenant_id, source, provenance, version,
                        status, content, external_id, created_at, updated_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    """,
                    document.id,
                    document.tenant_id,
                    document.source.value,
                    document.provenance,
                    document.version,
                    document.status.value,
                    document.content,
                    document.external_id,
                    document.created_at,
                    document.updated_at,
                )
                return document
            except asyncpg.UniqueViolationError as e:
                raise DuplicateKeyError(
                    f"Knowledge document {document.id} already exists "
                    f"for tenant {document.tenant_id}"
                ) from e
            except Exception as e:
                raise Exception(f"Failed to create knowledge document: {e}") from e

    async def create_document_with_chunks(
        self,
        document: KnowledgeDocument,
        chunks: List[KnowledgeChunk],
        embeddings: List[List[float]],
    ) -> KnowledgeDocument:
        """Create a knowledge document and all its chunks atomically.

        The document row and every chunk row are inserted in ONE
        transaction: if the document insert or any chunk insert fails,
        the entire operation rolls back. No knowledge document row may
        remain without its complete retrieval index, and no partial chunk
        set may remain.

        Embedding vectors are passed as opaque ``List[float]`` values and
        encoded as pgvector text input (see ``arc.repositories.retrieval``).
        """
        if len(chunks) != len(embeddings):
            raise ValueError("chunks and embeddings must have the same length")
        if any(chunk.tenant_id != document.tenant_id for chunk in chunks):
            raise ValueError("All chunks must belong to the document's tenant")

        async with self.db.transaction() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO knowledge_documents (
                        id, tenant_id, source, provenance, version,
                        status, content, external_id, created_at, updated_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    """,
                    document.id,
                    document.tenant_id,
                    document.source.value,
                    document.provenance,
                    document.version,
                    document.status.value,
                    document.content,
                    document.external_id,
                    document.created_at,
                    document.updated_at,
                )
                await insert_chunks(conn, chunks, embeddings)
            except asyncpg.UniqueViolationError as e:
                # A UniqueViolationError here is either the document PK or
                # the ADR-003 identity index uq_knowledge_documents_identity;
                # callers disambiguate by re-resolving logical identity.
                raise DuplicateKeyError(
                    f"Knowledge document {document.id} or a chunk already exists "
                    f"for tenant {document.tenant_id}"
                ) from e
        return document

    async def get_by_id(self, document_id: str, tenant_id: str) -> KnowledgeDocument:
        """Get a knowledge document by ID, scoped to a tenant."""
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {_DOCUMENT_COLUMNS}
                FROM knowledge_documents
                WHERE id = $1 AND tenant_id = $2
                """,
                document_id,
                tenant_id,
            )
            if not row:
                raise NotFoundError("Knowledge document not found")
            return self._row_to_document(row)

    async def delete_by_id(self, document_id: str, tenant_id: str) -> None:
        """Delete a knowledge document by ID, scoped to a tenant."""
        async with self.db._connection_pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM knowledge_documents WHERE id = $1 AND tenant_id = $2",
                document_id,
                tenant_id,
            )
            if result == "DELETE 0":
                raise NotFoundError("Knowledge document not found")

    async def get_by_external_id(
        self, external_id: str, source: KnowledgeSource, tenant_id: str
    ) -> KnowledgeDocument:
        """Resolve one logical document by its ADR-003 identity.

        The lookup is strictly tenant-scoped: the same external identifier
        under a different tenant or source can never match.
        """
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {_DOCUMENT_COLUMNS}
                FROM knowledge_documents
                WHERE external_id = $1 AND source = $2 AND tenant_id = $3
                """,
                external_id,
                source.value,
                tenant_id,
            )
            if not row:
                raise NotFoundError("Knowledge document not found")
            return self._row_to_document(row)

    async def update_document_with_chunks(
        self,
        document: KnowledgeDocument,
        chunks: List[KnowledgeChunk],
        embeddings: List[List[float]],
        expected_version: Optional[int] = None,
        expected_updated_at: Optional[datetime] = None,
        changed_by: Optional[str] = None,
    ) -> KnowledgeDocument:
        """Apply an accepted content change to an existing logical document.

        Atomically in ONE transaction (ADR-003): update the existing row
        (matched by id AND tenant), replace the whole chunk set. Any
        failure rolls back so the prior version and its complete old index
        remain intact. ``document.version`` must already carry the bumped
        value computed by the service layer.

        When ``expected_version`` or ``expected_updated_at`` is provided, the
        row is additionally matched on it (optimistic locking, Issue #234):
        a concurrent writer that committed first makes this update match
        zero rows, which raises ``ConcurrentUpdateError`` instead of
        silently overwriting the newer write. ``updated_at`` also catches
        metadata-only writes, which do not bump the version.

        The text that is replaced and the new one are kept as versions.
        """
        if len(chunks) != len(embeddings):
            raise ValueError("chunks and embeddings must have the same length")
        if any(chunk.tenant_id != document.tenant_id for chunk in chunks):
            raise ValueError("All chunks must belong to the document's tenant")

        async with self.db.transaction() as conn:
            try:
                # Before the update, while the old text is still there. Re-indexing the
                # same text is not a change.
                await conn.execute(
                    """
                    WITH old AS (
                        SELECT version, content,
                               CASE version WHEN 1 THEN created_at ELSE updated_at END AS changed_at
                        FROM knowledge_documents
                        WHERE id = $1 AND tenant_id = $2 AND content <> $4
                    )
                    INSERT INTO knowledge_document_versions
                        (document_id, tenant_id, version, content, changed_at, changed_by)
                    SELECT $1::varchar, $2::varchar, version, content, changed_at, NULL FROM old
                    UNION ALL
                    SELECT $1, $2, $3::integer, $4::text, $5::timestamptz, $6::varchar FROM old
                    ON CONFLICT (document_id, version) DO NOTHING
                    """,
                    document.id,
                    document.tenant_id,
                    document.version,
                    document.content,
                    document.updated_at,
                    changed_by,
                )
                status = await conn.execute(
                    """
                    UPDATE knowledge_documents
                    SET source = $3,
                        provenance = $4,
                        content = $5,
                        version = $6,
                        status = $7,
                        updated_at = $8
                    WHERE id = $1 AND tenant_id = $2
                      AND ($9::integer IS NULL OR version = $9)
                      AND ($10::timestamptz IS NULL OR updated_at = $10)
                    """,
                    document.id,
                    document.tenant_id,
                    document.source.value,
                    document.provenance,
                    document.content,
                    document.version,
                    document.status.value,
                    document.updated_at,
                    expected_version,
                    expected_updated_at,
                )
                if status == "UPDATE 0":
                    if expected_version is not None or expected_updated_at is not None:
                        raise ConcurrentUpdateError(
                            f"Knowledge document {document.id} was modified "
                            f"by a concurrent writer in tenant {document.tenant_id}"
                        )
                    raise NotFoundError("Knowledge document not found")
                await conn.execute(
                    """
                    DELETE FROM knowledge_chunks
                    WHERE document_id = $1 AND tenant_id = $2
                    """,
                    document.id,
                    document.tenant_id,
                )
                await insert_chunks(conn, chunks, embeddings)
            except asyncpg.UniqueViolationError as e:
                # Either a chunk id, or a source change colliding with another identity.
                raise DuplicateKeyError(
                    f"Knowledge document {document.id} or a chunk already exists "
                    f"for tenant {document.tenant_id}"
                ) from e
        return document

    async def list_versions(
        self, document_id: str, tenant_id: str, limit: int, offset: int
    ) -> tuple:
        """Versions of a document, newest first, and the total count.

        A document that never changed has no stored version, so the current text is added.
        """
        async with self.db.transaction() as conn:
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM ({_VERSIONS}) v", document_id, tenant_id
            )
            rows = await conn.fetch(
                f"SELECT version, changed_at, changed_by FROM ({_VERSIONS}) v "
                "ORDER BY version DESC LIMIT $3 OFFSET $4",
                document_id,
                tenant_id,
                limit,
                offset,
            )
        return [dict(row) for row in rows], total

    async def get_version(self, document_id: str, tenant_id: str, version: int) -> dict:
        async with self.db.transaction() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM ({_VERSIONS}) v WHERE version = $3",
                document_id,
                tenant_id,
                version,
            )
        if row is None:
            raise NotFoundError("Document version not found")
        return dict(row)

    async def update_document_metadata(
        self, document: KnowledgeDocument, expected_updated_at: Optional[datetime] = None
    ) -> KnowledgeDocument:
        """Apply a metadata-only change to an existing logical document.

        Updates source/provenance/status/updated_at on the existing row
        (matched by id AND tenant) without touching content, version, or
        the chunk set. ``expected_updated_at`` locks as in
        ``update_document_with_chunks``.
        """
        async with self.db.transaction() as conn:
            try:
                status = await conn.execute(
                    """
                    UPDATE knowledge_documents
                    SET source = $3,
                        provenance = $4,
                        status = $5,
                        updated_at = $6
                    WHERE id = $1 AND tenant_id = $2
                      AND ($7::timestamptz IS NULL OR updated_at = $7)
                    """,
                    document.id,
                    document.tenant_id,
                    document.source.value,
                    document.provenance,
                    document.status.value,
                    document.updated_at,
                    expected_updated_at,
                )
            except asyncpg.UniqueViolationError as e:
                raise DuplicateKeyError(
                    f"Knowledge document {document.id} identity already exists "
                    f"for tenant {document.tenant_id}"
                ) from e
            if status == "UPDATE 0":
                if expected_updated_at is not None:
                    raise ConcurrentUpdateError(
                        f"Knowledge document {document.id} was modified "
                        f"by a concurrent writer in tenant {document.tenant_id}"
                    )
                raise NotFoundError("Knowledge document not found")
        return document

    async def archive_superseded(
        self,
        tenant_id: str,
        source: KnowledgeSource,
        provenance: str,
        external_id: str,
    ) -> None:
        """Archive the document a record was stored under before its identity changed."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE knowledge_documents
                SET status = 'archived', updated_at = CURRENT_TIMESTAMP
                WHERE tenant_id = $1 AND source = $2 AND provenance = $3
                  AND status = 'active'
                  AND (external_id = $4 OR external_id IS NULL)
                """,
                tenant_id,
                source.value,
                provenance,
                external_id,
            )

    async def list_for_tenant(
        self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[KnowledgeDocument]:
        """List ACTIVE knowledge documents for a tenant.

        Archived documents (ADR-003 lifecycle) are retained for
        recovery/audit via ``get_by_id`` but are not part of the normal
        listing/retrieval surface.
        """
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {_DOCUMENT_COLUMNS}
                FROM knowledge_documents
                WHERE tenant_id = $1 AND status = 'active'
                ORDER BY created_at DESC, id ASC
                LIMIT $2
                """,
                tenant_id,
                limit,
            )
            return [self._row_to_document(row) for row in rows]

    async def list_for_tenant_paginated(self, tenant_id: str, limit: int, offset: int) -> tuple:
        """List ACTIVE knowledge documents with LIMIT/OFFSET and total count."""
        async with self.db._connection_pool.acquire() as conn:
            count_row = await conn.fetchrow(
                "SELECT COUNT(*) AS cnt FROM knowledge_documents "
                "WHERE tenant_id = $1 AND status = 'active'",
                tenant_id,
            )
            total = count_row["cnt"]
            rows = await conn.fetch(
                f"""
                SELECT {_DOCUMENT_COLUMNS}
                FROM knowledge_documents
                WHERE tenant_id = $1 AND status = 'active'
                ORDER BY created_at DESC, id ASC
                LIMIT $2 OFFSET $3
                """,
                tenant_id,
                limit,
                offset,
            )
            items = [self._row_to_document(row) for row in rows]
            return items, total

    @staticmethod
    def _row_to_document(row: asyncpg.Record) -> KnowledgeDocument:
        return KnowledgeDocument(
            id=row["id"],
            tenant_id=row["tenant_id"],
            source=KnowledgeSource(row["source"]),
            provenance=row["provenance"],
            version=row["version"],
            status=KnowledgeStatus(row["status"]),
            content=row["content"],
            external_id=row["external_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
