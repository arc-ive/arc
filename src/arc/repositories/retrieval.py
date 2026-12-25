"""PostgreSQL implementation of the KnowledgeChunkRepository contract.

Follows the same conventions as ``arc.repositories.knowledge``: the
repository receives an ``ArcDatabase`` instance and issues raw SQL via
asyncpg. Every query that reads or modifies a knowledge chunk includes a
``tenant_id`` condition so that cross-tenant access is impossible at the
SQL level.

Embedding vectors are passed as text with explicit ``::vector`` casts.
The repository deliberately does not depend on the pgvector Python codec
package: the shared schema-bootstrap path must be able to connect before
the ``vector`` extension exists, and vector values are only ever written
(insert) or compared (similarity search), never decoded back into Python.

The embedding column is fixed at ``EMBEDDING_DIMENSIONS`` (1024)
dimensions, matching the production embedding provider. The single
source of truth is ``EMBEDDING_DIMENSIONS`` in ``arc.services.embeddings``.

The repository performs no authorization. The trusted ``tenant_id`` must
come from an X-10 validated ``TenantContext`` established by the
application layer, never from an arbitrary request payload.
"""

from typing import List, Optional

import asyncpg

from arc.db.connection import ArcDatabase
from arc.domain.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeMatch,
    KnowledgeSource,
    KnowledgeStatus,
)


def _vector_to_text(vector: List[float]) -> str:
    """Encode a Python vector as pgvector text input (e.g. ``[0.1,0.2]``)."""
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


async def insert_chunks(
    conn: asyncpg.Connection,
    chunks: List[KnowledgeChunk],
    embeddings: List[List[float]],
) -> None:
    """Insert one prepared chunk set inside an open transaction."""
    for chunk, embedding in zip(chunks, embeddings):
        await conn.execute(
            """
            INSERT INTO knowledge_chunks (
                id, document_id, tenant_id, content, sequence,
                embedding, search_vector, created_at, embedding_model
            )
            VALUES ($1, $2, $3, $4, $5, $6::vector,
                    to_tsvector('english', $4), $7, $8)
            """,
            chunk.id,
            chunk.document_id,
            chunk.tenant_id,
            chunk.content,
            chunk.sequence,
            _vector_to_text(embedding),
            chunk.created_at,
            chunk.embedding_model,
        )


# pgvector filters by tenant after the HNSW scan, so keep scanning until the limit is filled.
# The setting exists from pgvector 0.8 and is transaction-local.
_ITERATIVE_SCAN_SQL = """
    SELECT set_config('hnsw.iterative_scan', 'strict_order', true)
    FROM pg_extension
    WHERE extname = 'vector' AND string_to_array(extversion, '.')::int[] >= '{0,8}'
"""


