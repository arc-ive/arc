from typing import Any, Dict, Optional

from fastapi import (
    HTTPException,
    status,
)

from arc.api.schemas import (
    SkillResumeRequest,
)
from arc.db.connection import NotFoundError
from arc.domain.models import (
    SkillExecutionResult,
    TenantContext,
)
from arc.security.authorization import (
    AuthorizationService,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.approvals import (
    ApprovalNotFoundError,
)
from arc.services.skill_execution import SkillExecutionService


def _skill_execution_response(result: SkillExecutionResult) -> Dict[str, Any]:
    """Serialize a SkillExecutionResult for the API response envelope.

    Steps preserve the engine's structured outcomes: successful steps
    carry their tool version and output; failed steps carry only the
    safe ``error_kind``. No raw exceptions or internal details cross
    this boundary.
    """
    response = {
        "id": result.id,
        "tenant_id": result.tenant_id,
        "principal_id": result.principal_id,
        "skill_id": result.skill_id,
        "skill_name": result.skill_name,
        "skill_version": result.skill_version,
        "status": result.status.value,
        "error_kind": result.error_kind,
        "steps": [
            {
                "sequence": step.sequence,
                "tool_name": step.tool_name,
                "status": step.status.value,
                "tool_version": step.tool_version,
                "output": step.output,
                "error_kind": step.error_kind,
            }
            for step in result.steps
        ],
        "created_at": result.created_at.isoformat(),
    }
    if result.approval_id is not None:
        response["approval_id"] = result.approval_id
    return response


def _require_path_tenant_matches_context(path_tenant_id: str, context: TenantContext) -> None:
    """Reject a request whose path tenant does not match the trusted context.

    The trusted ``TenantContext`` remains the authoritative tenant boundary:
    the service derives the tenant exclusively from it. This is a defensive
    consistency check that makes the invariant explicit and fails closed
    (403) if the path tenant ever diverges from the established context.
    """
    if path_tenant_id != context.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access to the requested tenant is denied",
        )


async def _resume_skill_run(
    context: TenantContext,
    principal: AuthenticatedPrincipal,
    authorization: AuthorizationService,
    execution_service: SkillExecutionService,
    body: SkillResumeRequest,
    skill_id: Optional[str],
) -> Dict[str, Any]:
    """Resume the caller's stopped Skill run, for both resume endpoints."""
    try:
        result = await execution_service.resume(
            context,
            principal,
            body.approval_id,
            authorization,
            skill_id=skill_id,
            tool_calls=body.tool_calls,
            satisfied_conditions=body.satisfied_preconditions,
            skill_inputs=body.skill_inputs,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return _skill_execution_response(result)
