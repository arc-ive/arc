import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import asyncpg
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
    MembershipCreateRequest,
    MembershipRoleRequest,
    TenantCreateRequest,
    TenantStatusRequest,
    TenantUpdateRequest,
    UserCreateRequest,
)
from arc.db.connection import DatabaseError, DuplicateKeyError, NotFoundError
from arc.db.scope import platform_scope
from arc.domain.models import (
    Tenant,
    TenantContext,
    User,
)
from arc.security.authorization import (
    ROLE_PERMISSIONS,
    TENANT_CREATE,
    TENANT_LIST,
    TENANT_READ,
    TENANT_SUSPEND,
    TENANT_UPDATE,
    USER_CREATE,
    USER_READ,
    AuthorizationService,
)
from arc.security.dependencies import (
    get_authenticated_principal,
    get_authorization_service,
    require_membership_administration,
    require_permission,
    require_tenant_permission,
)
from arc.security.models import ApplicationRole, AuthenticatedPrincipal
from arc.services.domain import (
    MembershipService,
    TenantService,
    UserService,
)

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/auth/me", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_authenticated_profile(
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
    membership_service: MembershipService = Depends(lambda: app_context.membership_service),
) -> Dict[str, Any]:
    """Return the authenticated user's authorized profile.

    Self-scoped: identity comes exclusively from the validated session or
    JWT ``sub``; no client-supplied user ID or tenant context is accepted.
    The top-level role is set for platform administrators only; everyone
    else's role is per company, on each membership, with its permissions.

    The returned permissions are INFORMATIONAL (UX hints) only. The backend
    re-checks authentication, tenant membership, and permissions on every
    protected request and remains the authorization authority.
    """
    role = authorization_service.role_for(principal.user_id)

    # Fetch the full user profile for email/display_name/avatar_url.
    # Falls back gracefully if user is not in the database (JWT-only flow).
    user = None
    with platform_scope():  # their own memberships, in every company
        memberships = await membership_service.get_memberships_for_user(principal.user_id)
        try:
            user = await app_context.user_service.get_user(principal.user_id)
        except NotFoundError:
            pass

    def permissions_of(of: Optional[ApplicationRole]) -> list[str]:
        return sorted(permission.value for permission in ROLE_PERMISSIONS.get(of, frozenset()))

    def in_company(stored: ApplicationRole) -> ApplicationRole:
        return role if role is ApplicationRole.PLATFORM_ADMINISTRATOR else stored

    return {
        "user_id": principal.user_id,
        "email": user.email if user else None,
        "display_name": (user.display_name or user.username) if user else None,
        "avatar_url": user.avatar_url if user else None,
        "role": role.value if role else None,
        "permissions": permissions_of(role),
        "memberships": [
            {
                "tenant_id": membership.tenant_id,
                "role": membership.role.value,
                "application_role": in_company(membership.application_role).value,
                "permissions": permissions_of(in_company(membership.application_role)),
                "created_at": membership.created_at.isoformat(),
                "updated_at": membership.updated_at.isoformat(),
            }
            for membership in memberships
        ],
    }


@router.post("/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_tenant(
    tenant_data: TenantCreateRequest,
    principal: AuthenticatedPrincipal = Depends(require_permission(TENANT_CREATE)),
    tenant_service: TenantService = Depends(lambda: app_context.tenant_service),
) -> Dict[str, Any]:
    """Create a new tenant.

    Protected: requires the global ``tenant:create`` permission
    (PLATFORM_ADMINISTRATOR). No tenant context is required.

    The authenticated creator is automatically assigned OWNER membership
    for the new tenant. The tenant and membership are created atomically.
    """
    tenant = Tenant(
        id=tenant_data.id,
        name=tenant_data.name,
        status=tenant_data.status,
    )
    try:
        created_tenant = await tenant_service.create_tenant_with_owner(tenant, principal.user_id)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tenant already exists",
        )
    except DatabaseError as e:
        if not isinstance(e.__cause__, asyncpg.ForeignKeyViolationError):
            raise
        # user_id is not in the users table. Return 400 so the caller gets an
        # actionable message instead of an opaque 500.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Failed to create tenant: the authenticated user does not exist "
                "in the users table. Create the user first."
            ),
        ) from e
    return {
        "id": created_tenant.id,
        "name": created_tenant.name,
        "status": created_tenant.status,
        "created_at": created_tenant.created_at.isoformat(),
        "updated_at": created_tenant.updated_at.isoformat(),
    }


