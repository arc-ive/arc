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
from arc.api.routes.common import (
    _require_path_tenant_matches_context,
    _resume_skill_run,
    _skill_execution_response,
)
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    SkillCreateRequest,
    SkillExecuteRequest,
    SkillResumeRequest,
    SkillUpdateRequest,
)
from arc.db.connection import DuplicateKeyError, NotFoundError
from arc.domain.models import (
    Skill,
    TenantContext,
)
from arc.security.authorization import (
    SKILL_CREATE,
    SKILL_DELETE,
    SKILL_EXECUTE,
    SKILL_READ,
    SKILL_UPDATE,
    AuthorizationService,
)
from arc.security.dependencies import (
    get_authenticated_principal,
    get_authorization_service,
    require_tenant_permission,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.skill_execution import SkillExecutionService
from arc.services.skills import SkillService

router = APIRouter()


def _skill_response(skill: Skill) -> Dict[str, Any]:
    """Serialize a Skill for the API response envelope."""
    return {
        "id": skill.id,
        "tenant_id": skill.tenant_id,
        "name": skill.name,
        "version": skill.version,
        "purpose": skill.purpose,
        "status": skill.status.value,
        "inputs": skill.inputs,
        "preconditions": skill.preconditions,
        "steps": skill.steps,
        "constraints": skill.constraints,
        "allowed_tools": skill.allowed_tools,
        "approval_required": skill.approval_required,
        "expected_output": skill.expected_output,
        "failure_behavior": skill.failure_behavior,
        "provenance": skill.provenance,
        "risk": skill.risk,
        "created_at": skill.created_at.isoformat(),
        "updated_at": skill.updated_at.isoformat(),
    }


@router.post("/tenants/{tenant_id}/skills", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_skill(
    skill_data: SkillCreateRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_CREATE)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Create a new Skill for the trusted tenant.

    Protected: requires a trusted X-10 tenant context (the client-supplied
    ``tenant_id`` is request input only and is verified against the
    authenticated principal's persisted membership) and the ``skill:create``
    permission. The supplied ``tenant_id`` is explicitly validated for
    consistency against the trusted context (403 on mismatch); the trusted
    context remains authoritative for ownership and persistence. The
    SkillService generates the Skill ID.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    skill = Skill(
        id="unassigned",
        tenant_id=context.tenant_id,
        name=skill_data.name,
        purpose=skill_data.purpose,
        version=skill_data.version,
        inputs=skill_data.inputs,
        preconditions=skill_data.preconditions,
        steps=skill_data.steps,
        constraints=skill_data.constraints,
        allowed_tools=skill_data.allowed_tools,
        approval_required=skill_data.approval_required,
        expected_output=skill_data.expected_output,
        failure_behavior=skill_data.failure_behavior,
        provenance=skill_data.provenance,
        risk=skill_data.risk,
        status=skill_data.status,
    )
    try:
        created_skill = await skill_service.create_skill(context, skill)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Skill '{skill.name}' version '{skill.version}' already exists in this tenant.",
        )
    return _skill_response(created_skill)


@router.get("/tenants/{tenant_id}/skills", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_skills(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """List all Skills belonging to the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the ``skill:read``
    permission. The supplied ``tenant_id`` is explicitly validated for
    consistency against the trusted context (403 on mismatch). Only Skills
    of the trusted tenant are returned.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    skills, total = await skill_service.list_skills_paginated(context, params.limit, params.offset)
    return paginate([_skill_response(skill) for skill in skills], total, params)


@router.get("/tenants/{tenant_id}/skills/{skill_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_skill(
    skill_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Get a Skill belonging to the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the ``skill:read``
    permission. The supplied ``tenant_id`` is explicitly validated for
    consistency against the trusted context (403 on mismatch). A Skill
    outside the trusted tenant is indistinguishable from a missing Skill
    (404): cross-tenant access never reveals existence.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        skill = await skill_service.get_skill(context, skill_id)
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    return _skill_response(skill)


@router.put("/tenants/{tenant_id}/skills/{skill_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def update_skill(
    skill_id: str,
    skill_data: SkillUpdateRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_UPDATE)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Update an existing Skill within the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``skill:update`` permission. The supplied ``tenant_id`` is explicitly
    validated for consistency against the trusted context (403 on
    mismatch). The trusted context remains authoritative for ownership
    and persistence. A Skill outside the trusted tenant is
    indistinguishable from a missing Skill (404): cross-tenant access
    never reveals existence.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        existing = await skill_service.get_skill(context, skill_id)
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")

    from dataclasses import replace

    # Only keys the caller actually sent may override stored values.
    provided = skill_data.model_dump(exclude_unset=True)
    updated_skill = replace(
        existing,
        name=provided.get("name", existing.name),
        purpose=provided.get("purpose", existing.purpose),
        version=provided.get("version", existing.version),
        inputs=provided.get("inputs", existing.inputs),
        preconditions=provided.get("preconditions", existing.preconditions),
        steps=provided.get("steps", existing.steps),
        constraints=provided.get("constraints", existing.constraints),
        allowed_tools=provided.get("allowed_tools", existing.allowed_tools),
        approval_required=provided.get("approval_required", existing.approval_required),
        expected_output=provided.get("expected_output", existing.expected_output),
        failure_behavior=provided.get("failure_behavior", existing.failure_behavior),
        provenance=provided.get("provenance", existing.provenance),
        risk=provided.get("risk", existing.risk),
        status=provided.get("status", existing.status),
    )

    try:
        result = await skill_service.update_skill(context, updated_skill)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Skill '{updated_skill.name}' version '{updated_skill.version}' "
            f"already exists in this tenant.",
        )
    return _skill_response(result)


@router.delete(
    "/tenants/{tenant_id}/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_skill(
    skill_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_DELETE)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> None:
    """Delete a Skill belonging to the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``skill:delete`` permission. The supplied ``tenant_id`` is explicitly
    validated for consistency against the trusted context (403 on mismatch).
    Deletion is tenant-scoped: a Skill outside the trusted tenant is not
    deleted and the response is indistinguishable from a successful no-op
    delete.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    await skill_service.delete_skill(context, skill_id)
    return None


@router.post(
    "/tenants/{tenant_id}/skills/{skill_id}/execute", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def execute_skill(
    skill_id: str,
    tenant_id: str,
    body: SkillExecuteRequest,
    context: TenantContext = Depends(require_tenant_permission(SKILL_EXECUTE)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """Execute a Skill within the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``skill:execute`` permission. The supplied ``tenant_id`` is explicitly
    validated for consistency against the trusted context (403 on
    mismatch). The controller adds NO execution logic of its own: it
    resolves nothing, authorizes no tools, and never touches the tool
    registry or handlers. Proposed tool calls are validated and executed
    exclusively by ``SkillExecutionService``, which delegates every action
    to ``ToolExecutionService`` (platform whitelist, per-tool RBAC,
    execution policy, input validation, tenant-scoped audit).

    Controlled outcomes (denied, failed, blocked, succeeded) are returned
    as structured 200 responses. A Skill outside the trusted tenant is
    indistinguishable from a missing Skill (404); malformed request
    metadata is rejected with 400 before any execution.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        result = await execution_service.execute(
            context,
            principal,
            skill_id,
            body.tool_calls,
            body.satisfied_preconditions,
            authorization,
            skill_inputs=body.skill_inputs,
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return _skill_execution_response(result)


@router.post(
    "/tenants/{tenant_id}/skills/{skill_id}/resume", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def resume_skill_execution(
    skill_id: str,
    tenant_id: str,
    body: SkillResumeRequest,
    context: TenantContext = Depends(require_tenant_permission(SKILL_EXECUTE)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """Resume the caller's own Skill run after human approval.

    Needs only the ``approval_id``. The server recorded the run when it
    stopped and decides from that record which steps are done and where
    to continue. The approval is consumed atomically before anything it
    covers runs. 404 when the caller has no run waiting on it.

    Requires ``skill:execute`` and a trusted X-10 tenant context.
    """
    _require_path_tenant_matches_context(tenant_id, context)
    return await _resume_skill_run(
        context, principal, authorization, execution_service, body, skill_id
    )
