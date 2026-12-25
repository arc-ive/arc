"""Knowledge service for the Arc Company Brain foundation.

The KnowledgeService accepts a trusted ``TenantContext`` established by
X-10 and derives the tenant boundary from it. The service never queries
tenancy tables, never authenticates users, and never authorizes callers.

The critical security boundary is the PII guard:

    RAW CONTENT
        ↓
    PII Guard (PiiGuardService)
        ↓
    SANITIZED CONTENT
        ↓
    PERSISTENCE

The service reuses the existing ``PiiGuardService`` (Microsoft Presidio).
It never copies PII detection logic and never instantiates a second PII
implementation. If sanitization fails, the service fails closed: no
unsanitized content is persisted and a PiiGuardError is raised.
"""

import uuid
from datetime import datetime, timezone
from typing import Optional

from starlette.concurrency import run_in_threadpool

from arc.db.connection import ConcurrentUpdateError, DatabaseError, DuplicateKeyError, NotFoundError
from arc.domain.models import (
    KnowledgeDocument,
    KnowledgeSource,
    KnowledgeStatus,
    TenantContext,
)
from arc.repositories import KnowledgeRepository
from arc.services.pii import PiiGuardService
from arc.services.retrieval import RetrievalService
from arc.services.skill_sources import definitions_of, quote_stands, sources_of

# Bounded optimistic-locking retries for concurrent re-ingestion
# (Issue #234). Each failed attempt implies another writer committed
# first; N concurrent writers can cost a given writer at most N-1 losses
# before every competitor has committed and stopped. The cap is sized
# above that worst case for any realistic burst and fails loud (instead
# of spinning forever) if convergence is ever not reached.
_REINGEST_MAX_ATTEMPTS = 10