class PostgreSQLKnowledgeChunkRepository:
    """PostgreSQL implementation of the KnowledgeChunkRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create_many(
        self, chunks: List[KnowledgeChunk], embeddings: List[List[float]]
    ) -> List[KnowledgeChunk]:
        """Persist chunks atomically with their embedding vectors.

        All chunk rows are inserted in one transaction: a failure inserts
        nothing (no partial index for a document).

        The ``search_vector`` column is populated from ``content`` via
        PostgreSQL's ``to_tsvector('english', ...)`` so that lexical
        retrieval is immediately available after insert.
        """
        if len(chunks) != len(embeddings):
            raise ValueError("chunks and embeddings must have the same length")
        if chunks and any(chunk.tenant_id != chunks[0].tenant_id for chunk in chunks):
            raise ValueError("All chunks in a batch must belong to the same tenant")

        async with self.db.transaction() as conn:
            await insert_chunks(conn, chunks, embeddings)
        return chunks

    async def search(
        self,
        tenant_id: str,
        query_embedding: List[float],
        limit: int = 5,
        source_type: Optional[KnowledgeSource] = None,
        embedding_model: Optional[str] = None,
    ) -> List[KnowledgeMatch]:
        """Return tenant-scoped chunk matches ordered by similarity.

        The SQL boundary is the security boundary: chunks are filtered by
        ``tenant_id`` and joined to their owning document within the same
        tenant, so a tenant B query can never observe tenant A chunks.

        When ``source_type`` is provided, only documents whose
        ``knowledge_documents.source`` matches are included in the
        candidate set.
        """
        if limit < 1:
            raise ValueError("Search limit must be a positive integer")

        params = [tenant_id, _vector_to_text(query_embedding), limit, embedding_model]
        source_filter = ""
        if source_type is not None:
            source_filter = "AND d.source = $5"
            params.append(source_type.value)
        sql = f"""
            SELECT c.id AS chunk_id,
                   c.document_id,
                   c.tenant_id,
                   c.content,
                   c.sequence,
                   d.source,
                   d.provenance,
                   d.version,
                   d.external_id,
                   1 - (c.embedding <=> $2::vector) AS similarity
            FROM knowledge_chunks c
            JOIN knowledge_documents d
              ON d.id = c.document_id AND d.tenant_id = c.tenant_id
            WHERE c.tenant_id = $1
              -- ADR-003 lifecycle: archived documents are retained for
              -- recovery but are never a retrieval source.
              AND d.status = 'active'
              AND ($4::text IS NULL OR c.embedding_model IS NULL OR c.embedding_model = $4)
              {source_filter}
            ORDER BY c.embedding <=> $2::vector
            LIMIT $3
            """

        async with self.db._connection_pool.acquire() as conn, conn.transaction():
            await conn.execute(_ITERATIVE_SCAN_SQL)
            rows = await conn.fetch(sql, *params)
            return [
                KnowledgeMatch(
                    chunk_id=row["chunk_id"],
                    document_id=row["document_id"],
                    tenant_id=row["tenant_id"],
                    content=row["content"],
                    source=KnowledgeSource(row["source"]),
                    provenance=row["provenance"],
                    document_version=row["version"],
                    sequence=row["sequence"],
                    similarity=float(row["similarity"]),
                    dense_score=float(row["similarity"]),
                    external_id=row["external_id"],
                )
                for row in rows
            ]

    async def documents_without_chunks(self, embedding_model: str) -> List[KnowledgeDocument]:
        """Documents of every tenant with no chunk from ``embedding_model``. Scheduled job only."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT d.id, d.tenant_id, d.source, d.provenance, d.version, d.status,
                       d.content, d.external_id
                FROM knowledge_documents d
                WHERE NOT EXISTS (
                    SELECT 1 FROM knowledge_chunks c
                    WHERE c.document_id = d.id AND c.tenant_id = d.tenant_id
                      AND c.embedding_model = $1
                )
                ORDER BY d.id
                """,
                embedding_model,
            )
        return [
            KnowledgeDocument(
                **{
                    **dict(row),
                    "source": KnowledgeSource(row["source"]),
                    "status": KnowledgeStatus(row["status"]),
                }
            )
            for row in rows
        ]

    async def index_document(
        self,
        document: KnowledgeDocument,
        chunks: List[KnowledgeChunk],
        embeddings: List[List[float]],
        embedding_model: str,
    ) -> None:
        """Replace one document's chunks, unless it changed or was indexed meanwhile."""
        async with self.db.transaction() as conn:
            unchanged = await conn.fetchval(
                """
                SELECT 1 FROM knowledge_documents
                WHERE id = $1 AND tenant_id = $2 AND content = $3
                FOR UPDATE
                """,
                document.id,
                document.tenant_id,
                document.content,
            )
            indexed = await conn.fetchval(
                """
                SELECT 1 FROM knowledge_chunks
                WHERE document_id = $1 AND tenant_id = $2 AND embedding_model = $3
                LIMIT 1
                """,
                document.id,
                document.tenant_id,
                embedding_model,
            )
            if not unchanged or indexed:
                return
            await conn.execute(
                "DELETE FROM knowledge_chunks WHERE document_id = $1 AND tenant_id = $2",
                document.id,
                document.tenant_id,
            )
            await insert_chunks(conn, chunks, embeddings)

    async def label_unlabelled_chunks(self, embedding_model: str) -> None:
        """Record the current model on chunks stored before models were tracked."""
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE knowledge_chunks SET embedding_model = $1 WHERE embedding_model IS NULL",
                embedding_model,
            )

    async def lexical_search(
        self,
        tenant_id: str,
        query_text: str,
        limit: int = 5,
        source_type: Optional[KnowledgeSource] = None,
    ) -> List[KnowledgeMatch]:
        """Return tenant-scoped chunk matches ordered by lexical relevance.

        Uses PostgreSQL full-text search: ``plainto_tsquery`` converts the
        user query to a tsquery (implicit AND between terms), and
        ``ts_rank`` scores matches against the pre-computed
        ``search_vector``. ``arc_matching_chunks`` finds the matches, because
        row-level security keeps this query from using the GIN index itself.

        The SQL boundary is the security boundary: chunks are filtered by
        ``tenant_id`` and joined to their owning document within the same
        tenant, so a tenant B query can never observe tenant A chunks.

        When ``source_type`` is provided, only documents whose
        ``knowledge_documents.source`` matches are included in the
        candidate set.
        """
        if limit < 1:
            raise ValueError("Search limit must be a positive integer")

        if source_type is not None:
            sql = """
                SELECT c.id AS chunk_id,
                       c.document_id,
                       c.tenant_id,
                       c.content,
                       c.sequence,
                       d.source,
                       d.provenance,
                       d.version,
                       d.external_id,
                       ts_rank(c.search_vector,
                               plainto_tsquery('english', $2)) AS rank
                FROM knowledge_chunks c
                JOIN knowledge_documents d
                  ON d.id = c.document_id AND d.tenant_id = c.tenant_id
                WHERE c.tenant_id = $1
                  AND c.id IN (SELECT arc_matching_chunks($1, plainto_tsquery('english', $2)))
                  AND d.status = 'active'
                  AND d.source = $4
                ORDER BY rank DESC
                LIMIT $3
                """
            params = (tenant_id, query_text, limit, source_type.value)
        else:
            sql = """
                SELECT c.id AS chunk_id,
                       c.document_id,
                       c.tenant_id,
                       c.content,
                       c.sequence,
                       d.source,
                       d.provenance,
                       d.version,
                       d.external_id,
                       ts_rank(c.search_vector,
                               plainto_tsquery('english', $2)) AS rank
                FROM knowledge_chunks c
                JOIN knowledge_documents d
                  ON d.id = c.document_id AND d.tenant_id = c.tenant_id
                WHERE c.tenant_id = $1
                  AND c.id IN (SELECT arc_matching_chunks($1, plainto_tsquery('english', $2)))
                  AND d.status = 'active'
                ORDER BY rank DESC
                LIMIT $3
                """
            params = (tenant_id, query_text, limit)

        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
            return [
                KnowledgeMatch(
                    chunk_id=row["chunk_id"],
                    document_id=row["document_id"],
                    tenant_id=row["tenant_id"],
                    content=row["content"],
                    source=KnowledgeSource(row["source"]),
                    provenance=row["provenance"],
                    document_version=row["version"],
                    sequence=row["sequence"],
                    similarity=float(row["rank"]),
                    lexical_score=float(row["rank"]),
                    external_id=row["external_id"],
                )
                for row in rows
            ]
