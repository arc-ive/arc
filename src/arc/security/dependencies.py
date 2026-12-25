"""FastAPI dependencies for X-11 authentication and authorization.

This is the smallest stable application-level contract. Downstream modules
consume ``AuthenticatedPrincipal``, the trusted ``TenantContext``, and
permission checks WITHOUT knowing anything about JWT parsing, the JWT
secret, token validation internals, or credential storage.

Responsibilities are separated:
- ``get_authenticated_principal`` — authentication (session cookie OR JWT bearer).
- ``get_trusted_tenant_context`` — X-10 tenant boundary only.
- ``require_permission`` / ``require_tenant_permission`` — authorization only.
- ``require_tenant_permission_or_self`` — the same, narrowed to the
  caller's own rows when the permission is absent (ADR-012).
"""

from dataclasses import dataclass
from functools import lru_cache
from typing import Callable, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from arc.db.connection import NotFoundError
from arc.db.scope import enter_platform_scope, enter_tenant_scope, platform_scope
from arc.domain.models import TenantContext, User
from arc.security.authorization import ROLE_PERMISSIONS, AuthorizationService
from arc.security.jwt import AuthenticationError, JwtService
from arc.security.models import ApplicationRole, AuthenticatedPrincipal, Permission
from arc.security.session import SESSION_COOKIE_NAME, SessionService
from arc.security.settings import SecurityConfigurationError
from arc.security.settings import get_security_settings as load_security_settings
from arc.services.domain import TenantSuspendedError

_bearer = HTTPBearer(auto_error=False)


@lru_cache(maxsize=None)
def _security_settings():
    """Cached settings built from the environment at first use."""
    return load_security_settings()


@lru_cache(maxsize=None)
def get_jwt_service() -> JwtService:
    """Return the shared JWT service (internal authentication concern)."""
    return JwtService(_security_settings())


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _forbidden(detail: str = "Access denied") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def get_authenticated_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> AuthenticatedPrincipal:
    """Authenticate the request and return the authenticated principal.

    Supports two authentication methods:
    1. Server-side session cookie (primary for browser UX)
    2. Bearer JWT token (backward compatibility for API clients/tests)

    The principal's ``user_id`` comes exclusively from the validated
    session or JWT ``sub`` claim. Missing, malformed, or invalid
    credentials produce a generic 401.

    Raises:
        HTTPException 401: when credentials are missing or invalid.
    """
    # Try session cookie first (browser UX)
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if session_id:
        session_service: SessionService = request.app.state.session_service
        user: User | None = await session_service.validate_session(session_id)
        if user is not None:
            return AuthenticatedPrincipal(user_id=user.id)

    # Fall back to Bearer token (API clients, tests)
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise _unauthorized()

    try:
        user_id = get_jwt_service().decode_access_token(credentials.credentials)
    except (AuthenticationError, SecurityConfigurationError):
        raise _unauthorized()

    return AuthenticatedPrincipal(user_id=user_id)


class _RequestAuthorization(AuthorizationService):
    """The caller's role for this request: platform flag, else their role in the trusted tenant.

    Read at check time, because some routes build this before the context exists.
    """

    def __init__(self, request: Request, user_id: str, platform_admin: bool):
        super().__init__()
        self._request = request
        self._user_id = user_id
        self._platform_admin = platform_admin

    def role_for(self, user_id: str) -> Optional[ApplicationRole]:
        if user_id != self._user_id:
            return None
        if self._platform_admin:
            return ApplicationRole.PLATFORM_ADMINISTRATOR
        return getattr(self._request.state, "application_role", None)


async def get_authorization_service(
    request: Request,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
) -> AuthorizationService:
    """Return the authorization service for this request. No role means denied."""
    from arc.api.context import app_context  # deferred: avoids import cycle

    # An established context already carries the answer; only load the user without one.
    role = getattr(request.state, "application_role", None)
    platform_admin = role is ApplicationRole.PLATFORM_ADMINISTRATOR
    if role is None:
        try:
            with platform_scope():
                user = await app_context.user_service.get_user(principal.user_id)
            platform_admin = user.is_platform_admin
        except NotFoundError:
            pass
    return _RequestAuthorization(request, principal.user_id, platform_admin)


#: Request-state attribute carrying the authorized tenant ID resolved by
#: ``get_trusted_tenant_context``. Written only after membership is
#: verified, so request telemetry can attribute the resolved tenant
#: without ever trusting raw client input. Read by
#: ``RequestTelemetryMiddleware``; nothing else uses this attribute.
RESOLVED_TENANT_STATE_KEY = "resolved_tenant_id"


async def get_trusted_tenant_context(
    request: Request,
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
) -> TenantContext:
    """Establish the trusted tenant context through the X-10 boundary.

    The client-supplied ``tenant_id`` is request input only. Identity comes
    exclusively from the authenticated principal. The X-10
    ``TenantContextService.create_tenant_context`` verifies the persisted
    membership and derives the membership role from the database.

    On success the resolved tenant ID is published to request state for
    telemetry attribution (bookkeeping only — never authorization).

    Raises:
        HTTPException 400: for invalid tenant context input.
        HTTPException 403: for missing membership / cross-tenant access /
            missing tenant context (fail closed, no data leakage).
    """
    from arc.api.context import app_context  # deferred: avoids import cycle

    try:
        with platform_scope():  # membership is not proven yet
            context = await app_context.tenant_context_service.create_tenant_context(
                tenant_id=tenant_id,
                user_id=principal.user_id,
            )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid tenant context"
        )
    except TenantSuspendedError:
        # Deliberately the same wording as a missing membership. A
        # suspended customer's users learn that access is denied, not
        # that their company has been suspended by the platform
        # operator -- that is the operator's news to deliver, not an
        # error message's (ADR-011).
        raise _forbidden("Access to the requested tenant is denied")
    except NotFoundError:
        raise _forbidden("Access to the requested tenant is denied")
    request.state.resolved_tenant_id = context.tenant_id
    request.state.application_role = context.application_role
    enter_tenant_scope(context.tenant_id)
    return context


def require_permission(permission: Permission) -> Callable:
    """Return a dependency requiring a GLOBAL permission.

    Global permissions (for example ``tenant:create``) do NOT require a
    tenant context. Authentication alone never grants permission.

    The request then sees every tenant in the database, so a permission
    that a company role also holds is refused when the route is declared.
    """
    for role, granted in ROLE_PERMISSIONS.items():
        if permission in granted and role is not ApplicationRole.PLATFORM_ADMINISTRATOR:
            raise ValueError(f"{permission.value} is not a platform permission")

    # async: a scope entered in a worker thread would not reach the endpoint.
    async def dependency(
        principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
        authorization: AuthorizationService = Depends(get_authorization_service),
    ) -> AuthenticatedPrincipal:
        if not authorization.has_permission(principal, permission):
            raise _forbidden("Insufficient permissions")
        enter_platform_scope()
        return principal

    return dependency


@dataclass(frozen=True)
class TenantReadScope:
    """A trusted tenant context plus the row scope the caller has earned.

    ``restrict_to_user_id`` is ``None`` when the caller holds the
    tenant-wide read permission. Otherwise it carries the caller's own
    authenticated user ID, and the route MUST narrow its query to rows
    owned by that user — in SQL, not after fetching (ADR-012).

    Read routes only. "Self-scoped" has no meaning for a write.
    """

    context: TenantContext
    restrict_to_user_id: Optional[str]


def require_tenant_permission_or_self(permission: Permission) -> Callable:
    """Return a dependency granting tenant-wide OR self-scoped read (ADR-012).

    Order is unchanged: authenticated principal -> X-10 trusted tenant
    context -> permission check. A non-member is still refused before the
    permission is consulted, so self-scope never crosses a tenant.

    The only difference from :func:`require_tenant_permission` is that a
    missing permission narrows the caller instead of denying them: they
    may read the rows they themselves created, and nothing else. A caller
    with no application role at all therefore resolves to self-scope, and
    since such a caller cannot execute tools they own no rows to read.
    """

    def dependency(
        context: TenantContext = Depends(get_trusted_tenant_context),
        principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
        authorization: AuthorizationService = Depends(get_authorization_service),
    ) -> TenantReadScope:
        if authorization.has_permission(principal, permission):
            return TenantReadScope(context=context, restrict_to_user_id=None)
        return TenantReadScope(context=context, restrict_to_user_id=principal.user_id)

    return dependency


def require_membership_administration() -> Callable:
    """Authorize membership administration by either route (ADR-009).

    Two authorities can administer membership, and they reach the tenant
    differently:

    - A **platform administrator** holds the global ``membership:create``
      and is deliberately NOT a member of any customer tenant (ADR-003).
      Requiring a trusted tenant context would lock them out of the
      provisioning they are responsible for, so for them the path tenant
      is authoritative, exactly as it was before ADR-009.
    - A **company administrator** holds tenant-scoped
      ``membership:manage``. For them the trusted context is
      authoritative and the path is only validated against it, so a
      request aimed at another tenant fails while establishing context.

    Returns the tenant id the caller is authorized for. Neither authority
    can reach a tenant the other could not: the global permission is
    granted only to the platform role, and the scoped permission is only
    ever evaluated against a context the caller proved membership of.
    """

    async def dependency(
        request: Request,
        tenant_id: str,
        principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
        authorization: AuthorizationService = Depends(get_authorization_service),
    ) -> str:
        from arc.security.authorization import MEMBERSHIP_CREATE, MEMBERSHIP_MANAGE

        if authorization.has_permission(principal, MEMBERSHIP_CREATE):
            enter_tenant_scope(tenant_id)
            return tenant_id

        # The scoped permission only exists inside a tenant the caller
        # belongs to, so membership is proved before it is checked.
        context = await get_trusted_tenant_context(request, tenant_id, principal)

        if not authorization.has_permission(principal, MEMBERSHIP_MANAGE):
            raise _forbidden("Insufficient permissions")

        return context.tenant_id

    return dependency


def require_tenant_permission(permission: Permission) -> Callable:
    """Return a dependency requiring a trusted tenant context AND a permission.

    Order: authenticated principal -> X-10 trusted tenant context ->
    application role permission check. Any failure denies the request.
    """

    def dependency(
        context: TenantContext = Depends(get_trusted_tenant_context),
        principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
        authorization: AuthorizationService = Depends(get_authorization_service),
    ) -> TenantContext:
        if not authorization.has_permission(principal, permission):
            raise _forbidden("Insufficient permissions")
        return context

    return dependency