@router.get("/platform/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_platform_tenants(
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    _: AuthenticatedPrincipal = Depends(require_permission(TENANT_LIST)),
    tenant_service: TenantService = Depends(lambda: app_context.tenant_service),
) -> Dict[str, Any]:
    """List all tenants — PLATFORM_ADMINISTRATOR only.

    Protected: requires the global ``tenant:list`` permission
    (PLATFORM_ADMINISTRATOR). Returns all tenants regardless of membership.
    No tenant context is required.
    """
    params = PaginationParams.from_query(limit, offset)
    tenants, total = await tenant_service.list_all_tenants_paginated(params.limit, params.offset)
    return paginate(
        [
            {
                "id": tenant.id,
                "name": tenant.name,
                "status": tenant.status,
                "industry": tenant.industry,
                "created_at": tenant.created_at.isoformat(),
                "updated_at": tenant.updated_at.isoformat(),
            }
            for tenant in tenants
        ],
        total,
        params,
    )


@router.get("/tenants/{tenant_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_tenant(
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(TENANT_READ)),
    tenant_service: TenantService = Depends(lambda: app_context.tenant_service),
) -> Dict[str, Any]:
    """Get tenant by ID.

    Protected: requires a trusted X-10 tenant context for the
    authenticated principal and the ``tenant:read`` permission. Cross-tenant
    access and missing membership are denied.
    """
    tenant = await tenant_service.get_tenant(tenant_id)
    return {
        "id": tenant.id,
        "name": tenant.name,
        "status": tenant.status,
        "industry": tenant.industry,
        "address": tenant.address,
        "phone": tenant.phone,
        "website": tenant.website,
        "logo_url": tenant.logo_url,
        "created_at": tenant.created_at.isoformat(),
        "updated_at": tenant.updated_at.isoformat(),
    }


@router.post("/tenants/{tenant_id}/status", responses=AUTHENTICATED_ERROR_RESPONSES)
async def set_tenant_status(
    tenant_id: str,
    body: TenantStatusRequest,
    _: AuthenticatedPrincipal = Depends(require_permission(TENANT_SUSPEND)),
    tenant_service: TenantService = Depends(lambda: app_context.tenant_service),
) -> Dict[str, Any]:
    """Suspend or restore a tenant (ADR-011).

    Protected by ``tenant:suspend``, held by PLATFORM_ADMINISTRATOR
    alone. Deliberately NOT ``tenant:update``: a company administrator
    holds that for editing their own company profile. A customer can
    neither suspend nor un-suspend themselves, nor anyone else.

    Separate from ``PUT /tenants/{tenant_id}`` on purpose: a tenant must
    never be suspended as a side effect of editing a company profile.
    That endpoint still refuses ``status`` outright.

    Suspension has a real effect rather than a decorative one. A
    suspended tenant cannot establish a trusted tenant context, so every
    tenant-scoped route fails closed — knowledge, skills, tools,
    approvals, agents, connectors, observability and Ask Arc alike,
    because each establishes a context first.

    Platform routes still list and read a suspended tenant, so a stopped
    customer stays administrable and auditable. The change is lossless
    and reversible: restoring is the same call with ``active``.
    """
    try:
        tenant = await tenant_service.set_tenant_status(tenant_id, body.status)
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")
    return {
        "id": tenant.id,
        "name": tenant.name,
        "status": tenant.status,
        "created_at": tenant.created_at.isoformat(),
        "updated_at": tenant.updated_at.isoformat(),
    }


@router.put("/tenants/{tenant_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def update_tenant(
    tenant_id: str,
    tenant_data: TenantUpdateRequest,
    context: TenantContext = Depends(require_tenant_permission(TENANT_UPDATE)),
    tenant_service: TenantService = Depends(lambda: app_context.tenant_service),
) -> Dict[str, Any]:
    """Update tenant company configuration.

    Protected: requires a trusted X-10 tenant context for the
    authenticated principal and the ``tenant:update`` permission.
    Cross-tenant access and missing membership are denied.
    """
    existing = await tenant_service.get_tenant(tenant_id)
    # Only keys the caller actually sent may override stored values; an omitted
    # key must leave the existing value untouched, while an explicit empty
    # string clears the field.
    provided = tenant_data.model_dump(exclude_unset=True)
    updated = Tenant(
        id=existing.id,
        name=provided.get("name", existing.name),
        status=existing.status,
        industry=provided.get("industry", existing.industry),
        address=provided.get("address", existing.address),
        phone=provided.get("phone", existing.phone),
        website=provided.get("website", existing.website),
        logo_url=provided.get("logo_url", existing.logo_url),
        created_at=existing.created_at,
        updated_at=datetime.now(timezone.utc),
    )
    result = await tenant_service.update_tenant(updated)
    return {
        "id": result.id,
        "name": result.name,
        "status": result.status,
        "industry": result.industry,
        "address": result.address,
        "phone": result.phone,
        "website": result.website,
        "logo_url": result.logo_url,
        "created_at": result.created_at.isoformat(),
        "updated_at": result.updated_at.isoformat(),
    }


