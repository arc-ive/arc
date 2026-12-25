from typing import Any, Dict, Optional

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
)
from arc.db.connection import NotFoundError
from arc.domain.models import (
    TenantContext,
)
from arc.security.authorization import (
    OBSERVABILITY_PLATFORM_READ,
    OBSERVABILITY_READ,
)
from arc.security.dependencies import (
    require_permission,
    require_tenant_permission,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.observability import MAX_WINDOW_HOURS, ObservabilityService

router = APIRouter()


@router.get("/health")
async def health() -> Dict[str, str]:
    """Health check endpoint."""
    return {"status": "ok"}


@router.get(
    "/tenants/{tenant_id}/observability/usage-summary", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def get_tenant_usage_summary(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=MAX_WINDOW_HOURS),
    context: TenantContext = Depends(require_tenant_permission(OBSERVABILITY_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Tenant-scoped usage summary (PRD 17, TRD 17): aggregates ONLY.

    Requires authentication, the trusted tenant context, and
    ``observability:read``; the path tenant must match the trusted
    context (403 otherwise). Responses contain numeric operational
    aggregates from authoritative subsystem records and HTTP telemetry —
    never raw rows, summaries, prompts, answers, payloads, or secrets.
    """
    if tenant_id != context.tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    return await observability_service.get_tenant_usage_summary(context.tenant_id, hours)


@router.get("/tenants/{tenant_id}/observability/llm-usage", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_llm_usage(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=MAX_WINDOW_HOURS),
    context: TenantContext = Depends(require_tenant_permission(OBSERVABILITY_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Aggregated LLM usage for a tenant (V2-ADR-024, Issue #141).

    Returns token totals, latency, cost coverage, and per-type call
    counts. cost_usd is NULL when pricing is unavailable for any record
    in the window.
    """
    if tenant_id != context.tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    usage = await observability_service.get_llm_usage(context.tenant_id, hours)
    return {
        "window_hours": hours,
        "total_calls": usage.total_calls,
        "calls_by_type": usage.calls_by_type,
        "total_input_tokens": usage.total_input_tokens,
        "total_output_tokens": usage.total_output_tokens,
        "total_tokens": usage.total_tokens,
        "avg_latency_ms": round(usage.avg_latency_ms, 2),
        "total_cost_usd": float(usage.total_cost_usd) if usage.total_cost_usd is not None else None,
        "unknown_cost_records": usage.unknown_cost_records,
        "cost_coverage": usage.cost_coverage,
        "models_used": usage.models_used,
    }


@router.get(
    "/tenants/{tenant_id}/observability/llm-usage/records", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def get_llm_usage_records(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=MAX_WINDOW_HOURS),
    call_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    context: TenantContext = Depends(require_tenant_permission(OBSERVABILITY_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Paginated LLM usage records for a tenant (V2-ADR-024, Issue #141).

    Returns individual LLM call records with token counts, latency, cost,
    and correlation IDs. No raw prompts or responses are ever included.
    """
    if tenant_id != context.tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    result = await observability_service.get_llm_usage_records(
        context.tenant_id, hours, call_type, limit, offset
    )
    # Serialize Decimal cost_usd to float for JSON
    for record in result["records"]:
        if record.get("cost_usd") is not None:
            record["cost_usd"] = float(record["cost_usd"])
    return {
        "window_hours": hours,
        "records": result["records"],
        "limit": result["limit"],
        "offset": result["offset"],
        "total": result["total"],
    }


@router.get("/platform/observability/summary", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_platform_observability_summary(
    hours: int = Query(default=24, ge=1, le=MAX_WINDOW_HOURS),
    _: AuthenticatedPrincipal = Depends(require_permission(OBSERVABILITY_PLATFORM_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Platform operational summary — STRICTLY TENANT-AGNOSTIC.

    PLATFORM_ADMINISTRATOR only. Answers "is the Arc platform operating
    correctly?": cross-tenant operational totals without any tenant
    identifiers, per-tenant usage, rankings or tenant business data.
    This endpoint is unchanged by ADR-010.

    "Which customer is affected?" is a different question and has its own
    endpoint below, so an operator asking only about platform health is
    never handed customer-identifying data they did not ask for.
    """
    return await observability_service.get_platform_summary(hours)


@router.get("/platform/observability/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_platform_observability_by_tenant(
    hours: int = Query(default=24, ge=1, le=MAX_WINDOW_HOURS),
    _: AuthenticatedPrincipal = Depends(require_permission(OBSERVABILITY_PLATFORM_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Per-tenant request and error counts (ADR-010).

    PLATFORM_ADMINISTRATOR only, via the existing
    ``observability:platform_read``. ADR-010 widens what that permission
    shows, not who holds it.

    Answers the first question asked during an incident — which customer
    is affected — which the tenant-agnostic summary above cannot. Before
    this, an operator could see the error rate rise and had to ask each
    customer's own administrator to look from inside their workspace.

    Returns counts ONLY: tenant id, tenant name, request count, error
    count, error rate. No request paths, payloads, user identifiers,
    prompts or document content. ADR-010 draws the boundary at
    attribution, never at describing what a tenant was doing.

    Public and unauthenticated traffic has no tenant and is returned as
    its own "Unattributed" row rather than dropped, so the per-tenant
    figures sum to the platform total.

    This does NOT give the platform plane a route into tenant-scoped
    data. A platform administrator still receives 403 on every tenant
    route (ADR-003).
    """
    return await observability_service.get_tenant_attribution(hours)


@router.get("/observability/health", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_component_health(
    _: AuthenticatedPrincipal = Depends(require_permission(OBSERVABILITY_PLATFORM_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Protected component-health surface.

    ``GET /health`` remains the public liveness probe with its exact
    body. This surface reports real component checks (database, LLM
    provider, embeddings) as status labels only — never settings values
    or configuration material.
    """
    return await observability_service.get_component_health()


@router.get(
    "/tenants/{tenant_id}/observability/agent-runs", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def list_agent_run_traces(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=MAX_WINDOW_HOURS),
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(OBSERVABILITY_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """List persisted agent execution traces (PRD 17 O-6).

    Requires authentication, the trusted tenant context, and
    ``observability:read``; the path tenant must match the trusted
    context (403 otherwise). Returns traces ordered by most recent first.
    """
    if tenant_id != context.tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    params = PaginationParams.from_query(limit, offset)
    records, total = await observability_service.list_agent_run_traces_paginated(
        context.tenant_id, hours, params.limit, params.offset
    )
    return paginate([_agent_run_trace_payload(r) for r in records], total, params)


@router.get(
    "/tenants/{tenant_id}/observability/agent-runs/{record_id}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def get_agent_run_trace(
    tenant_id: str,
    record_id: str,
    context: TenantContext = Depends(require_tenant_permission(OBSERVABILITY_READ)),
    observability_service: ObservabilityService = Depends(
        lambda: app_context.observability_service
    ),
) -> Dict[str, Any]:
    """Read one persisted agent execution trace (PRD 17 O-6).

    Requires authentication, the trusted tenant context, and
    ``observability:read``; the path tenant must match the trusted
    context (403 otherwise).
    """
    if tenant_id != context.tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    try:
        record = await observability_service.get_agent_run_trace(context.tenant_id, record_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return _agent_run_trace_payload(record)


def _agent_run_trace_payload(record) -> Dict[str, Any]:
    """Serialize an agent run trace for API responses."""
    return {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "principal_id": record.principal_id,
        "goal": record.goal,
        "status": record.status,
        "error_kind": record.error_kind,
        "steps": [
            {
                "sequence": step.sequence,
                "skill_id": step.skill_id,
                "skill_name": step.skill_name,
                "status": step.status,
                "error_kind": step.error_kind,
            }
            for step in record.steps
        ],
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }
