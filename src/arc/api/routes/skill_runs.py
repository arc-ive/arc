from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context, skill_errors
from arc.api.schemas import AUTHENTICATED_ERROR_RESPONSES, SkillRunRequest
from arc.domain.models import SkillRun, TenantContext
from arc.security.authorization import SKILL_EXECUTE, SKILL_READ, AuthorizationService
from arc.security.dependencies import (
    TenantReadScope,
    get_authenticated_principal,
    get_authorization_service,
    require_tenant_permission,
    require_tenant_permission_or_self,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.skill_execution import SkillExecutionService

router = APIRouter()


def run_payload(run: SkillRun, steps: bool = True) -> Dict[str, Any]:
    payload = {
        "id": run.id,
        "skill_id": run.skill_id,
        "skill_name": run.skill_name,
        "version": run.version,
        "status": run.status.value,
        "reason": run.reason,
        "error_kind": run.error_kind,
        "inputs": run.inputs,
        "outputs": run.outputs,
        "approval_id": run.approval_id,
        "started_by": run.started_by,
        "agent_run_id": run.agent_run_id,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }
    if steps:
        payload["steps"] = [
            {
                "id": step.id,
                "kind": step.kind,
                "title": step.title,
                "status": step.status.value,
                "detail": step.detail,
                "error_kind": step.error_kind,
                "sources": step.sources,
            }
            for step in run.steps
        ]
    return payload


@router.post("/tenants/{tenant_id}/skills/{skill_id}/runs", responses=AUTHENTICATED_ERROR_RESPONSES)
async def run_skill(
    skill_id: str,
    body: SkillRunRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_EXECUTE)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """Run the published version of a Skill.

    Every outcome of a started run is a 200 with its ``status``. 400 means the inputs do not
    fit, 409 that the Skill cannot run at all.
    """
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        run = await execution_service.run(context, principal, skill_id, body.inputs, authorization)
    return run_payload(run)


@router.get("/tenants/{tenant_id}/skill-runs", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_skill_runs(
    tenant_id: str,
    skill_id: Optional[str] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(SKILL_READ)),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """List runs, newest first. Without ``skill:read`` a caller sees only their own."""
    _require_path_tenant_matches_context(tenant_id, scope.context)
    params = PaginationParams.from_query(limit, offset)
    runs, total = await execution_service.list_runs(
        scope.context, params.limit, params.offset, skill_id, scope.restrict_to_user_id
    )
    return paginate([run_payload(run, steps=False) for run in runs], total, params)


@router.get("/tenants/{tenant_id}/skill-runs/{run_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_skill_run(
    run_id: str,
    tenant_id: str,
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(SKILL_READ)),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """One run with its trace. Personal data in the stored trace is masked."""
    _require_path_tenant_matches_context(tenant_id, scope.context)
    with skill_errors():
        return run_payload(
            await execution_service.get_run(scope.context, run_id, scope.restrict_to_user_id)
        )


@router.post(
    "/tenants/{tenant_id}/skill-runs/{run_id}/resume", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def resume_skill_run(
    run_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_EXECUTE)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """Continue the caller's own run after its approval was decided.

    The server continues from its own record: the caller sends nothing but the id. 404 for a
    run somebody else started, 409 while nobody has decided.
    """
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        run = await execution_service.resume(context, principal, run_id, authorization)
    return run_payload(run)