@router.post("/users", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_user(
    user_data: UserCreateRequest,
    _: AuthenticatedPrincipal = Depends(require_permission(USER_CREATE)),
    user_service: UserService = Depends(lambda: app_context.user_service),
) -> Dict[str, Any]:
    """Create a new user.

    Protected: requires the global ``user:create`` permission
    (PLATFORM_ADMINISTRATOR). No tenant context is required.
    """
    user = User(
        id=user_data.id,
        email=user_data.email,
        username=user_data.username,
        status=user_data.status,
    )
    try:
        created_user = await user_service.create_user(user)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User already exists",
        )
    return {
        "id": created_user.id,
        "email": created_user.email,
        "username": created_user.username,
        "status": created_user.status,
        "created_at": created_user.created_at.isoformat(),
        "updated_at": created_user.updated_at.isoformat(),
    }


@router.get("/platform/users", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_platform_users(
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    _: AuthenticatedPrincipal = Depends(require_permission(USER_READ)),
    user_service: UserService = Depends(lambda: app_context.user_service),
) -> Dict[str, Any]:
    """List all provisioned users — PLATFORM_ADMINISTRATOR only.

    Protected: requires the global ``user:read`` permission
    (PLATFORM_ADMINISTRATOR). Returns all users regardless of tenant
    membership. No tenant context is required.
    """
    params = PaginationParams.from_query(limit, offset)
    users, total = await user_service.list_all_users_paginated(params.limit, params.offset)

    # Membership, in one query for the page. Without it the platform
    # directory is a flat list of every person across every customer with
    # nothing to organise it by, which is unreadable at any real scale.
    #
    # This is platform administration metadata, not tenant content:
    # ADR-008 already allows a PLATFORM_ADMINISTRATOR to CREATE
    # memberships for any user in any tenant, so reading which ones exist
    # is strictly less privileged. Tenant content -- knowledge,
    # approvals, skills -- stays unreachable from this plane.
    memberships = await app_context.membership_service.memberships_by_user(
        [user.id for user in users]
    )

    return paginate(
        [
            {
                "id": user.id,
                "email": user.email,
                "username": user.username,
                "status": user.status,
                "memberships": memberships.get(user.id, []),
                "created_at": user.created_at.isoformat(),
                "updated_at": user.updated_at.isoformat(),
            }
            for user in users
        ],
        total,
        params,
    )


@router.get("/tenants/{tenant_id}/users", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_users_for_tenant(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(TENANT_READ)),
    user_service: UserService = Depends(lambda: app_context.user_service),
) -> Dict[str, Any]:
    """Get all users for a tenant.

    Protected: requires a trusted X-10 tenant context and the ``tenant:read``
    permission. Cross-tenant access and missing membership are denied.
    """
    params = PaginationParams.from_query(limit, offset)
    users, total = await user_service.get_users_for_tenant_paginated(
        tenant_id, params.limit, params.offset
    )
    roles = await app_context.membership_service.application_roles(
        context.tenant_id, [user.id for user in users]
    )
    return paginate(
        [
            {
                "id": user.id,
                "email": user.email,
                "username": user.username,
                "status": user.status,
                "application_role": roles.get(user.id),
                "created_at": user.created_at.isoformat(),
                "updated_at": user.updated_at.isoformat(),
            }
            for user in users
        ],
        total,
        params,
    )


@router.post("/tenants/{tenant_id}/memberships", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_membership(
    tenant_id: str,
    membership_data: MembershipCreateRequest,
    effective_tenant_id: str = Depends(require_membership_administration()),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    user_service: UserService = Depends(lambda: app_context.user_service),
) -> Dict[str, Any]:
    """Add a user to a tenant.

    Protected by either authority (ADR-009): the global
    ``membership:create`` held by PLATFORM_ADMINISTRATOR, or tenant-scoped
    ``membership:manage`` held by COMPANY_ADMINISTRATOR in their own
    workspace.

    For a company administrator the tenant comes from the trusted
    context, so a request aimed at another tenant fails while
    establishing it. A platform administrator is deliberately not a
    member of any customer tenant (ADR-003), so requiring a context would
    lock them out of the provisioning they own; for them the path tenant
    is authoritative, exactly as before.

    The target ``user_id`` and ``role`` are administration inputs, not the
    caller's identity, which comes from the authenticated principal.
    Creating an Arc identity remains platform-only (``user:create``):
    adding an existing user to a workspace is administration, minting an
    identity is provisioning, and ADR-009 keeps them separate.
    """
    try:
        membership = await user_service.associate_user_with_tenant(
            user_id=membership_data.user_id,
            tenant_id=effective_tenant_id,
            role=membership_data.role,
            application_role=membership_data.application_role,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    _audit_role(principal, effective_tenant_id, membership.user_id, membership.application_role)
    return {
        "id": membership.id,
        "user_id": membership.user_id,
        "tenant_id": membership.tenant_id,
        "role": membership.role.value,
        "application_role": membership.application_role.value,
        "created_at": membership.created_at.isoformat(),
        "updated_at": membership.updated_at.isoformat(),
    }


def _audit_role(
    principal: AuthenticatedPrincipal, tenant_id: str, user_id: str, role: ApplicationRole
) -> None:
    logger.info(
        "membership_role_set tenant_id=%s user_id=%s actor_id=%s application_role=%s",
        tenant_id,
        user_id,
        principal.user_id,
        role.value,
    )


_LAST_ADMIN = (
    "This is the company's only company administrator. Make someone else a "
    "company administrator first."
)


@router.put("/tenants/{tenant_id}/memberships/{user_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def set_membership_role(
    tenant_id: str,
    user_id: str,
    body: MembershipRoleRequest,
    effective_tenant_id: str = Depends(require_membership_administration()),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    membership_service: MembershipService = Depends(lambda: app_context.membership_service),
) -> Dict[str, Any]:
    """Change a member's application role in one tenant (ADR-009 authorities).

    Nobody changes their own role, and a company keeps its last company
    administrator. Takes effect on the member's next request.
    """
    if user_id == principal.user_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="You cannot change your own role."
        )

    role = ApplicationRole(body.application_role)
    outcome = await membership_service.set_application_role(user_id, effective_tenant_id, role)
    if outcome == "not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No membership found for user {user_id} in tenant {tenant_id}",
        )
    if outcome == "last_admin":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_LAST_ADMIN)

    _audit_role(principal, effective_tenant_id, user_id, role)
    return {"user_id": user_id, "tenant_id": effective_tenant_id, "application_role": role.value}


