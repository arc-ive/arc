from typing import Any, Dict, List

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
)

from arc.api.context import app_context
from arc.db.connection import NotFoundError
from arc.db.scope import enter_platform_scope
from arc.security.authorization import (
    CAPABILITY_MANAGE,
    AuthorizationService,
)
from arc.security.dependencies import (
    get_authenticated_principal,
    get_authorization_service,
)
from arc.security.models import AuthenticatedPrincipal

router = APIRouter()


# ---------------------------------------------------------------------------
# Platform Capability management API (Issue #144, V2-ADR-004)
# ---------------------------------------------------------------------------


@router.get("/platform/capabilities")
async def list_platform_capabilities(
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> List[Dict[str, Any]]:
    _require_platform_admin(principal, authorization_service)
    svc = app_context.capability_service
    states = await svc.list_platform()
    return [
        {
            "capability_id": s.capability_id,
            "enabled": s.enabled,
            "updated_at": s.updated_at.isoformat(),
        }
        for s in states
    ]


@router.get("/platform/capabilities/{capability_id}")
async def get_platform_capability(
    capability_id: str,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> Dict[str, Any]:
    _require_platform_admin(principal, authorization_service)
    svc = app_context.capability_service
    state = await svc.get_platform(capability_id)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown capability: {capability_id}",
        )
    return {
        "capability_id": state.capability_id,
        "enabled": state.enabled,
        "updated_at": state.updated_at.isoformat(),
    }


@router.put("/platform/capabilities/{capability_id}")
async def update_platform_capability(
    capability_id: str,
    body: Dict[str, Any] = ...,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> Dict[str, Any]:
    _require_platform_admin(principal, authorization_service)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="enabled is required and must be a boolean",
        )
    svc = app_context.capability_service
    try:
        state = await svc.set_platform(capability_id, enabled)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    return {
        "capability_id": state.capability_id,
        "enabled": state.enabled,
        "updated_at": state.updated_at.isoformat(),
    }


@router.get("/tenants/{tenant_id}/capabilities")
async def list_tenant_capabilities(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> List[Dict[str, Any]]:
    _require_platform_admin(principal, authorization_service)
    svc = app_context.capability_service
    return await svc.list_tenant(tenant_id)


@router.get("/tenants/{tenant_id}/capabilities/{capability_id}")
async def get_tenant_capability(
    tenant_id: str,
    capability_id: str,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> Dict[str, Any]:
    _require_platform_admin(principal, authorization_service)
    svc = app_context.capability_service
    result = await svc.get_tenant(tenant_id, capability_id)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown capability: {capability_id}",
        )
    return result


@router.put("/tenants/{tenant_id}/capabilities/{capability_id}")
async def update_tenant_capability(
    tenant_id: str,
    capability_id: str,
    body: Dict[str, Any] = ...,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> Dict[str, Any]:
    _require_platform_admin(principal, authorization_service)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="enabled is required and must be a boolean",
        )
    svc = app_context.capability_service
    try:
        result = await svc.set_tenant(tenant_id, capability_id, enabled)
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    return result


def _require_platform_admin(
    principal: AuthenticatedPrincipal,
    authorization_service: AuthorizationService,
) -> None:
    if not authorization_service.has_permission(principal, CAPABILITY_MANAGE):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform administrator role required",
        )
    enter_platform_scope()
