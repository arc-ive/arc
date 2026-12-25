from typing import Any, Dict

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    status,
)

from arc.api.context import app_context
from arc.api.routes.common import _require_path_tenant_matches_context, _resume_skill_run
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    AgentResumeRequest,
    AgentRunRequest,
)
from arc.domain.models import (
    AgentExecutionResult,
    TenantContext,
)
from arc.security.authorization import (
    AGENT_EXECUTE,
    AuthorizationService,
)
from arc.security.dependencies import (
    get_authenticated_principal,
    get_authorization_service,
    get_trusted_tenant_context,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.agent import AgentExecutionService
from arc.services.skill_execution import SkillExecutionService

router = APIRouter()


def _agent_run_response(result: AgentExecutionResult) -> Dict[str, Any]:
    """Serialize an AgentExecutionResult for the API response envelope.

    Steps preserve the bounded orchestration outcomes; no raw model
    output, exceptions, or internal details cross this boundary.
    """
    response = {
        "id": result.id,
        "tenant_id": result.tenant_id,
        "principal_id": result.principal_id,
        "goal": result.goal,
        "status": result.status.value,
        "error_kind": result.error_kind,
        "steps": [
            {
                "sequence": step.sequence,
                "skill_id": step.skill_id,
                "skill_name": step.skill_name,
                "status": step.status.value,
                "error_kind": step.error_kind,
            }
            for step in result.steps
        ],
        "created_at": result.created_at.isoformat(),
    }
    if result.approval_id is not None:
        response["approval_id"] = result.approval_id
    return response


async def _require_tenant_permission_from_body(
    request: Request,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
) -> TenantContext:
    """Body-aware tenant context + permission check for /agent/runs.

    Reads ``tenant_id`` from the JSON request body instead of query params,
    then delegates to the same trusted tenant context boundary and checks the
    ``AGENT_EXECUTE`` permission.

    The body is read from the request rather than declared as a ``Body``
    parameter: the routes using this dependency declare their own typed body
    model, and two body declarations on one route would make FastAPI embed
    both under their parameter names, changing the wire contract.
    """
    try:
        body = await request.json()
    except Exception:
        body = None

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Request body must be an object"
        )

    tenant_id = body.get("tenant_id")
    if not tenant_id or not isinstance(tenant_id, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request body must include a non-empty 'tenant_id' string",
        )

    context = await get_trusted_tenant_context(request, tenant_id, principal)

    if not authorization.has_permission(principal, AGENT_EXECUTE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    return context


@router.post("/agent/runs", responses=AUTHENTICATED_ERROR_RESPONSES)
async def run_agent(
    body: AgentRunRequest,
    context: TenantContext = Depends(_require_tenant_permission_from_body),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    agent_service: AgentExecutionService = Depends(lambda: app_context.agent_service),
) -> Dict[str, Any]:
    """Run one bounded Agent workflow within the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``agent:execute`` permission. The supplied ``tenant_id`` is explicitly
    validated for consistency against the trusted context (403 on
    mismatch). The controller adds NO orchestration of its own: Skill
    selection is decided by the configured decision-capable LLM provider,
    strictly validated against the trusted tenant's own catalog, and
    executed exclusively through ``SkillExecutionService``. The Agent can
    never touch tools, handlers, or registries directly.

    Canonical request contract::

        POST /agent/runs
        {
            "tenant_id": "<tenant-id>",
            "goal": "<agent goal>"
        }

    Controlled outcomes (succeeded, failed, approval_required,
    max_steps_reached) are returned as structured 200 responses;
    malformed request metadata is rejected with 400.
    """
    tenant_id = body.tenant_id
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        result = await agent_service.run(
            context,
            principal,
            body.goal,
            authorization,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # Trace persistence is now owned by AgentExecutionService (Issue #143).

    return _agent_run_response(result)


@router.post("/agent/runs/resume", responses=AUTHENTICATED_ERROR_RESPONSES)
async def resume_agent_execution(
    body: AgentResumeRequest,
    context: TenantContext = Depends(_require_tenant_permission_from_body),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """Resume the caller's own stopped run after human approval.

    Same contract as the Skill resume endpoint, without needing the
    ``skill_id``. The LLM is not consulted again: the stored run is
    continued. Whether tool calls count as made through the Agent also
    comes from that record, not from the use of this endpoint.

    Requires ``agent:execute`` and a trusted X-10 tenant context.
    """
    return await _resume_skill_run(
        context, principal, authorization, execution_service, body, body.skill_id
    )
