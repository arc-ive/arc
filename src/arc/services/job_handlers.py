"""What each kind of job does, and the plain reason shown when it fails."""

from starlette.concurrency import run_in_threadpool

from arc.db.connection import NotFoundError
from arc.domain.models import Job, KnowledgeSource, TenantContext
from arc.security.authorization import (
    CONNECTOR_SYNC,
    KNOWLEDGE_CREATE,
    SKILL_CREATE,
    AuthorizationService,
)
from arc.security.models import AuthenticatedPrincipal, Permission
from arc.services.connector_sync import ConnectorSyncError
from arc.services.document_extraction import (
    EmptyExtractionError,
    ExtractionError,
    ExtractionUnavailableError,
    UnsupportedFormatError,
    extract,
)
from arc.services.domain import TenantSuspendedError
from arc.services.embeddings import EmbeddingError
from arc.services.jobs import DoNotRetry, JobError
from arc.services.llm import AiQuotaError, LlmConfigurationError, LlmError
from arc.services.ocr import get_ocr_settings
from arc.services.pii import PiiGuardError
from arc.services.skill_extraction import (
    DocumentGoneError,
    ModelMissingError,
    TextTooLongError,
)

CONNECTOR_SYNC_JOB = "connector.sync"
UPLOAD_JOB = "knowledge.upload"
APPROVAL_SWEEP_JOB = "approvals.expire"
WEBHOOK_SWEEP_JOB = "webhooks.retry"
EXTRACTION_JOB = "skills.extract"
PRUNE_JOB = "jobs.prune"
REINDEX_JOB = "knowledge.reindex"

# Queued files live in the database, so one company cannot queue without end.
MAX_WAITING_UPLOADS = 25

# Another attempt cannot fix these; everything else is retried.
_PERMANENT_SYNC_ERRORS = {
    "auth_failed",
    "capability_disabled",
    "invalid_record",
    "invalid_target",
    "missing_credential",
    "unsupported_provider",
}

ERROR_MESSAGES = {
    "ai_failed": "The AI model could not be reached.",
    "ai_limit_reached": "The AI usage limit is used up. This continues when it resets.",
    "ai_not_configured": "Reading skills from documents needs a real AI model.",
    "auth_failed": "The provider rejected the credential.",
    "capability_disabled": "Connector sync is turned off for this company.",
    "connector_not_found": "The connector no longer exists.",
    "credential_resolution_failed": "The credential could not be read.",
    "document_not_found": "One of the documents no longer exists.",
    "document_too_long": "The document is too long to read. Split it into smaller ones.",
    "embedding_failed": "The content could not be indexed.",
    "empty_text": "No readable text was found in the file.",
    "extraction_unavailable": "This file type cannot be read right now.",
    "invalid_input": "The document details are not valid.",
    "invalid_provider_response": "The provider sent an unexpected reply.",
    "invalid_record": "A record from the provider could not be stored.",
    "invalid_target": "The connector target is not valid.",
    "missing_credential": "No credential is configured for this connector.",
    "not_permitted": "The person who asked no longer has permission.",
    "pii_guard_failed": "Personal information could not be removed, so nothing was stored.",
    "rate_limited": "The provider is rate limiting requests.",
    "transport_error": "The provider could not be reached.",
    "unreadable_file": "The file could not be read.",
    "unsupported_format": "This file type cannot be read.",
    "unsupported_provider": "This provider is not supported.",
    "worker_lost": "The server stopped before the work finished.",
}


def error_message(error_kind: str | None) -> str | None:
    if error_kind is None:
        return None
    return ERROR_MESSAGES.get(error_kind, "Something went wrong.")


async def _member_context(tenant_contexts, job: Job, permission: Permission) -> TenantContext:
    """The person must still be a member who holds the permission when the job runs."""
    try:
        context = await tenant_contexts.create_tenant_context(job.tenant_id, job.created_by)
    except (NotFoundError, TenantSuspendedError, ValueError):
        raise DoNotRetry("not_permitted")
    principal = AuthenticatedPrincipal(user_id=context.user_id)
    authorization = AuthorizationService({context.user_id: context.application_role})
    if not authorization.has_permission(principal, permission):
        raise DoNotRetry("not_permitted")
    return context


def connector_sync_handler(tenant_contexts, sync_service):
    async def handle(job: Job) -> dict:
        context = await _member_context(tenant_contexts, job, CONNECTOR_SYNC)
        try:
            result = await sync_service.sync(context, job.payload["connector_id"])
        except NotFoundError:
            raise DoNotRetry("connector_not_found")
        except ConnectorSyncError as exc:
            failure = DoNotRetry if exc.error_kind in _PERMANENT_SYNC_ERRORS else JobError
            raise failure(exc.error_kind)
        return {"items_fetched": result.items_fetched}

    return handle


def upload_handler(tenant_contexts, jobs, knowledge_service, get_ocr):
    async def handle(job: Job) -> dict:
        context = await _member_context(tenant_contexts, job, KNOWLEDGE_CREATE)
        upload = await jobs.repository.get_upload(context.tenant_id, job.id)
        if upload is None:
            raise DoNotRetry("unreadable_file")
        try:
            # Parsing and OCR block, so they never run on the event loop.
            extracted = await run_in_threadpool(
                extract, upload.data, upload.filename, get_ocr(), get_ocr_settings()["max_pages"]
            )
        except UnsupportedFormatError:
            raise DoNotRetry("unsupported_format")
        except EmptyExtractionError:
            raise DoNotRetry("empty_text")
        except ExtractionUnavailableError:
            raise JobError("extraction_unavailable")
        except ExtractionError:
            raise DoNotRetry("unreadable_file")
        try:
            document = await knowledge_service.ingest_document(
                context=context,
                source=KnowledgeSource(upload.source),
                provenance=upload.provenance,
                content=extracted.text,
                # A second delivery of this job must not create a second document.
                external_id=upload.external_id or f"upload:{job.id}",
            )
        except ValueError:
            raise DoNotRetry("invalid_input")
        except PiiGuardError:
            raise JobError("pii_guard_failed")
        except EmbeddingError:
            raise JobError("embedding_failed")
        except AiQuotaError as exc:
            raise JobError("ai_limit_reached", retry_at=exc.resets_at)
        return {
            "document_id": document.id,
            "detected_format": extracted.detected_format.value,
            "extracted_characters": extracted.char_count,
            # Machine-read text cites like a real text layer, so say which it was (ADR-014).
            "ocr_used": extracted.ocr_used,
            "ocr_provider": extracted.ocr_provider,
        }

    return handle


def extraction_handler(tenant_contexts, extraction_service):
    async def handle(job: Job) -> dict:
        context = await _member_context(tenant_contexts, job, SKILL_CREATE)
        try:
            return await extraction_service.extract(context, job.id, job.payload["document_ids"])
        except DocumentGoneError:
            raise DoNotRetry("document_not_found")
        except TextTooLongError:
            raise DoNotRetry("document_too_long")
        except (ModelMissingError, LlmConfigurationError):
            raise DoNotRetry("ai_not_configured")
        except LlmError:
            raise JobError("ai_failed")
        except EmbeddingError:
            raise JobError("embedding_failed")
        except PiiGuardError:
            raise JobError("pii_guard_failed")
        except AiQuotaError as exc:
            raise JobError("ai_limit_reached", retry_at=exc.resets_at)

    return handle
