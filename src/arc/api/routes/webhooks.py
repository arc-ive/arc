import logging
from typing import Any, Dict, Optional

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
)
from arc.db.connection import NotFoundError
from arc.domain.models import (
    TenantContext,
    WebhookEvent,
)
from arc.security.authorization import (
    WEBHOOK_PROCESS,
    WEBHOOK_READ,
)
from arc.security.dependencies import (
    require_tenant_permission,
)
from arc.services.webhook_ingestion import (
    MAX_BODY_BYTES,
    WebhookAuthenticationError,
    WebhookIngestionError,
    WebhookIngestionService,
    WebhookValidationError,
)
from arc.services.webhook_pipeline import (
    WebhookPipelineService,
    WebhookProcessingError,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _webhook_event_payload(event: WebhookEvent, duplicate: bool) -> Dict[str, Any]:
    """Serialize a WebhookEvent without exposing any payload content."""
    return {
        "id": event.id,
        "tenant_id": event.tenant_id,
        "endpoint_id": event.endpoint_id,
        "event_id": event.event_id,
        "event_type": event.event_type,
        "status": event.status.value,
        "payload_size_bytes": event.payload_size_bytes,
        "created_at": event.created_at.isoformat(),
        "duplicate": duplicate,
        "error_kind": event.error_kind,
        "retry_count": event.retry_count,
        "max_retries": event.max_retries,
        "next_retry_at": event.next_retry_at.isoformat() if event.next_retry_at else None,
        "processed_at": event.processed_at.isoformat() if event.processed_at else None,
    }


async def _read_capped_body(request: Request, max_bytes: int) -> bytes:
    """Read a request body under a hard cumulative byte cap.

    Production-readiness hardening for webhook ingestion (Bala's approved
    PR #34 review follow-up): the previous ``await request.body()`` buffered
    the complete UNAUTHENTICATED body in memory before any size check.

    Behavior:
    - Content-Length is an EARLY-REJECTION FAST PATH only. It is
      client-controlled, so it never counts as enforcement; when it is
      absent, non-numeric, chunked, or lying, the streaming cap below is
      the actual limit.
    - Otherwise the body is consumed incrementally via ``request.stream()``
      and the read STOPS as soon as cumulative size exceeds ``max_bytes``.
      The remaining stream is intentionally NOT drained (draining would
      defeat the protection). On Uvicorn this is safe by construction:
      socket reads are paused at the protocol's own 64 KB high-water mark,
      and a response returned with an unconsumed body closes the
      connection instead of reusing it.
    - Bodies up to and including the cap are returned EXACTLY as received
      so HMAC verification keeps operating over the precise raw bytes.
    """
    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Webhook body cannot exceed {max_bytes} bytes",
        )

    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Webhook body cannot exceed {max_bytes} bytes",
            )
    return bytes(buffer)


