"""Webhook downstream processing pipeline (Issue #102, #136).

Implements the webhook-to-Skill execution pipeline that transitions
received webhook events through processing to processed or failed.
This service is the controlled boundary between webhook ingestion and
the existing Skill/Tool execution stack.

Security invariants:

- Tenant identity comes EXCLUSELY from the endpoint configuration
  (``tenant_id``) and the authoritative tenant store (``tenant.name``).
  Request input never selects a tenant.
- The system principal (``system:webhook``) holds only
  ``WEBHOOK_PROCESSOR`` permissions (``skill:execute`` + ``tool:execute``).
  ``TenantContext.role`` (UserRole.OWNER) is invisible to the
  authorization layer and grants zero additional permissions.
- All downstream execution flows through the existing
  ``SkillExecutionService`` → ``ToolExecutionService`` boundary.
  No parallel execution path is created.
- PII Guard is applied to the ``event_type`` label before any
  downstream use. No raw payload, signing secret, or untrusted
  metadata reaches Skills or Tools.
- At most one processor can atomically claim a received event.
  Downstream execution is best-effort; a crash during processing
  leaves the event in ``processing`` status (manual recovery).
- Retries use a deterministic idempotency key derived from the
  webhook event to prevent duplicate downstream side effects
  (V2-ADR-019, Issue #136).
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Set

from arc.db.connection import NotFoundError
from arc.db.scope import tenant_scope
from arc.domain.models import (
    SkillExecutionStatus,
    TenantContext,
    UserRole,
    WebhookEvent,
    WebhookEventStatus,
)
from arc.repositories import TenantRepository, WebhookEventRepository
from arc.security.authorization import AuthorizationService
from arc.security.models import ApplicationRole, AuthenticatedPrincipal
from arc.services.pii import PiiGuardService
from arc.services.skill_execution import SkillExecutionService
from arc.services.tools import ToolDeniedError
from arc.services.webhook_config import WebhookEndpointStore

logger = logging.getLogger("arc.services.webhook_pipeline")

DEFAULT_STUCK_THRESHOLD_SECONDS = 600

# System principal for webhook-triggered execution. The user_id is
# distinguishable in audit records (ToolExecutionRecord.user_id,
# SkillExecutionResult.principal_id). The WEBHOOK_PROCESSOR role
# grants ONLY skill:execute + tool:execute.
_SYSTEM_USER_ID = "system:webhook"

# Safe, generic error kinds for pipeline failures. Raw exceptions and
# internal details never cross this boundary.
_ERROR_NO_ACTION = "no_action_configured"
_ERROR_UNKNOWN_ACTION_TYPE = "unknown_action_type"
_ERROR_CONFIGURATION = "configuration_error"
_ERROR_DOWNSTREAM = "downstream_execution_error"
_ERROR_INTERNAL = "pipeline_internal_error"
_ERROR_DISALLOWED_TOOL = "disallowed_tool"
_ERROR_AUTHORIZATION = "authorization_error"

# Retry configuration defaults.
DEFAULT_MAX_RETRIES = 5
DEFAULT_BASE_DELAY_SECONDS = 10
DEFAULT_MAX_DELAY_SECONDS = 300

# Error kinds that are NEVER retried (permanent/auth/policy failures).
# These go straight to failed. Authentication failures (HMAC) never
# reach the pipeline. Authorization/policy failures are permanent.
_PERMANENT_ERROR_KINDS = frozenset(
    {
        _ERROR_NO_ACTION,
        _ERROR_UNKNOWN_ACTION_TYPE,
        _ERROR_CONFIGURATION,
        _ERROR_DISALLOWED_TOOL,
        _ERROR_AUTHORIZATION,
    }
)


# Skill outcomes a retry cannot change (the same inputs fail the same way). They
# skip the retries and wait in dead_letter, where an operator can replay them.
_DEAD_LETTER_ERROR_KINDS = frozenset(
    {
        "tool_denied",
        "approval_required",
        "invalid_approval",
        "inactive_skill",
        "precondition_failed",
        "invalid_skill_inputs",
        "invalid_input",
        "unknown_tool",
        "capability_disabled",
    }
)


def is_transient_failure(error_kind: str) -> bool:
    """Return True if the error kind represents a retryable transient failure.

    Transient failures are: downstream execution errors and internal
    pipeline errors. Configuration, action, authorization, and policy
    errors are permanent.
    """
    return error_kind not in _PERMANENT_ERROR_KINDS | _DEAD_LETTER_ERROR_KINDS


def compute_retry_delay(retry_count: int, base_delay: float = DEFAULT_BASE_DELAY_SECONDS) -> float:
    """Compute exponential backoff delay in seconds.

    delay = base_delay * 2^retry_count, capped at DEFAULT_MAX_DELAY_SECONDS.
    """
    delay = base_delay * (2**retry_count)
    return min(delay, DEFAULT_MAX_DELAY_SECONDS)


def classify_failure(error_kind: str, retry_count: int, max_retries: int) -> str:
    """Classify a failure into next action: 'retry', 'dead_letter', or 'failed'.

    Returns 'retry' if the failure is transient and retries remain,
    'dead_letter' if retries are exhausted or the skill outcome cannot
    change on retry, 'failed' for the other permanent errors.
    """
    if error_kind in _PERMANENT_ERROR_KINDS:
        return "failed"
    if error_kind in _DEAD_LETTER_ERROR_KINDS or retry_count >= max_retries:
        return "dead_letter"
    return "retry"


def compute_idempotency_key(tenant_id: str, event_id: str) -> str:
    """Compute a deterministic idempotency key for a webhook event.

    The key is scoped to (tenant, event) and is stable across retries.
    Per-tool-step differentiation is handled by SkillExecutionService
    which appends the step index.
    """
    return f"webhook:{tenant_id}:{event_id}"


class WebhookProcessingError(Exception):
    """Controlled failure of a webhook processing attempt."""

    def __init__(self, error_kind: str, message: str):
        self.error_kind = error_kind
        super().__init__(message)


class WebhookPipelineService:
    """Orchestrates downstream processing of received webhook events.

    The pipeline reads a received event, atomically claims it for
    processing, resolves the configured downstream action, and routes
    the event through the existing SkillExecutionService. On success
    the event transitions to ``processed``; on any failure it
    transitions to ``failed`` or ``retrying`` with a safe error category.
    """

    def __init__(
        self,
        webhook_repository: WebhookEventRepository,
        endpoint_store: WebhookEndpointStore,
        tenant_repository: TenantRepository,
        skill_execution_service: SkillExecutionService,
        pii_guard: PiiGuardService,
    ):
        self._webhook_repository = webhook_repository
        self._endpoint_store = endpoint_store
        self._tenant_repository = tenant_repository
        self._skill_execution_service = skill_execution_service
        self._pii_guard = pii_guard

    async def process(
        self, tenant_id: str, event_id: str, replay_dead_letter: bool = False
    ) -> Dict[str, Any]:
        """Process a received webhook event through the downstream pipeline.

        Args:
            tenant_id: the trusted tenant ID from the authenticated context.
            event_id: the sender-supplied event identifier (external dedup ID).
            replay_dead_letter: also claim a dead-lettered event. Only an
                explicit operator request sets this; automatic paths never do.

        Returns:
            A dict with the updated event metadata and processing status.

        Raises:
            NotFoundError: the event does not exist, is not in 'received'
                or 'retrying' status, or belongs to a different tenant.
            WebhookProcessingError: a handled pipeline failure. The event
                is in 'failed', 'retrying', or 'dead_letter' status.
        """
        # Step 1: Atomically claim the event (received -> processing, or
        # retrying -> processing). At most one processor wins this race.
        try:
            event = await self._webhook_repository.claim_for_processing(event_id, tenant_id)
        except NotFoundError:
            # Try claiming from retrying status using a dedicated single-event
            # claim (C1 fix: no longer claims unrelated events).
            claimed = await self._webhook_repository.claim_single_for_retry(event_id, tenant_id)
            if claimed is None and replay_dead_letter:
                claimed = await self._webhook_repository.claim_dead_letter(event_id, tenant_id)
            if claimed is None:
                logger.debug(
                    "Webhook event %s not claimable for tenant %s",
                    event_id,
                    tenant_id,
                )
                raise NotFoundError("Webhook event not found")
            event = claimed

        # Compute deterministic idempotency key for downstream dedup.
        idempotency_key = compute_idempotency_key(tenant_id, event_id)

        try:
            await self._execute_downstream(
                tenant_id, event.endpoint_id, event.event_type, idempotency_key
            )
            # Step 2a: Downstream succeeded -> processed.
            await self._webhook_repository.mark_processed(event_id, tenant_id)
            logger.info(
                "Webhook event processed successfully",
                extra={"event_id": event_id, "tenant_id": tenant_id},
            )
            return {
                "id": event.id,
                "tenant_id": event.tenant_id,
                "endpoint_id": event.endpoint_id,
                "event_id": event.event_id,
                "event_type": event.event_type,
                "status": WebhookEventStatus.PROCESSED.value,
                "payload_size_bytes": event.payload_size_bytes,
                "created_at": event.created_at.isoformat(),
                "duplicate": False,
            }
        except WebhookProcessingError as exc:
            # Classify the failure and choose next action.
            action = classify_failure(exc.error_kind, event.retry_count, event.max_retries)
            if action == "retry":
                new_retry_count = event.retry_count + 1
                try:
                    await self._schedule_retry(
                        event_id, tenant_id, event.retry_count, exc.error_kind
                    )
                except Exception:
                    logger.exception(
                        "Failed to schedule retry, marking as failed",
                        extra={"event_id": event_id, "tenant_id": tenant_id},
                    )
                    try:
                        await self._webhook_repository.mark_failed(
                            event_id, tenant_id, exc.error_kind
                        )
                    except Exception:
                        logger.exception(
                            "Failed to mark webhook event as failed",
                            extra={"event_id": event_id, "tenant_id": tenant_id},
                        )
                    raise exc
                return {
                    "id": event.id,
                    "tenant_id": event.tenant_id,
                    "endpoint_id": event.endpoint_id,
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                    "status": WebhookEventStatus.RETRYING.value,
                    "payload_size_bytes": event.payload_size_bytes,
                    "created_at": event.created_at.isoformat(),
                    "retry_count": new_retry_count,
                }
            elif action == "dead_letter":
                try:
                    await self._webhook_repository.mark_dead_letter(
                        event_id, tenant_id, exc.error_kind
                    )
                except Exception:
                    logger.exception(
                        "Failed to mark webhook event as dead letter",
                        extra={"event_id": event_id, "tenant_id": tenant_id},
                    )
                raise
            else:
                # Permanent failure -> failed.
                try:
                    await self._webhook_repository.mark_failed(event_id, tenant_id, exc.error_kind)
                except Exception:
                    logger.exception(
                        "Failed to mark webhook event as failed",
                        extra={"event_id": event_id, "tenant_id": tenant_id},
                    )
                raise
        except Exception as exc:
            # Step 2b: Unexpected failure -> classify and retry or fail.
            error_kind = _ERROR_INTERNAL
            action = classify_failure(error_kind, event.retry_count, event.max_retries)
            if action == "retry":
                new_retry_count = event.retry_count + 1
                await self._schedule_retry(event_id, tenant_id, event.retry_count, error_kind)
                return {
                    "id": event.id,
                    "tenant_id": event.tenant_id,
                    "endpoint_id": event.endpoint_id,
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                    "status": WebhookEventStatus.RETRYING.value,
                    "payload_size_bytes": event.payload_size_bytes,
                    "created_at": event.created_at.isoformat(),
                    "retry_count": new_retry_count,
                }
            elif action == "dead_letter":
                try:
                    await self._webhook_repository.mark_dead_letter(event_id, tenant_id, error_kind)
                except Exception:
                    logger.exception(
                        "Failed to mark webhook event as dead letter",
                        extra={"event_id": event_id, "tenant_id": tenant_id},
                    )
            else:
                try:
                    await self._webhook_repository.mark_failed(event_id, tenant_id, error_kind)
                except Exception:
                    logger.exception(
                        "Failed to mark webhook event as failed",
                        extra={"event_id": event_id, "tenant_id": tenant_id},
                    )
            raise WebhookProcessingError(
                error_kind,
                f"Webhook processing failed: {error_kind}",
            ) from exc

    async def _schedule_retry(
        self, event_id: str, tenant_id: str, current_retry_count: int, error_kind: str
    ) -> None:
        """Schedule the next retry attempt with exponential backoff."""
        new_retry_count = current_retry_count + 1
        delay = compute_retry_delay(current_retry_count)
        next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        await self._webhook_repository.mark_retrying(
            event_id, tenant_id, new_retry_count, next_retry_at
        )
        logger.info(
            "Webhook event scheduled for retry",
            extra={
                "event_id": event_id,
                "tenant_id": tenant_id,
                "retry_count": new_retry_count,
                "delay_seconds": delay,
                "error_kind": error_kind,
            },
        )

    async def _execute_downstream(
        self,
        tenant_id: str,
        endpoint_id: str,
        event_type: str,
        idempotency_key: str,
    ) -> None:
        """Execute the configured downstream action for an endpoint.

        Resolves the endpoint configuration, validates the action,
        constructs the system context, and delegates to
        SkillExecutionService.

        The ``idempotency_key`` is derived from the webhook event and
        passed through to prevent duplicate side effects on retry.

        Raises:
            WebhookProcessingError: on any handled failure.
        """
        # Resolve endpoint configuration.
        config = self._endpoint_store.get(endpoint_id)
        if config is None or config.action is None:
            raise WebhookProcessingError(
                _ERROR_NO_ACTION,
                f"No action configured for endpoint '{endpoint_id}'",
            )

        action = config.action
        if action.type != "skill":
            raise WebhookProcessingError(
                _ERROR_UNKNOWN_ACTION_TYPE,
                f"Action type '{action.type}' not supported",
            )

        # Resolve tenant name from the authoritative store.
        try:
            tenant = await self._tenant_repository.get_by_id(tenant_id)
        except NotFoundError:
            raise WebhookProcessingError(
                _ERROR_CONFIGURATION,
                f"Tenant '{tenant_id}' not found",
            )

        # Sanitize event_type before any downstream use.
        sanitized_type = self._pii_guard.sanitize(event_type).sanitized_text
        logger.debug(
            "Processing webhook event type: %s (sanitized)",
            sanitized_type,
        )

        # Construct system context. TenantContext.role is OWNER but this
        # is invisible to AuthorizationService — only the ApplicationRole
        # (WEBHOOK_PROCESSOR) matters for permission checks.
        context = TenantContext(
            tenant_id=tenant_id,
            tenant_name=tenant.name,
            user_id=_SYSTEM_USER_ID,
            role=UserRole.OWNER,
        )
        principal = AuthenticatedPrincipal(user_id=_SYSTEM_USER_ID)
        authorization = AuthorizationService({_SYSTEM_USER_ID: ApplicationRole.WEBHOOK_PROCESSOR})

        # Delegate to the existing Skill execution boundary.
        try:
            result = await self._skill_execution_service.execute(
                context,
                principal,
                action.skill_id,
                action.tool_calls,
                action.satisfied_conditions,
                authorization,
                skill_inputs=action.skill_inputs,
                idempotency_key=idempotency_key,
            )
        except (ValueError, NotFoundError) as exc:
            raise WebhookProcessingError(
                _ERROR_CONFIGURATION,
                f"Skill execution configuration error: {_ERROR_CONFIGURATION}",
            ) from exc
        except ToolDeniedError as exc:
            # F1 fix: ToolDeniedError from authorization or policy is
            # permanent — never retry. Maps to authorization_error or
            # disallowed_tool depending on the underlying cause.
            error_kind = _ERROR_AUTHORIZATION
            raise WebhookProcessingError(
                error_kind,
                f"Tool execution denied: {error_kind}",
            ) from exc

        # Any non-success status from SkillExecutionService is a failure.
        if result.status is not SkillExecutionStatus.SUCCEEDED:
            error_kind = result.error_kind or _ERROR_DOWNSTREAM
            raise WebhookProcessingError(
                error_kind,
                f"Skill execution failed: {error_kind}",
            )


def _get_configured_tenant_ids() -> Set[str]:
    """Extract unique tenant IDs from the WEBHOOK_INGESTION_ENDPOINTS env var."""
    raw = os.getenv("WEBHOOK_INGESTION_ENDPOINTS", "")
    if not raw:
        return set()
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return set()
    if not isinstance(parsed, dict):
        return set()
    tenants = set()
    for entry in parsed.values():
        if isinstance(entry, dict):
            tid = entry.get("tenant_id")
            if isinstance(tid, str) and tid:
                tenants.add(tid)
    return tenants


async def sweep_webhooks(
    pipeline_service: "WebhookPipelineService",
    stuck_threshold_seconds: int = DEFAULT_STUCK_THRESHOLD_SECONDS,
) -> None:
    """One retry and recovery pass over every configured company."""
    for tenant_id in _get_configured_tenant_ids():
        with tenant_scope(tenant_id):
            await _process_retryable_for_tenant(
                pipeline_service, tenant_id, stuck_threshold_seconds
            )
            await _sweep_stuck_for_tenant(pipeline_service, tenant_id, stuck_threshold_seconds)


async def _process_retryable_for_tenant(
    pipeline_service: WebhookPipelineService,
    tenant_id: str,
    stale_threshold_seconds: int = DEFAULT_STUCK_THRESHOLD_SECONDS,
) -> None:
    """Process due retryable events for one tenant (Issue #178).

    Events still 'received' past the threshold are included: the process
    died before claiming them, and sender retries only count as duplicates.

    Due events are LISTED (never pre-claimed): each event is then
    processed through the pipeline, which performs the atomic claim
    itself. A pre-claim here would strand the event in 'processing'
    status that the pipeline can no longer claim. A concurrent worker
    that wins the race surfaces as NotFoundError and is skipped.
    """
    repo = pipeline_service._webhook_repository
    try:
        due_events = await repo.list_due_retrying(tenant_id, limit=10)
        due_events += await repo.list_stale_received(tenant_id, stale_threshold_seconds, limit=10)
    except Exception:
        logger.exception(
            "Failed to list due retryable events",
            extra={"tenant_id": tenant_id},
        )
        return

    for event in due_events:
        try:
            await pipeline_service.process(tenant_id, event.event_id)
            logger.info(
                "Retry sweep processed event",
                extra={"event_id": event.event_id, "tenant_id": tenant_id},
            )
        except NotFoundError:
            # Concurrently claimed by another worker; nothing to do.
            logger.info(
                "Retry sweep skipped concurrently claimed event",
                extra={"event_id": event.event_id, "tenant_id": tenant_id},
            )
        except WebhookProcessingError as exc:
            # Handled terminal verdict: the pipeline already persisted
            # the outcome (failed/retrying/dead_letter). INFO, no
            # traceback — this is not an unexpected failure.
            logger.info(
                "Retry sweep recorded terminal outcome",
                extra={
                    "event_id": event.event_id,
                    "tenant_id": tenant_id,
                    "error_kind": exc.error_kind,
                },
            )
        except Exception:
            logger.exception(
                "Retry sweep failed to process event",
                extra={"event_id": event.event_id, "tenant_id": tenant_id},
            )


async def _sweep_stuck_for_tenant(
    pipeline_service: WebhookPipelineService,
    tenant_id: str,
    stuck_threshold_seconds: int,
) -> None:
    """Recover events stuck in 'processing' beyond the threshold (Issue #178).

    Each stuck event gets exactly ONE recovery attempt through the
    existing pipeline boundary: it is moved back to 'retrying'
    (immediately due, retry metadata preserved) so the pipeline's
    atomic single-event claim applies, then re-processed. A recovered
    event ends in 'processed'; any other non-terminal outcome ends in
    'dead_letter'. No recovery loops are created.

    Downstream side effects stay idempotent: recovery reuses the same
    (tenant_id, event_id) identity, hence the same deterministic
    idempotency key, as normal processing.
    """
    repo = pipeline_service._webhook_repository
    try:
        stuck_events = await repo.sweep_stuck_processing(tenant_id, stuck_threshold_seconds)
    except Exception:
        logger.exception(
            "Failed to sweep stuck processing events",
            extra={"tenant_id": tenant_id},
        )
        return

    for event in stuck_events:
        await _recover_stuck_event(pipeline_service, tenant_id, event)


async def _recover_stuck_event(
    pipeline_service: WebhookPipelineService,
    tenant_id: str,
    event: WebhookEvent,
) -> None:
    """Attempt exactly one recovery processing for a stuck event.

    The event is first moved processing -> retrying (immediately due,
    retry count preserved: this resumes the interrupted attempt, it is
    not a new one) so ``pipeline.process`` can claim it. Afterwards the
    authoritative record decides:

    - ``processed``: recovery succeeded; nothing further to do.
    - ``failed`` / ``dead_letter``: the pipeline already recorded its
      terminal verdict; it stands.
    - ``processing`` / ``retrying``: recovery did not complete; move
      to ``dead_letter`` so the event cannot block indefinitely.

    Every failure is contained per event; the sweep continues.
    """
    repo = pipeline_service._webhook_repository
    try:
        await repo.mark_retrying(
            event.event_id, tenant_id, event.retry_count, datetime.now(timezone.utc)
        )
    except Exception:
        logger.exception(
            "Failed to re-queue stuck event for recovery",
            extra={"event_id": event.event_id, "tenant_id": tenant_id},
        )
        return

    try:
        await pipeline_service.process(tenant_id, event.event_id)
    except WebhookProcessingError as exc:
        # Handled terminal verdict, already persisted by the pipeline.
        logger.info(
            "Stuck event recovery recorded terminal outcome",
            extra={
                "event_id": event.event_id,
                "tenant_id": tenant_id,
                "error_kind": exc.error_kind,
            },
        )
    except Exception:
        logger.exception(
            "Stuck event recovery processing failed",
            extra={"event_id": event.event_id, "tenant_id": tenant_id},
        )

    try:
        current = await repo.get_by_event_id(event.event_id, tenant_id)
    except NotFoundError:
        return
    except Exception:
        logger.exception(
            "Failed to re-read stuck event after recovery",
            extra={"event_id": event.event_id, "tenant_id": tenant_id},
        )
        return
    if current.status is WebhookEventStatus.PROCESSED:
        logger.info(
            "Stuck event recovered to processed",
            extra={"event_id": event.event_id, "tenant_id": tenant_id},
        )
        return
    if current.status not in (WebhookEventStatus.PROCESSING, WebhookEventStatus.RETRYING):
        # Pipeline already recorded a terminal verdict (failed/dead_letter).
        return
    try:
        await repo.mark_dead_letter(event.event_id, tenant_id, "stuck_processing")
        logger.warning(
            "Stuck event recovery failed; moved to dead_letter",
            extra={"event_id": event.event_id, "tenant_id": tenant_id},
        )
    except NotFoundError:
        pass  # Reached a terminal state concurrently.
    except Exception:
        logger.exception(
            "Failed to mark stuck event as dead_letter",
            extra={"event_id": event.event_id, "tenant_id": tenant_id},
        )