class KnowledgeService:
    """Domain service for tenant-scoped knowledge document operations."""

    def __init__(
        self,
        knowledge_repo: KnowledgeRepository,
        pii_guard: Optional[PiiGuardService] = None,
        indexer: Optional[RetrievalService] = None,
        skill_service=None,
    ):
        self.knowledge_repo = knowledge_repo
        self.pii_guard = pii_guard if pii_guard is not None else PiiGuardService()
        self.indexer = indexer
        # Set by the application: skills are built after knowledge.
        self.skill_service = skill_service

    async def _flag_skills(
        self, context: TenantContext, document: KnowledgeDocument, new_text: Optional[str]
    ) -> None:
        """Ask a person to look at each skill whose quoted words are about to disappear.

        Runs before the write: if flagging fails nothing changed and the caller can try
        again, while a repeated write of the same text would never flag anything.
        """
        if self.skill_service is None:
            return
        if new_text is None:
            reason = f"The document {document.provenance} was removed or archived."
        else:
            reason = f"Words this skill quotes are no longer in {document.provenance}."
        for skill in await self.skill_service.skills_citing(context, document.id):
            quotes = {
                source.quote
                for definition in definitions_of(skill)
                for source in sources_of(definition)
                if source.document_id == document.id
            }
            if new_text is None or any(
                quote_stands(quote, document.content) and not quote_stands(quote, new_text)
                for quote in quotes
            ):
                await self.skill_service.flag_for_review(
                    context, skill.id, reason=reason, document_id=document.id
                )

    async def ingest_document(
        self,
        context: TenantContext,
        source: KnowledgeSource,
        provenance: str,
        content: str,
        version: int = 1,
        external_id: Optional[str] = None,
    ) -> KnowledgeDocument:
        """Sanitize and persist a knowledge document for a tenant.

        The ``context`` must be an already-validated TenantContext
        established by X-10's TenantContextService. The tenant boundary is
        derived exclusively from it; tenant identifiers supplied by an
        untrusted payload are never accepted.

        Raw content is ALWAYS passed through ``PiiGuardService`` first —
        including on re-ingestion of an existing logical document
        (ADR-003). If sanitization fails (PiiGuardError), nothing is
        persisted and the exception propagates (fail closed).

        Identity and re-ingestion (ADR-003): when ``external_id`` is
        provided, the logical document is ``(tenant_id, source,
        external_id)``:

        - no existing document → create (version 1);
        - existing document with identical sanitized content → returned
          unchanged (idempotent redelivery; no version bump, no chunk churn);
        - existing document with different sanitized content → new chunks
          and embeddings are prepared entirely in memory FIRST (embedding
          failure aborts before any write), then the document is updated in
          place with ``version = version + 1`` and its whole chunk set
          replaced atomically;
        - a concurrent first delivery of the same identity loses the insert
          race at the database identity index and is re-resolved through the
          identical/changed-content logic above;
        - concurrent re-ingestions of an existing document serialize through
          optimistic locking (Issue #234): each changed-content write
          contributes exactly one version increment, and a loser re-decides
          against freshly resolved state instead of overwriting the winner.

        When ``external_id`` is omitted, behavior is unchanged from the
        original foundation: every ingestion creates a new document.

        With an ``indexer`` configured, a created or updated document and
        ALL of its chunks are written inside ONE database transaction, so
        there is never a document without its complete index, nor a partial
        chunk set.
        """
        if not isinstance(source, KnowledgeSource):
            raise ValueError(f"Invalid knowledge source: {source!r}")
        if not provenance:
            raise ValueError("Knowledge document provenance cannot be empty")
        if not content:
            raise ValueError("Knowledge document content cannot be empty")
        if not isinstance(version, int) or version < 1:
            raise ValueError("Knowledge document version must be a positive integer")
        if external_id is not None:
            if not isinstance(external_id, str) or not external_id:
                raise ValueError(
                    "Knowledge document external_id must be a non-empty string when provided"
                )
            if len(external_id) > 255:
                raise ValueError("Knowledge document external_id cannot exceed 255 characters")

        # PII boundary first — on every path, including re-ingestion.
        sanitized = await run_in_threadpool(self.pii_guard.sanitize, content)
        sanitized_text = sanitized.sanitized_text

        existing: Optional[KnowledgeDocument] = None
        if external_id is not None:
            try:
                existing = await self.knowledge_repo.get_by_external_id(
                    external_id, source, context.tenant_id
                )
            except NotFoundError:
                existing = None

        if existing is not None:
            return await self._reingest_existing(context, source, existing, sanitized_text)

        document = KnowledgeDocument(
            id=str(uuid.uuid4()),
            tenant_id=context.tenant_id,
            source=source,
            provenance=provenance,
            version=version,
            status=KnowledgeStatus.ACTIVE,
            content=sanitized_text,
            external_id=external_id,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        prepared = await self._prepare_or_none(context, document)
        return await self._create(context, document, prepared)

    async def _reingest_existing(
        self,
        context: TenantContext,
        source: KnowledgeSource,
        existing: KnowledgeDocument,
        sanitized_text: str,
    ) -> KnowledgeDocument:
        """Apply ADR-003 re-ingestion semantics to one resolved document.

        Concurrency (Issue #234): the version bump is applied with
        optimistic locking. The update is predicated on the version this
        writer observed (``expected_version``), so a concurrent writer
        that committed first makes this update match zero rows instead of
        silently overwriting its increment. The loser re-resolves fresh
        state and re-decides (changed content retries with the new
        version; now-identical content returns idempotently), so every
        successful changed-content write contributes exactly one version
        increment. No database lock is held while preparing chunks and
        embeddings: each attempt prepares entirely in memory first, then
        performs ONE short conditional transaction, preserving the
        fail-closed ordering (embedding failure aborts before any write)
        and the document+chunks atomicity of every committed attempt.
        """
        if existing.source != source or existing.tenant_id != context.tenant_id:
            # Defensive re-check; resolution is already tenant/source-scoped.
            raise ValueError("Resolved knowledge document does not match the trusted identity")

        for _ in range(_REINGEST_MAX_ATTEMPTS):
            version = existing.version + 1
            if existing.content == sanitized_text:
                # Idempotent redelivery: same logical document, unchanged content.
                # Backfill for Issue #214: reference documents seeded via raw
                # SQL have no chunks. If the existing document has no chunks,
                # treat it as needing chunk creation rather than returning it
                # as-is.
                indexed, stale = await self._index_state(existing.id, existing.tenant_id)
                if indexed and not stale:
                    return existing
                if stale:
                    # Re-embedding with another model is not a content change.
                    version = existing.version

            updated = KnowledgeDocument(
                id=existing.id,
                tenant_id=existing.tenant_id,
                source=existing.source,
                provenance=existing.provenance,
                version=version,
                status=existing.status,
                content=sanitized_text,
                external_id=existing.external_id,
                created_at=existing.created_at,
                updated_at=datetime.now(timezone.utc),
            )

            prepared = await self._prepare_or_none(context, updated)
            if prepared is not None:
                chunks, embeddings = prepared.chunks, prepared.embeddings
            else:
                chunks, embeddings = [], []
            if existing.content != sanitized_text:
                await self._flag_skills(context, existing, sanitized_text)
            try:
                return await self.knowledge_repo.update_document_with_chunks(
                    updated,
                    chunks,
                    embeddings,
                    expected_version=existing.version,
                    expected_updated_at=existing.updated_at,
                    changed_by=context.user_id,
                )
            except ConcurrentUpdateError:
                # Another writer committed first: re-resolve and re-decide
                # against fresh state. A deleted row surfaces NotFoundError
                # here (fail closed: the document vanished mid-flight).
                existing = await self.knowledge_repo.get_by_id(existing.id, context.tenant_id)
                continue
        raise DatabaseError(
            f"Concurrent re-ingestion of knowledge document {existing.id} "
            f"in tenant {context.tenant_id} did not converge"
        )

    async def _index_state(self, document_id: str, tenant_id: str) -> tuple:
        """Return (has chunks, has chunks from another embedding model).

        Used for Issue #214 backfill: reference documents created via raw
        SQL have no chunks. When no chunks are found the re-ingestion path
        falls through to chunk creation. For non-PostgreSQL fakes (tests)
        that lack a ``db`` attribute we assume a current index exists to
        preserve the original idempotent-return behaviour.
        """
        db = getattr(self.knowledge_repo, "db", None)
        pool = getattr(db, "_connection_pool", None) if db is not None else None
        if pool is None:
            return True, False
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*) AS total,
                           COUNT(*) FILTER (WHERE embedding_model <> $3) AS stale
                    FROM knowledge_chunks
                    WHERE document_id = $1 AND tenant_id = $2
                    """,
                    document_id,
                    tenant_id,
                    getattr(self.indexer, "embedding_model", None),
                )
                return row["total"] > 0, row["stale"] > 0
        except Exception:
            return True, False

    async def _prepare_or_none(self, context: TenantContext, document: KnowledgeDocument):
        """Prepare the retrieval index in memory, or None without an indexer.

        Embedding failures propagate BEFORE any persistence/update so the
        fail-closed ordering of the original foundation is preserved.
        """
        if self.indexer is None:
            return None
        return await self.indexer.prepare_index(context, document)

    async def _create(
        self,
        context: TenantContext,
        document: KnowledgeDocument,
        prepared,
    ) -> KnowledgeDocument:
        """Create a document (plus its prepared chunks atomically)."""
        try:
            if prepared is not None:
                return await self.knowledge_repo.create_document_with_chunks(
                    document, prepared.chunks, prepared.embeddings
                )
            return await self.knowledge_repo.create(document)
        except DuplicateKeyError:
            # Concurrent first delivery of the SAME logical identity won the
            # race at the database identity index (ADR-003). Re-resolve and
            # apply the identical/changed-content semantics to the winner.
            if document.external_id is None:
                raise
            try:
                winner = await self.knowledge_repo.get_by_external_id(
                    document.external_id, document.source, context.tenant_id
                )
            except NotFoundError:
                raise
            return await self._reingest_existing(context, document.source, winner, document.content)

    async def get_document(self, context: TenantContext, document_id: str) -> KnowledgeDocument:
        """Get a knowledge document by ID within a tenant."""
        return await self.knowledge_repo.get_by_id(document_id, context.tenant_id)

    async def delete_document(self, context: TenantContext, document_id: str) -> None:
        """Delete a knowledge document within a tenant.

        The ``context`` must be an already-validated TenantContext
        established by X-10's TenantContextService.  The tenant boundary is
        derived exclusively from it.  Dependent chunks are removed by the
        database ON DELETE CASCADE.  Raises ``NotFoundError`` when the
        document does not exist in the given tenant.
        """
        document = await self.knowledge_repo.get_by_id(document_id, context.tenant_id)
        await self._flag_skills(context, document, None)
        await self.knowledge_repo.delete_by_id(document_id, context.tenant_id)

    async def list_versions(
        self, context: TenantContext, document_id: str, limit: int, offset: int
    ) -> tuple:
        """Versions of a document, newest first, and the total count."""
        await self.knowledge_repo.get_by_id(document_id, context.tenant_id)
        return await self.knowledge_repo.list_versions(
            document_id, context.tenant_id, limit, offset
        )

    async def get_version(self, context: TenantContext, document_id: str, version: int) -> dict:
        return await self.knowledge_repo.get_version(document_id, context.tenant_id, version)

    async def update_document(
        self,
        context: TenantContext,
        document_id: str,
        source: Optional[KnowledgeSource] = None,
        provenance: Optional[str] = None,
        content: Optional[str] = None,
        status: Optional[KnowledgeStatus] = None,
    ) -> KnowledgeDocument:
        """Update a knowledge document by ID within a tenant.

        The ``context`` must be an already-validated TenantContext
        established by X-10's TenantContextService.  The tenant boundary is
        derived exclusively from it.  The document is identified by its
        stable ``document_id``; ``external_id`` is not modified.

        Only provided fields are updated. If ``content`` is provided and the
        sanitized text differs from the stored content, the version is
        incremented and the document is re-indexed atomically (reusing the
        ADR-003 re-ingestion path). If the sanitized content is identical,
        the update is idempotent: version does not increment and the
        existing chunk set is left untouched. Metadata-only changes
        (source/provenance/status) never increment the version and never
        touch the chunk set.
        """
        if not any(
            [source is not None, provenance is not None, content is not None, status is not None]
        ):
            raise ValueError("At least one field must be provided for update")

        sanitized_text: Optional[str] = None
        if content is not None:
            if not content:
                raise ValueError("Knowledge document content cannot be empty")
            sanitized = await run_in_threadpool(self.pii_guard.sanitize, content)
            sanitized_text = sanitized.sanitized_text

        # A concurrent writer makes the conditional write fail: re-read and apply
        # the provided fields on top of its result instead of overwriting it.
        for _ in range(_REINGEST_MAX_ATTEMPTS):
            existing = await self.knowledge_repo.get_by_id(document_id, context.tenant_id)
            new_source = source if source is not None else existing.source
            new_provenance = provenance if provenance is not None else existing.provenance
            new_status = status if status is not None else existing.status
            new_content = sanitized_text if sanitized_text is not None else existing.content

            content_changed = new_content != existing.content
            metadata_changed = (
                new_source != existing.source
                or new_provenance != existing.provenance
                or new_status != existing.status
            )
            if not content_changed and not metadata_changed:
                return existing

            updated = KnowledgeDocument(
                id=existing.id,
                tenant_id=existing.tenant_id,
                source=new_source,
                provenance=new_provenance,
                version=existing.version + 1 if content_changed else existing.version,
                status=new_status,
                content=new_content,
                external_id=existing.external_id,
                created_at=existing.created_at,
                updated_at=datetime.now(timezone.utc),
            )
            archived = existing.status != new_status == KnowledgeStatus.ARCHIVED
            try:
                if not content_changed:
                    if archived:
                        await self._flag_skills(context, existing, None)
                    return await self.knowledge_repo.update_document_metadata(
                        updated, expected_updated_at=existing.updated_at
                    )
                prepared = await self._prepare_or_none(context, updated)
                await self._flag_skills(context, existing, None if archived else new_content)
                return await self.knowledge_repo.update_document_with_chunks(
                    updated,
                    prepared.chunks if prepared is not None else [],
                    prepared.embeddings if prepared is not None else [],
                    expected_version=existing.version,
                    expected_updated_at=existing.updated_at,
                    changed_by=context.user_id,
                )
            except ConcurrentUpdateError:
                continue
        raise DatabaseError(
            f"Concurrent updates of knowledge document {document_id} "
            f"in tenant {context.tenant_id} did not converge"
        )

    async def list_documents_paginated(
        self, context: TenantContext, limit: int, offset: int
    ) -> tuple:
        """List ACTIVE knowledge documents with LIMIT/OFFSET and total count."""
        return await self.knowledge_repo.list_for_tenant_paginated(context.tenant_id, limit, offset)

    async def archive_superseded(
        self,
        context: TenantContext,
        source: KnowledgeSource,
        provenance: str,
        external_id: str,
    ) -> None:
        """Retire the document a record was stored under before its identity changed."""
        await self.knowledge_repo.archive_superseded(
            context.tenant_id, source, provenance, external_id
        )