@router.delete(
    "/tenants/{tenant_id}/memberships/{user_id}", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def delete_membership(
    tenant_id: str,
    user_id: str,
    effective_tenant_id: str = Depends(require_membership_administration()),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    membership_service: MembershipService = Depends(lambda: app_context.membership_service),
) -> Dict[str, Any]:
    """Remove a user from a tenant.

    Protected by either authority (ADR-009), as for creation.

    Two invariants are enforced here rather than in any UI, because a UI
    that hides a control does not prevent the request:

    - **A tenant always keeps at least one OWNER.** Removing the last one
      leaves a workspace nobody can administer, recoverable only by the
      platform operator.
    - **Nobody removes their own membership.** Self-removal is how an
      administrator locks themselves out of the workspace they are
      responsible for, and it reads as an accident far more often than an
      intention.
    """
    # Self-removal is decided from the request alone -- it needs no
    # database state, so checking it here costs nothing and gives a
    # clearer message than a generic refusal.
    if user_id == principal.user_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You cannot remove your own membership from this workspace.",
        )

    # Existence, the last-owner invariant and the delete are ONE atomic
    # operation under a row lock. Checking then deleting was a
    # time-of-check-to-time-of-use race: two owners removing each other
    # concurrently each saw two owners, both deletes proceeded, and the
    # tenant was left with none. Self-removal blocking does not prevent
    # that, because neither admin removes themselves.
    outcome = await membership_service.remove_preserving_last_owner(user_id, effective_tenant_id)

    if outcome == "not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No membership found for user {user_id} in tenant {tenant_id}",
        )
    if outcome == "last_owner":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This is the workspace's only owner. Make someone else an "
                "owner before removing them."
            ),
        )

    if outcome == "last_admin":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_LAST_ADMIN)

    return {"detail": "Membership removed"}


@router.get("/users/{user_id}/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_tenants_for_user(
    user_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    membership_service: MembershipService = Depends(lambda: app_context.membership_service),
) -> Dict[str, Any]:
    """Get all tenants for a user.

    Protected: self-scoped. The authenticated identity (JWT ``sub``) is
    authoritative. If the requested ``user_id`` differs from the principal's
    user ID, the request is denied with 403. The client-supplied ``user_id``
    is never treated as the authenticated identity and never silently
    substituted for the JWT identity.
    """
    if principal.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    params = PaginationParams.from_query(limit, offset)
    with platform_scope():  # their own memberships, in every company
        tenants, total = await membership_service.get_tenants_for_user_paginated(
            principal.user_id, params.limit, params.offset
        )
    return paginate(
        [
            {
                "id": tenant.id,
                "name": tenant.name,
                "status": tenant.status,
                "industry": tenant.industry,
                "address": tenant.address,
                "phone": tenant.phone,
                "website": tenant.website,
                "logo_url": tenant.logo_url,
                "created_at": tenant.created_at.isoformat(),
                "updated_at": tenant.updated_at.isoformat(),
            }
            for tenant in tenants
        ],
        total,
        params,
    )
