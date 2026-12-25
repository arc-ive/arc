import json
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
from arc.api.routes.common import _require_path_tenant_matches_context
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    ToolExecuteRequest,
)
from arc.domain.models import (
    TenantContext,
)
from arc.security.authorization import (
    TOOL_EXECUTE,
    TOOL_READ,
    AuthorizationService,
)
from arc.security.dependencies import (
    get_authenticated_principal,
    get_authorization_service,
    require_tenant_permission,
)
from arc.security.encryption import EncryptionService
from arc.security.models import AuthenticatedPrincipal
from arc.services.approvals import (
    ApprovalError,
)
from arc.services.tools import (
    ToolDefinition,
    ToolDeniedError,
    ToolExecutionError,
    ToolExecutionService,
    ToolNotFoundError,
    ToolValidationError,
)

router = APIRouter()


def _tool_definition_payload(tool: ToolDefinition) -> Dict[str, Any]:
    """Serialize an approved tool definition for the catalog API response.

    Only safe metadata is exposed: never the handler or any execution
    detail. The catalog is platform-owned: tenants can read it but can
    never register, modify, or upload tools through it.
    """
    return {
        "name": tool.name,
        "version": tool.version,
        "description": tool.description,
        "risk_level": tool.risk_level.value,
        "required_permissions": sorted(
            permission.value for permission in tool.required_permissions
        ),
        "input_schema": tool.input_schema,
        "output_schema": tool.output_schema,
    }


def get_tool_service() -> ToolExecutionService:
    """Return the shared AI Tool execution service (platform-owned catalog).

    Exposed as a named dependency so tests can override the catalog
    service; the catalog itself is always platform-owned and code-defined.
    """
    return app_context.tool_service


@router.get("/tenants/{tenant_id}/tools", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_tools(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(TOOL_READ)),
    tool_service: ToolExecutionService = Depends(get_tool_service),
) -> Dict[str, Any]:
    """List the platform-owned AI Tool catalog for the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the ``tool:read``
    permission. The path ``tenant_id`` is validated for consistency against
    the trusted context (403 on mismatch). Tenants gain tenant-scoped
    access to the platform-owned catalog; the catalog is identical for
    every tenant and contains only safe metadata. Tenants cannot register,
    upload, or modify tools.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    all_tools = tool_service.list_tools(context)
    total = len(all_tools)
    sliced = all_tools[params.offset : params.offset + params.limit]
    return paginate([_tool_definition_payload(t) for t in sliced], total, params)


@router.post("/tenants/{tenant_id}/tools/{name}/execute", responses=AUTHENTICATED_ERROR_RESPONSES)
async def execute_tool(
    tenant_id: str,
    name: str,
    body: ToolExecuteRequest,
    context: TenantContext = Depends(require_tenant_permission(TOOL_EXECUTE)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    tool_service: ToolExecutionService = Depends(get_tool_service),
) -> Dict[str, Any]:
    """Execute an approved AI Tool within the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``tool:execute`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context (403 on mismatch) but is
    request input only; the tenant boundary is derived exclusively from
    the trusted context. Per-tool authorization is enforced fail-closed
    inside the service: the caller must also hold every permission
    declared by the tool, otherwise execution is denied (403). Only
    platform-owned, code-defined tools are executable. Errors are generic
    and safe: no internal details are exposed.

    Controlled outcomes are structured 200 responses carrying ``status``,
    matching ``POST /agent/runs`` and the skill execution endpoint:

    - ``executed`` — the handler ran; ``output`` carries its result.
    - ``approval_required`` — the tool is gated by REQUIRE_HUMAN_APPROVAL.
      Nothing ran; a pending approval was created and ``approval_id``
      names it. Re-send the identical input with that ``approval_id``
      once a second person has approved it.

    A genuine denial (missing permission, DENY policy) remains a 403.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    raw_input = body.input
    approval_id = body.approval_id

    # Resume (issue #300). Approval is asynchronous: by the time a second
    # person decides, the requester's browser no longer holds the
    # arguments, and input_summary is deliberately redacted and truncated
    # so it cannot reconstruct them. When a resume arrives with an
    # approval and no arguments, the exact approved arguments are
    # recovered from encrypted storage.
    #
    # This is a convenience, never an authority: the recovered arguments
    # are still hashed and checked against the approval's
    # arguments_digest by ToolExecutionService before anything executes,
    # exactly as caller-supplied arguments are. A caller who DOES send
    # arguments keeps the existing behaviour unchanged, including the
    # digest mismatch that rejects modified arguments.
    if approval_id is not None and not raw_input:
        approval_service = app_context.human_approval_service
        if approval_service is not None:
            try:
                ciphertext = await approval_service.approved_input_for_resume(context, approval_id)
            except ApprovalError:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Tool execution is not permitted",
                )
            if ciphertext is not None:
                try:
                    raw_input = json.loads(EncryptionService().decrypt(ciphertext))
                except Exception:
                    # Missing key, rotated key, tampered ciphertext,
                    # unparseable payload. Fail closed and let the caller
                    # re-send the arguments explicitly.
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Approved input could not be recovered; resend the input",
                    )

    try:
        result = await tool_service.execute_tool(
            context,
            principal,
            name,
            raw_input,
            authorization,
            approval_id=approval_id,
        )
    except ToolNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tool not found")
    except ToolValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid tool input")
    except ToolDeniedError as exc:
        # A REQUIRE_HUMAN_APPROVAL tool is not a denial: the service has
        # already created a pending approval request and carries its id on
        # the exception for exactly this purpose. Reporting it as 403
        # "not permitted" told the caller the opposite of what happened —
        # Arc had filed an approval in their name and they were shown an
        # error, with no id and no way to find it.
        #
        # Controlled outcomes are structured 200 responses here, matching
        # POST /agent/runs and the skill execution endpoint, which both
        # already report approval_required that way.
        if exc.approval_id is not None:
            return {
                "tool": name,
                "status": "approval_required",
                "approval_id": exc.approval_id,
                "output": None,
            }
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tool execution is not permitted",
        )
    except ToolExecutionError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Tool execution failed",
        )

    return {
        "tool": result.tool_name,
        "version": result.tool_version,
        "status": "executed",
        "output": result.output,
    }
