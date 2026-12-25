from typing import Any, Dict, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    IntelligenceQueryRequest,
    KnowledgeCreateRequest,
    KnowledgeUpdateRequest,
)
from arc.db.connection import NotFoundError
from arc.domain.models import (
    IntelligenceAnswer,
    KnowledgeDocument,
    KnowledgeMatch,
    KnowledgeSource,
    TenantContext,
)
from arc.repositories.jobs import JobUpload
from arc.security.authorization import (
    KNOWLEDGE_CREATE,
    KNOWLEDGE_DELETE,
    KNOWLEDGE_READ,
    KNOWLEDGE_UPDATE,
    AuthorizationService,
)
from arc.security.dependencies import (
    get_authenticated_principal,
    get_authorization_service,
    require_tenant_permission,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.document_extraction import (
    MAX_UPLOAD_BYTES,
    ExtractionError,
    FileTooLargeError,
    UnsupportedFormatError,
    check_readable,
)
from arc.services.embeddings import EmbeddingError
from arc.services.intelligence import UnifiedIntelligenceService
from arc.services.job_handlers import MAX_WAITING_UPLOADS, UPLOAD_JOB
from arc.services.jobs import JobService
from arc.services.knowledge import KnowledgeService
from arc.services.llm import LlmError
from arc.services.pii import PiiGuardError
from arc.services.retrieval import RetrievalService

router = APIRouter()


def _knowledge_document_payload(document: KnowledgeDocument) -> Dict[str, Any]:
    """Serialize a knowledge document for API responses.

    Only sanitized content is ever returned; raw content never reaches
    persistence or a response.
    """
    return {
        "id": document.id,
        "tenant_id": document.tenant_id,
        "source": document.source.value,
        "provenance": document.provenance,
        "version": document.version,
        "status": document.status.value,
        "content": document.content,
        "external_id": document.external_id,
        "created_at": document.created_at.isoformat(),
        "updated_at": document.updated_at.isoformat(),
    }


def _knowledge_match_response(match: KnowledgeMatch) -> Dict[str, Any]:
    """Serialize a retrieval match for API responses.

    Only sanitized content is ever returned; raw content never reaches
    persistence or a response.
    """
    return {
        "chunk_id": match.chunk_id,
        "document_id": match.document_id,
        "tenant_id": match.tenant_id,
        "content": match.content,
        "source": match.source.value,
        "provenance": match.provenance,
        "document_version": match.document_version,
        "sequence": match.sequence,
        "similarity": match.similarity,
        "dense_score": match.dense_score,
        "lexical_score": match.lexical_score,
    }


@router.get("/tenants/{tenant_id}/knowledge/search", responses=AUTHENTICATED_ERROR_RESPONSES)
async def search_knowledge(
    tenant_id: str,
    query: str = Query(min_length=1),
    limit: int = Query(default=5, ge=1, le=50),
    source_type: Optional[KnowledgeSource] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    retrieval_service: RetrievalService = Depends(lambda: app_context.retrieval_service),
):
    """Search sanitized knowledge chunks within a tenant (Secure RAG).

    Requires the same ``knowledge:read`` permission as document reads:
    retrieval is a read of the tenant's own knowledge, not a new
    capability. The trusted X-10 tenant context is the only tenant
    boundary; the path tenant is defensively required to match it (403
    otherwise). Chunks are never exposed across tenants, and only
    already-sanitized content is ever returned.

    The production embedding provider is a deferred decision; the current
    deterministic provider returns results that are correct for
    development and test suites but are NOT semantically meaningful.

    When ``source_type`` is provided, only documents whose source matches
    are included in the candidate set.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    if not query.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Search query cannot be empty",
        )

    try:
        matches = await retrieval_service.search(
            context, query, limit=limit, source_type=source_type
        )
    except EmbeddingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge search failed",
        )
    return [_knowledge_match_response(match) for match in matches]


def _intelligence_answer_response(answer: IntelligenceAnswer) -> Dict[str, Any]:
    """Serialize an IntelligenceAnswer for API responses.

    Only the answer text, citations with their titles, and retrieval metadata are
    exposed. The LLM's raw prompt is never exposed, and no security
    internals (prompt construction, provider identity, error details) are
    included.
    """
    return {
        "request_id": answer.request_id,
        "tenant_id": answer.tenant_id,
        "principal_id": answer.principal_id,
        "query": answer.query,
        "answer": answer.answer,
        "citations": answer.citations,
        "titles": answer.titles,
        "retrieval_method": answer.retrieval_method.value,
        "context_used": answer.context_used,
        "tool_executions": answer.tool_executions,
    }


@router.post("/tenants/{tenant_id}/intelligence/query", responses=AUTHENTICATED_ERROR_RESPONSES)
async def query_unified_intelligence(
    tenant_id: str,
    body: IntelligenceQueryRequest,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    intelligence_service: UnifiedIntelligenceService = Depends(
        lambda: app_context.intelligence_service
    ),
) -> Dict[str, Any]:
    """Reason over the tenant's approved knowledge (Unified Intelligence).

    The first Unified Intelligence slice: a
    tenant-scoped request is authenticated, the tenant boundary comes
    from the trusted X-10 context, retrieval produces an Approved Context
    Contract (``knowledge:read`` is reused: reasoning is a read-class
    operation over the tenant's own knowledge, not a new capability), and
    the LLM provider reasons over ONLY that approved context.

    The LLM never receives raw documents, vectors, authorization state, or
    cross-tenant content. When no approved context matches, the answer is
    ``None`` (the LLM is not invoked and nothing is invented). Fail closed:
    embedding or LLM failures map to a generic 500 with no internals
    leaked.

    The request body is explicitly validated as a JSON object before any
    field access, ``query`` as a string before ``strip()``, and ``limit``
    as a non-boolean integer. Malformed inputs return 400, never 500.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    query = body.query
    limit = body.limit

    try:
        answer = await intelligence_service.answer_query(
            context,
            query,
            limit=limit,
            principal=principal,
            authorization=authorization,
            source_type=body.source_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (EmbeddingError, LlmError):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Intelligence query failed",
        )
    return _intelligence_answer_response(answer)


@router.post("/tenants/{tenant_id}/knowledge", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_knowledge_document(
    tenant_id: str,
    knowledge_data: KnowledgeCreateRequest,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_CREATE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Create a knowledge document for a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:create`` permission. The tenant boundary is derived from
    the trusted context, never from the request payload. The path
    ``tenant_id`` is validated for consistency against the trusted context
    but is never trusted as the security boundary. Raw content is
    sanitized by the PII Guard before persistence.

    Request body fields:

    - ``source``: required, KnowledgeSource enum value.
    - ``provenance``: required, attribution string.
    - ``content``: required, raw document content (PII-sanitized before
      persistence).
    - ``version``: optional, defaults to 1.
    - ``external_id``: optional, stable writer-supplied identifier for
      logical document identity (ADR-003). When provided, re-ingestion
      of the same ``(tenant_id, source, external_id)`` with identical
      sanitized content is idempotent; changed content bumps the version
      in-place.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    source = knowledge_data.source
    provenance = knowledge_data.provenance
    content = knowledge_data.content
    version = knowledge_data.version
    external_id = knowledge_data.external_id

    try:
        document = await knowledge_service.ingest_document(
            context=context,
            source=source,
            provenance=provenance,
            content=content,
            version=version,
            external_id=external_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except PiiGuardError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge ingestion failed",
        )
    except EmbeddingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge ingestion failed",
        )

    return _knowledge_document_payload(document)


@router.post(
    "/tenants/{tenant_id}/knowledge/upload",
    status_code=status.HTTP_202_ACCEPTED,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def upload_knowledge_document(
    tenant_id: str,
    request: Request,
    file: UploadFile = File(...),
    source: KnowledgeSource = Form(...),
    provenance: Optional[str] = Form(default=None),
    external_id: Optional[str] = Form(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_CREATE)),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    """Ingest a document file into the Company Brain (issue #299).

    Protected identically to ``POST /tenants/{tenant_id}/knowledge``:
    the same ``knowledge:create`` permission, the same trusted tenant
    context, the same PII sanitization and the same ingestion path. This
    endpoint only turns a file into the text that path already accepts;
    it introduces no new trust boundary.

    Accepted: plain text, Markdown, PDF and Word — and, where a
    deployment has configured OCR (ADR-014), images and scanned PDFs.
    The format is decided by the file's own bytes, never by its name or
    declared content type — both are caller input, and dispatching a
    parser on either is how a parser gets handed something it was never
    meant to read.

    Extraction and indexing are slow, so they run as a job: this answers 202
    with its id. The job's result names the document and says whether OCR was
    used (ADR-014); a failed job says why.

    Nothing is accepted silently. An unsupported format is refused here with a
    reason naming what Arc can read (415), an oversized file before any parser
    sees it (413), and an empty one (422). A file that yields no usable text
    fails the job rather than becoming a document that would retrieve as an
    empty citation.

    ``provenance`` defaults to the uploaded filename, which is the
    closest thing to a human name the upload carries.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    # Content-Length is an EARLY-REJECTION FAST PATH only, exactly as in
    # _read_capped_body. It is client-controlled, so it never counts as
    # enforcement: when it is absent, non-numeric, chunked or simply
    # lying, the capped read below is the actual limit.
    content_length = request.headers.get("content-length")
    if (
        content_length is not None
        and content_length.isdigit()
        and int(content_length) > MAX_UPLOAD_BYTES
    ):
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit.",
        )

    # Bounded read. extract() still enforces the same limit, but it can
    # no longer be the first thing to notice: nothing reaches a PDF or
    # Word parser without having passed this.
    data = await _read_upload_capped(file, MAX_UPLOAD_BYTES)

    name = (provenance or file.filename or "Uploaded document").strip()
    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Knowledge document provenance cannot be empty",
        )
    try:
        check_readable(data, file.filename, app_context.ocr_provider)
    except FileTooLargeError as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc))
    except UnsupportedFormatError as exc:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc))
    except ExtractionError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    if await jobs.repository.waiting_uploads(context.tenant_id) >= MAX_WAITING_UPLOADS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many uploads are waiting. Try again when some have finished.",
        )

    job = await jobs.enqueue(
        UPLOAD_JOB,
        tenant_id=context.tenant_id,
        created_by=context.user_id,
        max_attempts=3,
        upload=JobUpload(
            data=data,
            filename=file.filename,
            source=source.value,
            provenance=name,
            external_id=external_id,
        ),
    )
    return {"job_id": job.id, "status": job.status}


@router.get("/tenants/{tenant_id}/knowledge/{document_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_knowledge_document(
    tenant_id: str,
    document_id: str,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Get a knowledge document by ID within a tenant.

    Protected: requires a trusted X-10 tenant context and the
        ``knowledge:read`` permission. Cross-tenant access is denied: a member
        of tenant A can never retrieve tenant B's document, and a missing
        document is indistinguishable from an inaccessible one (404). The path
        ``tenant_id`` is validated for consistency against the trusted context.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        document = await knowledge_service.get_document(context, document_id)
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found",
        )
    return _knowledge_document_payload(document)


@router.put("/tenants/{tenant_id}/knowledge/{document_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def update_knowledge_document(
    tenant_id: str,
    document_id: str,
    knowledge_data: KnowledgeUpdateRequest,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_UPDATE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Update a knowledge document by ID within a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:update`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context. The document is identified
    by its stable ``document_id``; ``external_id`` is not required and
    is not modified by this operation.

    Request body fields (all optional; omitted keys keep stored values):

    - ``source``: optional, KnowledgeSource enum value.
    - ``provenance``: optional, attribution string.
    - ``content``: optional, raw document content (PII-sanitized before
      persistence). Changing content increments the version and triggers
      full re-indexing. Identical sanitized content is idempotent:
      version does not increment and re-indexing is skipped.
    - ``status``: optional, KnowledgeStatus enum value (active/archived).

    Version semantics follow the existing ADR-003 re-ingestion model:
    changed content bumps version exactly once and replaces the entire
    chunk set atomically. Identical content results in no version bump
    and no unnecessary re-indexing.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        document = await knowledge_service.update_document(
            context=context,
            document_id=document_id,
            source=knowledge_data.source,
            provenance=knowledge_data.provenance,
            content=knowledge_data.content,
            status=knowledge_data.status,
        )
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except PiiGuardError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge update failed",
        )
    except EmbeddingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge update failed",
        )

    return _knowledge_document_payload(document)


@router.delete(
    "/tenants/{tenant_id}/knowledge/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_knowledge_document(
    tenant_id: str,
    document_id: str,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_DELETE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> None:
    """Delete a knowledge document within a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:delete`` permission.  The path ``tenant_id`` is validated
    for consistency against the trusted context.  Dependent knowledge
    chunks are removed by the database ON DELETE CASCADE.  A missing
    document returns 404; the response is indistinguishable from a
    cross-tenant access denial.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        await knowledge_service.delete_document(context, document_id)
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found",
        )


@router.get("/tenants/{tenant_id}/knowledge", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_knowledge_documents(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """List knowledge documents for a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:read`` permission. Only the caller's own tenant documents
    are returned. The path ``tenant_id`` is validated for consistency
    against the trusted context.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    documents, total = await knowledge_service.list_documents_paginated(
        context, params.limit, params.offset
    )
    return paginate([_knowledge_document_payload(d) for d in documents], total, params)


@router.get(
    "/tenants/{tenant_id}/documents/{document_id}/versions",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def list_document_versions(
    tenant_id: str,
    document_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """List the versions of a document, newest first, without their text."""
    _require_path_tenant_matches_context(tenant_id, context)
    params = PaginationParams.from_query(limit, offset)
    try:
        versions, total = await knowledge_service.list_versions(
            context, document_id, params.limit, params.offset
        )
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Knowledge document not found")
    return paginate(versions, total, params)


@router.get(
    "/tenants/{tenant_id}/documents/{document_id}/versions/{version}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def get_document_version(
    tenant_id: str,
    document_id: str,
    version: int = Path(ge=1, le=2**31 - 1),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Read the masked text of one version of a document."""
    _require_path_tenant_matches_context(tenant_id, context)
    try:
        return await knowledge_service.get_version(context, document_id, version)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Document version not found")


# Read granularity for capped uploads. Small enough that an oversized
# file is refused one chunk past the cap, large enough that a legitimate
# 20MB document is not thousands of awaits.
_UPLOAD_CHUNK_BYTES = 64 * 1024


async def _read_upload_capped(file: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded file under a hard cumulative byte cap.

    Mirrors ``_read_capped_body`` below, for multipart uploads. The
    previous ``await file.read()`` pulled the WHOLE upload into memory
    before ``extract`` checked its size, so the limit was enforced only
    after the cost it exists to avoid had already been paid.

    Reads incrementally and stops as soon as cumulative size exceeds the
    cap, so at most ``max_bytes`` plus one chunk is ever held, and no
    parser runs on an oversized file.

    A client-side ``accept`` attribute or file-picker restriction is not
    a boundary of any kind. This is.
    """
    buffer = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File is larger than the {max_bytes // (1024 * 1024)}MB limit.",
            )
    return bytes(buffer)