@router.post(
    "/webhooks/{endpoint_id}/events",
    responses={401: AUTHENTICATED_ERROR_RESPONSES[401]},
)
async def ingest_webhook_event(
    endpoint_id: str,
    request: Request,
    webhook_ingestion_service: WebhookIngestionService = Depends(
        lambda: app_context.webhook_ingestion_service
    ),
    webhook_pipeline_service: WebhookPipelineService = Depends(
        lambda: app_context.webhook_pipeline_service
    ),
) -> Dict[str, Any]:
    """Receive one inbound webhook delivery and automatically dispatch
    to the downstream Skill pipeline (Issue #138, V2-ADR-017, PRD 17).

    NOT RBAC-gated by design (ADR-001 webhook security boundary):
    external senders hold no Arc identity. Authentication is per-endpoint
    HMAC-SHA256 over ``{timestamp}.{raw_body}`` with the signing secret
    and tenant binding provisioned exclusively through environment
    configuration; request input can never select a tenant.

    All authentication failures are UNIFORM 401s so senders cannot
    enumerate valid endpoints. Duplicate deliveries are idempotent:
    they return the original record with ``duplicate=true`` instead of
    creating a second row. Raw payloads are never persisted or returned.

    After successful ingestion, the event is automatically dispatched
    through the configured Skill pipeline (WebhookPipelineService).
    On success the event transitions to ``processed``. On pipeline
    failure the event transitions to ``failed`` (or remains ``processing``
    if the failure-status write itself fails). The response body
    reflects the actual persisted state. The ingestion HTTP status
    remains 200 to reflect the actual persisted state.
    """
    body = await _read_capped_body(request, MAX_BODY_BYTES)
    timestamp_header = request.headers.get("X-Arc-Timestamp", "")
    signature_header = request.headers.get("X-Arc-Signature", "")

    try:
        result = await webhook_ingestion_service.ingest(
            endpoint_id, timestamp_header, signature_header, body
        )
    except WebhookAuthenticationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook authentication failed",
        )
    except WebhookValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except WebhookIngestionError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook ingestion failed",
        )

    # Automatic dispatch (Issue #138, V2-ADR-017): route non-duplicate
    # events through the Skill pipeline immediately after ingestion.
    # Duplicate deliveries are already recorded; pipeline processing
    # is NOT re-triggered to avoid duplicate downstream execution.
    #
    # After process() completes (success or failure), the event's actual
    # DB state is re-read so the response body is accurate. Three paths:
    #   A) claim_for_processing fails → event remains received
    #   B) claim succeeds, downstream fails → event transitions to failed
    #   C) claim succeeds, mark_failed fails → event stuck in processing
    event_to_return = result.event
    if not result.duplicate:
        try:
            await webhook_pipeline_service.process(result.event.tenant_id, result.event.event_id)
        except Exception:
            logger.warning(
                "Webhook auto-dispatch failed for event '%s' in tenant '%s'",
                result.event.event_id,
                result.event.tenant_id,
                extra={
                    "endpoint_id": endpoint_id,
                    "event_id": result.event.event_id,
                    "tenant_id": result.event.tenant_id,
                },
                exc_info=True,
            )
        # Re-read the actual persisted state regardless of success or failure.
        # process() may have transitioned the event to processed/failed/processing.
        try:
            event_to_return = await webhook_ingestion_service.get_event_by_id(
                result.event.event_id, result.event.tenant_id
            )
        except NotFoundError:
            pass

    return _webhook_event_payload(event_to_return, result.duplicate)


@router.get("/tenants/{tenant_id}/webhooks/events", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_webhook_events(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(WEBHOOK_READ)),
    webhook_ingestion_service: WebhookIngestionService = Depends(
        lambda: app_context.webhook_ingestion_service
    ),
) -> Dict[str, Any]:
    """List the caller's tenant webhook event records.

    Protected: requires a trusted X-10 tenant context and the
    ``webhook:read`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context (403 on mismatch). Only safe
    envelope metadata is returned; payload content was never stored.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    events, total = await webhook_ingestion_service.list_events_paginated(
        context, params.limit, params.offset
    )
    return paginate([_webhook_event_payload(event, False) for event in events], total, params)


@router.post("/tenants/{tenant_id}/webhooks/process", responses=AUTHENTICATED_ERROR_RESPONSES)
async def process_webhook_event(
    tenant_id: str,
    event_id: str = Query(..., description="Sender-supplied event identifier"),
    context: TenantContext = Depends(require_tenant_permission(WEBHOOK_PROCESS)),
    webhook_pipeline_service: WebhookPipelineService = Depends(
        lambda: app_context.webhook_pipeline_service
    ),
) -> Dict[str, Any]:
    """Process a received webhook event through the downstream pipeline.

    Protected: requires a trusted X-10 tenant context and the
    ``webhook:process`` permission. The path ``tenant_id`` is validated
    for consistency against the trusted context (403 on mismatch).

    Atomically claims the event (received -> processing), resolves the
    configured downstream Skill action, and executes it through the
    existing SkillExecutionService. On success the event transitions
    to ``processed``; on failure it transitions to ``failed``,
    ``retrying`` or ``dead_letter`` with a safe error category. At most
    one caller can claim a given event. Calling this for a
    ``dead_letter`` event replays it with a fresh retry budget.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        result = await webhook_pipeline_service.process(
            tenant_id, event_id, replay_dead_letter=True
        )
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Webhook event not found or not in 'received' status",
        )
    except WebhookProcessingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook processing failed",
        )

    return result
