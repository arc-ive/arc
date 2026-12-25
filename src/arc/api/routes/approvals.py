import logging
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
    ApprovalDecisionRequest,
)
from arc.domain.models import (
    ApprovalStatus,
    TenantContext,
)
from arc.security.authorization import (
    APPROVAL_DECIDE,
    APPROVAL_READ,
)
from arc.security.dependencies import (
    TenantReadScope,
    require_tenant_permission,
    require_tenant_permission_or_self,
)
from arc.services.approvals import (
    ApprovalConsumedError,
    ApprovalCorruptError,
    ApprovalError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalSelfDecisionError,
    ApprovalStateError,
    HumanApprovalService,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _approval_payload(approval) -> Dict[str, Any]:
    """Serialize an approval request for decision-making surfaces.

    Exposes the minimum information required to make a decision. NEVER
    includes raw tool arguments, the internal arguments digest, secrets,
    or tenant-external identifiers.
    """
    return {
        "id": approval.id,
        "tool_name": approval.tool_name,
        "tool_version": approval.tool_version,
        "risk_level": approval.risk_level,
        "status": approval.status.value,
        "requester_user_id": approval.requester_user_id,
        "input_summary": approval.input_summary,
        "created_at": approval.created_at.isoformat(),
        "expires_at": approval.expires_at.isoformat(),
        "decided_at": approval.decided_at.isoformat() if approval.decided_at else None,
        "decided_by_user_id": approval.decided_by_user_id,
        "consumed_at": approval.consumed_at.isoformat() if approval.consumed_at else None,
        # Set while a Skill run waits for this: once decided, continue that run, or the
        # Agent run it is part of, instead of calling the tool.
        "skill_id": approval.skill_id,
        "run_id": approval.run_id,
        "agent_run_id": approval.agent_run_id,
    }


@router.get("/tenants/{tenant_id}/approvals", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_approval_requests(
    tenant_id: str,
    status_filter: Optional[ApprovalStatus] = Query(default=None, alias="status"),
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(APPROVAL_READ)),
    human_approval_service: HumanApprovalService = Depends(
        lambda: app_context.human_approval_service
    ),
) -> Dict[str, Any]:
    """List Human Intervention approval requests for the trusted tenant.

    Requires path-consistent tenant scope. ``approval:read`` grants the
    tenant-wide listing; a caller without it sees ONLY the requests they
    themselves raised (ADR-012), narrowed in SQL so both the page and
    ``total`` are scoped. Expired pending rows are reported as ``expired``
    (lazy derivation). Responses contain redacted summaries only -- never
    raw tool arguments.
    """
    context = scope.context
    params = PaginationParams.from_query(limit, offset)
    try:
        approvals, total = await human_approval_service.list_requests_paginated(
            context,
            params.limit,
            params.offset,
            status_filter,
            requester_user_id=scope.restrict_to_user_id,
        )
    except ApprovalCorruptError:
        logger.exception(
            "Corrupt approval row encountered while listing approvals for tenant '%s'",
            context.tenant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Approval request data is invalid",
        )
    return paginate([_approval_payload(a) for a in approvals], total, params)


@router.get("/tenants/{tenant_id}/approvals/{approval_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_approval_request(
    tenant_id: str,
    approval_id: str,
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(APPROVAL_READ)),
    human_approval_service: HumanApprovalService = Depends(
        lambda: app_context.human_approval_service
    ),
) -> Dict[str, Any]:
    """Read one approval request within the trusted tenant.

    ``approval:read`` reads any request in the tenant; a caller without it
    reads only their own (ADR-012) and receives 404 for anyone else's --
    the same answer as a row that does not exist, so an unreadable scope
    never confirms the approval is there.
    """
    context = scope.context
    try:
        approval = await human_approval_service.get_request(
            context, approval_id, requester_user_id=scope.restrict_to_user_id
        )
    except ApprovalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found"
        )
    except ApprovalCorruptError:
        logger.exception(
            "Corrupt approval row encountered while reading approval '%s' for tenant '%s'",
            approval_id,
            context.tenant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Approval request data is invalid",
        )
    return _approval_payload(approval)


@router.post(
    "/tenants/{tenant_id}/approvals/{approval_id}/decisions",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def decide_approval_request(
    tenant_id: str,
    approval_id: str,
    decision_data: ApprovalDecisionRequest,
    context: TenantContext = Depends(require_tenant_permission(APPROVAL_DECIDE)),
    human_approval_service: HumanApprovalService = Depends(
        lambda: app_context.human_approval_service
    ),
) -> Dict[str, Any]:
    """Make the terminal approve/reject decision for one request.

    Requires ``approval:decide`` and path-consistent tenant scope. The
    deciding identity comes exclusively from the authenticated principal.
    Decisions are terminal; expired requests fail with 409 and become
    terminal ``expired``. Execution never happens here: consuming an
    approved request remains an authorized ToolExecutionService flow.
    """
    decision = (
        ApprovalStatus.APPROVED if decision_data.decision == "approve" else ApprovalStatus.REJECTED
    )
    try:
        approval = await human_approval_service.decide_request(
            context, context.user_id, approval_id, decision
        )
    except ApprovalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found"
        )
    except ApprovalExpiredError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ApprovalSelfDecisionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (ApprovalStateError, ApprovalConsumedError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ApprovalError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Approval decision failed",
        )
    return _approval_payload(approval)
