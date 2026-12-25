"""API controllers for Arc multi-tenant foundation.

Security-sensitive operations are protected by X-11 authentication and
application RBAC:

- Tenant and user provisioning require a global permission
  (PLATFORM_ADMINISTRATOR only).
- Tenant-scoped reads require a trusted X-10 tenant context and the
  ``tenant:read`` permission.
- Tenant-scoped Skills management requires a trusted X-10 tenant context
  and the approved ``skill:create``/``skill:read``/``skill:delete``
  permissions.
- Tenant-scoped access to the platform-owned AI Tool catalog requires a
  trusted X-10 tenant context and the approved ``tool:read`` /
  ``tool:execute`` permissions; per-tool authorization additionally
  requires every permission declared by the tool.
- Identity-scoped listing is self-only: the requested ``user_id`` must
  equal the authenticated principal's user ID (JWT ``sub``).

Privileged and identity-sensitive development endpoints (membership
provisioning) are isolated in ``arc.api.dev_controllers``.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from starlette.concurrency import run_in_threadpool

from arc.api.pagination import PaginationParams, paginate
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    AgentResumeRequest,
    AgentRunRequest,
    ApprovalDecisionRequest,
    ConnectorCreateRequest,
    IntelligenceQueryRequest,
    KnowledgeCreateRequest,
    KnowledgeUpdateRequest,
    MembershipCreateRequest,
    SkillCreateRequest,
    SkillExecuteRequest,
    SkillResumeRequest,
    SkillUpdateRequest,
    TenantCreateRequest,
    TenantStatusRequest,
    TenantUpdateRequest,
    ToolExecuteRequest,
    UserCreateRequest,
)
from arc.db.connection import DatabaseError, DuplicateKeyError, NotFoundError
from arc.domain.models import (
    AgentExecutionResult,
    ApprovalStatus,
    ConnectorProvider,
    CredentialScope,
    IntelligenceAnswer,
    KnowledgeDocument,
    KnowledgeMatch,
    KnowledgeSource,
    Skill,
    SkillExecutionResult,
    SkillExecutionStepOutcome,
    Tenant,
    TenantContext,
    User,
    WebhookEvent,
)
from arc.security.authorization import (
    AGENT_EXECUTE,
    APPROVAL_DECIDE,
    APPROVAL_READ,
    CAPABILITY_MANAGE,
    CONNECTOR_CREATE,
    CONNECTOR_MANAGE_CREDENTIALS,
    CONNECTOR_READ,
    CONNECTOR_SYNC,
    KNOWLEDGE_CREATE,
    KNOWLEDGE_DELETE,
    KNOWLEDGE_READ,
    KNOWLEDGE_UPDATE,
    OBSERVABILITY_PLATFORM_READ,
    OBSERVABILITY_READ,
    ROLE_PERMISSIONS,
    SKILL_CREATE,
    SKILL_DELETE,
    SKILL_EXECUTE,
    SKILL_READ,
    SKILL_UPDATE,
    TENANT_CREATE,
    TENANT_LIST,
    TENANT_READ,
    TENANT_SUSPEND,
    TENANT_UPDATE,
    TOOL_EXECUTE,
    TOOL_READ,
    USER_CREATE,
    USER_READ,
    WEBHOOK_PROCESS,
    WEBHOOK_READ,
    AuthorizationService,
)
from arc.security.dependencies import (
    TenantReadScope,
    get_authenticated_principal,
    get_authorization_service,
    require_membership_administration,
    require_permission,
    require_tenant_permission,
    require_tenant_permission_or_self,
)
from arc.security.encryption import EncryptionService
from arc.security.models import AuthenticatedPrincipal
from arc.services.agent import AgentExecutionService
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
from arc.services.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialService,
)
from arc.services.connector_sync import ConnectorSyncError, ConnectorSyncService
from arc.services.connectors import ConnectorService
from arc.services.document_extraction import (
    MAX_UPLOAD_BYTES,
    EmptyExtractionError,
    ExtractionError,
    ExtractionUnavailableError,
    FileTooLargeError,
    UnsupportedFormatError,
)
from arc.services.document_extraction import extract as extract_document
from arc.services.domain import (
    MembershipService,
    TenantContextService,
    TenantService,
    UserService,
)
from arc.services.embeddings import EmbeddingError
from arc.services.intelligence import UnifiedIntelligenceService
from arc.services.knowledge import KnowledgeService
from arc.services.llm import LlmError
from arc.services.observability import ObservabilityService
from arc.services.ocr import get_ocr_settings
from arc.services.pii import PiiGuardError
from arc.services.retrieval import RetrievalService
from arc.services.skill_execution import SkillExecutionService
from arc.services.skills import SkillService
from arc.services.tools import (
    ToolDefinition,
    ToolDeniedError,
    ToolExecutionError,
    ToolExecutionService,
    ToolNotFoundError,
    ToolValidationError,
)
from arc.services.webhook_ingestion import (
    MAX_BODY_BYTES,
    WebhookAuthenticationError,
    WebhookIngestionError,
    WebhookIngestionService,
    WebhookValidationError,
)
from arc.services.webhook_pipeline import (
    WebhookPipelineService,
    WebhookProcessingError,
)

logger = logging.getLogger("arc.api.controllers")

# Maximum accepted plaintext credential length in characters (V2-ADR-015).
# Bounds the value before encryption, persistence, or downstream processing.
MAX_CREDENTIAL_LENGTH = 10_000


class ServiceRegistry:
    """Registry for accessing domain services."""

    def __init__(self):
        self._services = {}

    def register(self, name: str, service):
        """Register a service."""
        self._services[name] = service

    def get(self, name: str):
        """Get a service by name."""
        return self._services[name]

    def get_optional(self, name: str, default=None):
        """Get a service that may legitimately not be registered.

        Separate from ``get`` on purpose: a missing REQUIRED service is a
        wiring bug and should raise, while an optional one (OCR, which is
        off unless configured) has a meaningful absent state.
        """
        return self._services.get(name, default)


class ApplicationContext:
    """Application context for service access."""

    def __init__(self):
        self.services = ServiceRegistry()

    def register_services(self, services: Dict[str, Any]):
        """Register domain services."""
        for name, service in services.items():
            self.services.register(name, service)

    @property
    def tenant_service(self) -> TenantService:
        return self.services.get("tenant_service")

    @property
    def user_service(self) -> UserService:
        return self.services.get("user_service")

    @property
    def membership_service(self) -> MembershipService:
        return self.services.get("membership_service")

    @property
    def tenant_context_service(self) -> TenantContextService:
        return self.services.get("tenant_context_service")

    @property
    def connector_service(self) -> ConnectorService:
        return self.services.get("connector_service")

    @property
    def connector_sync_service(self) -> ConnectorSyncService:
        return self.services.get("connector_sync_service")

    @property
    def connector_credential_service(self) -> ConnectorCredentialService:
        return self.services.get("connector_credential_service")

    @property
    def knowledge_service(self) -> KnowledgeService:
        return self.services.get("knowledge_service")

    @property
    def ocr_provider(self):
        """The configured OCR provider, or None when OCR is off (ADR-014)."""
        return self.services.get_optional("ocr_provider")

    @property
    def retrieval_service(self) -> RetrievalService:
        return self.services.get("retrieval_service")

    @property
    def intelligence_service(self) -> UnifiedIntelligenceService:
        return self.services.get("intelligence_service")

    @property
    def skill_service(self) -> SkillService:
        return self.services.get("skill_service")

    @property
    def skill_execution_service(self) -> SkillExecutionService:
        return self.services.get("skill_execution_service")

    @property
    def agent_service(self) -> AgentExecutionService:
        return self.services.get("agent_service")

    @property
    def tool_service(self) -> ToolExecutionService:
        return self.services.get("tool_service")

    @property
    def webhook_ingestion_service(self) -> WebhookIngestionService:
        return self.services.get("webhook_ingestion_service")

    @property
    def webhook_pipeline_service(self) -> WebhookPipelineService:
        return self.services.get("webhook_pipeline_service")

    @property
    def observability_service(self):
        return self.services.get("observability_service")

    @property
    def human_approval_service(self):
        return self.services.get("human_approval_service")

    @property
    def capability_service(self):
        return self.services.get("capability_service")


# Global application context
app_context = ApplicationContext()


# API routers
api_router = APIRouter()


@api_router.get("/health")
async def health() -> Dict[str, str]:
    """Health check endpoint."""
    return {"status": "ok"}


@api_router.get("/auth/me", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_authenticated_profile(
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
    membership_service: MembershipService = Depends(lambda: app_context.membership_service),
) -> Dict[str, Any]:
    """Return the authenticated user's authorized profile.

    Self-scoped: identity comes exclusively from the validated session or
    JWT ``sub``; no client-supplied user ID or tenant context is accepted.
    The application role is resolved server-side from the explicit X-11
    role assignments, and the role's permission matrix is returned so the
    frontend can render capability-aware UI.

    The returned permissions are INFORMATIONAL (UX hints) only. The backend
    re-checks authentication, tenant membership, and permissions on every
    protected request and remains the authorization authority.
    """
    role = authorization_service.role_for(principal.user_id)
    permissions = sorted(permission.value for permission in ROLE_PERMISSIONS.get(role, frozenset()))
    memberships = await membership_service.get_memberships_for_user(principal.user_id)

    # Fetch the full user profile for email/display_name/avatar_url.
    # Falls back gracefully if user is not in the database (JWT-only flow).
    user = None
    try:
        user = await app_context.user_service.get_user(principal.user_id)
    except NotFoundError:
        pass

    return {
        "user_id": principal.user_id,
        "email": user.email if user else None,
        "display_name": user.display_name if user else None,
        "avatar_url": user.avatar_url if user else None,
        "role": role.value if role else None,
        "permissions": permissions,
        "memberships": [
            {
                "tenant_id": membership.tenant_id,
                "role": membership.role.value,
                "created_at": membership.created_at.isoformat(),
                "updated_at": membership.updated_at.isoformat(),
            }
            for membership in memberships
        ],
    }


@api_router.post("/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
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
        # ForeignKeyViolation (user_id not in users table) surfaces here as
        # DatabaseError. Return 400 so the caller gets an actionable message
        # instead of a opaque 500.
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


@api_router.get("/platform/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get("/tenants/{tenant_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.post("/tenants/{tenant_id}/status", responses=AUTHENTICATED_ERROR_RESPONSES)
async def set_tenant_status(
    tenant_id: str,
    body: TenantStatusRequest,
    _: AuthenticatedPrincipal = Depends(require_permission(TENANT_SUSPEND)),
    tenant_service: TenantService = Depends(lambda: app_context.tenant_service),
) -> Dict[str, Any]:
    """Suspend or restore a tenant (ADR-011).

    Protected by ``tenant:suspend``, held by PLATFORM_ADMINISTRATOR
    alone. Deliberately NOT ``tenant:update``: a company administrator
    holds that for editing their own company profile, and it is checked
    globally, so reusing it would have let any company administrator
    suspend any tenant. A customer can neither suspend nor un-suspend
    themselves, nor anyone else.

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


@api_router.put("/tenants/{tenant_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.post("/users", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get("/platform/users", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get("/tenants/{tenant_id}/users", responses=AUTHENTICATED_ERROR_RESPONSES)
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
    return paginate(
        [
            {
                "id": user.id,
                "email": user.email,
                "username": user.username,
                "status": user.status,
                "created_at": user.created_at.isoformat(),
                "updated_at": user.updated_at.isoformat(),
            }
            for user in users
        ],
        total,
        params,
    )


@api_router.post("/tenants/{tenant_id}/memberships", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_membership(
    tenant_id: str,
    membership_data: MembershipCreateRequest,
    effective_tenant_id: str = Depends(require_membership_administration()),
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
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    return {
        "id": membership.id,
        "user_id": membership.user_id,
        "tenant_id": membership.tenant_id,
        "role": membership.role.value,
        "created_at": membership.created_at.isoformat(),
        "updated_at": membership.updated_at.isoformat(),
    }


@api_router.delete(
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

    return {"detail": "Membership removed"}


@api_router.get("/users/{user_id}/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.post("/tenants/{tenant_id}/skills", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get("/tenants/{tenant_id}/skills", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get("/tenants/{tenant_id}/skills/{skill_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.put("/tenants/{tenant_id}/skills/{skill_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.delete(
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


@api_router.post(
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
    then delegates to the trusted tenant context service and checks the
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

    try:
        context = await app_context.tenant_context_service.create_tenant_context(
            tenant_id=tenant_id,
            user_id=principal.user_id,
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid tenant context"
        )
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access to the requested tenant is denied",
        )

    if not authorization.has_permission(principal, AGENT_EXECUTE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    return context


@api_router.post("/agent/runs", responses=AUTHENTICATED_ERROR_RESPONSES)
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


def _knowledge_document_payload(document: KnowledgeDocument) -> Dict[str, Any]:
    """Serialize a knowledge document for API responses.

    Only sanitized content is ever returned; raw content never reaches
    persistence or a response.
    """
    return {
        "id": document.id,
        "tenant_id": document.tenant_id,
        "source": document.source.value,
        "provenance": document.provenance,
        "version": document.version,
        "status": document.status.value,
        "content": document.content,
        "external_id": document.external_id,
        "created_at": document.created_at.isoformat(),
        "updated_at": document.updated_at.isoformat(),
    }


def _get_credential_service_or_503() -> ConnectorCredentialService:
    """Resolve the credential management service or return 503.

    The credential management service requires CONNECTOR_ENCRYPTION_KEY
    to be configured. When it is absent the service is intentionally
    unavailable: ENV-only credential mode remains active for connector
    sync, but credential management API operations cannot function
    without encryption.  This dependency returns 503 instead of leaking
    an internal KeyError as 500.
    """
    try:
        service = app_context.connector_credential_service
    except KeyError:
        service = None
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Connector credential management requires CONNECTOR_ENCRYPTION_KEY to be configured"
            ),
        )
    return service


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


def _knowledge_match_response(match: KnowledgeMatch) -> Dict[str, Any]:
    """Serialize a retrieval match for API responses.

    Only sanitized content is ever returned; raw content never reaches
    persistence or a response.
    """
    return {
        "chunk_id": match.chunk_id,
        "document_id": match.document_id,
        "tenant_id": match.tenant_id,
        "content": match.content,
        "source": match.source.value,
        "provenance": match.provenance,
        "document_version": match.document_version,
        "sequence": match.sequence,
        "similarity": match.similarity,
        "dense_score": match.dense_score,
        "lexical_score": match.lexical_score,
    }


@api_router.get("/tenants/{tenant_id}/knowledge/search", responses=AUTHENTICATED_ERROR_RESPONSES)
async def search_knowledge(
    tenant_id: str,
    query: str = Query(min_length=1),
    limit: int = Query(default=5, ge=1, le=50),
    source_type: Optional[KnowledgeSource] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    retrieval_service: RetrievalService = Depends(lambda: app_context.retrieval_service),
):
    """Search sanitized knowledge chunks within a tenant (Secure RAG).

    Requires the same ``knowledge:read`` permission as document reads:
    retrieval is a read of the tenant's own knowledge, not a new
    capability. The trusted X-10 tenant context is the only tenant
    boundary; the path tenant is defensively required to match it (403
    otherwise). Chunks are never exposed across tenants, and only
    already-sanitized content is ever returned.

    The production embedding provider is a deferred decision; the current
    deterministic provider returns results that are correct for
    development and test suites but are NOT semantically meaningful.

    When ``source_type`` is provided, only documents whose source matches
    are included in the candidate set.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    if not query.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Search query cannot be empty",
        )

    try:
        matches = await retrieval_service.search(
            context, query, limit=limit, source_type=source_type
        )
    except EmbeddingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge search failed",
        )
    return [_knowledge_match_response(match) for match in matches]


def _intelligence_answer_response(answer: IntelligenceAnswer) -> Dict[str, Any]:
    """Serialize an IntelligenceAnswer for API responses.

    Only the answer text, citation references, and retrieval metadata are
    exposed. The LLM's raw prompt is never exposed, and no security
    internals (prompt construction, provider identity, error details) are
    included.
    """
    return {
        "request_id": answer.request_id,
        "tenant_id": answer.tenant_id,
        "principal_id": answer.principal_id,
        "query": answer.query,
        "answer": answer.answer,
        "citations": answer.citations,
        "retrieval_method": answer.retrieval_method.value,
        "context_used": answer.context_used,
        "tool_executions": answer.tool_executions,
    }


@api_router.post("/tenants/{tenant_id}/intelligence/query", responses=AUTHENTICATED_ERROR_RESPONSES)
async def query_unified_intelligence(
    tenant_id: str,
    body: IntelligenceQueryRequest,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    intelligence_service: UnifiedIntelligenceService = Depends(
        lambda: app_context.intelligence_service
    ),
) -> Dict[str, Any]:
    """Reason over the tenant's approved knowledge (Unified Intelligence).

    The first Unified Intelligence slice (PRD 12/26, TRD 8/10/39): a
    tenant-scoped request is authenticated, the tenant boundary comes
    from the trusted X-10 context, retrieval produces an Approved Context
    Contract (``knowledge:read`` is reused: reasoning is a read-class
    operation over the tenant's own knowledge, not a new capability), and
    the LLM provider reasons over ONLY that approved context.

    The LLM never receives raw documents, vectors, authorization state, or
    cross-tenant content. When no approved context matches, the answer is
    ``None`` (the LLM is not invoked and nothing is invented). Fail closed:
    embedding or LLM failures map to a generic 500 with no internals
    leaked.

    The request body is explicitly validated as a JSON object before any
    field access, ``query`` as a string before ``strip()``, and ``limit``
    as a non-boolean integer. Malformed inputs return 400, never 500.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    query = body.query
    limit = body.limit

    try:
        answer = await intelligence_service.answer_query(
            context,
            query,
            limit=limit,
            principal=principal,
            authorization=authorization,
            source_type=body.source_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (EmbeddingError, LlmError):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Intelligence query failed",
        )
    return _intelligence_answer_response(answer)


@api_router.post("/tenants/{tenant_id}/knowledge", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_knowledge_document(
    tenant_id: str,
    knowledge_data: KnowledgeCreateRequest,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_CREATE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Create a knowledge document for a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:create`` permission. The tenant boundary is derived from
    the trusted context, never from the request payload. The path
    ``tenant_id`` is validated for consistency against the trusted context
    but is never trusted as the security boundary. Raw content is
    sanitized by the PII Guard before persistence.

    Request body fields:

    - ``source``: required, KnowledgeSource enum value.
    - ``provenance``: required, attribution string.
    - ``content``: required, raw document content (PII-sanitized before
      persistence).
    - ``version``: optional, defaults to 1.
    - ``external_id``: optional, stable writer-supplied identifier for
      logical document identity (ADR-003). When provided, re-ingestion
      of the same ``(tenant_id, source, external_id)`` with identical
      sanitized content is idempotent; changed content bumps the version
      in-place.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    source = knowledge_data.source
    provenance = knowledge_data.provenance
    content = knowledge_data.content
    version = knowledge_data.version
    external_id = knowledge_data.external_id

    try:
        document = await knowledge_service.ingest_document(
            context=context,
            source=source,
            provenance=provenance,
            content=content,
            version=version,
            external_id=external_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except PiiGuardError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge ingestion failed",
        )
    except EmbeddingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge ingestion failed",
        )

    return _knowledge_document_payload(document)


@api_router.post("/tenants/{tenant_id}/knowledge/upload", responses=AUTHENTICATED_ERROR_RESPONSES)
async def upload_knowledge_document(
    tenant_id: str,
    request: Request,
    file: UploadFile = File(...),
    source: KnowledgeSource = Form(...),
    provenance: Optional[str] = Form(default=None),
    external_id: Optional[str] = Form(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_CREATE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Ingest a document file into the Company Brain (issue #299).

    Protected identically to ``POST /tenants/{tenant_id}/knowledge``:
    the same ``knowledge:create`` permission, the same trusted tenant
    context, the same PII sanitization and the same ingestion path. This
    endpoint only turns a file into the text that path already accepts;
    it introduces no new trust boundary.

    Accepted: plain text, Markdown, PDF and Word — and, where a
    deployment has configured OCR (ADR-014), images and scanned PDFs.
    The format is decided by the file's own bytes, never by its name or
    declared content type — both are caller input, and dispatching a
    parser on either is how a parser gets handed something it was never
    meant to read.

    The response says whether OCR was used. Text a machine guessed at and
    text a document carried retrieve and cite identically, so a caller
    that cares about provenance has to be told which one it got.

    Nothing is accepted silently. An unsupported format is refused with a
    reason naming what Arc can read (415), an oversized file is refused
    before any parser sees it (413), and a file that yields no usable
    text is refused (422) rather than stored as a document that would
    retrieve as an empty citation.

    ``provenance`` defaults to the uploaded filename, which is the
    closest thing to a human name the upload carries.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    # Content-Length is an EARLY-REJECTION FAST PATH only, exactly as in
    # _read_capped_body. It is client-controlled, so it never counts as
    # enforcement: when it is absent, non-numeric, chunked or simply
    # lying, the capped read below is the actual limit.
    content_length = request.headers.get("content-length")
    if (
        content_length is not None
        and content_length.isdigit()
        and int(content_length) > MAX_UPLOAD_BYTES
    ):
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit.",
        )

    # Bounded read. extract() still enforces the same limit, but it can
    # no longer be the first thing to notice: nothing reaches a PDF or
    # Word parser without having passed this.
    data = await _read_upload_capped(file, MAX_UPLOAD_BYTES)

    try:
        # Off the event loop. PDF and Word parsing were already blocking
        # here; OCR makes that a real problem, because recognising a
        # twenty-page scan takes seconds per page and would stall every
        # other request on this worker for the duration.
        extracted = await run_in_threadpool(
            extract_document,
            data,
            file.filename,
            app_context.ocr_provider,
            get_ocr_settings()["max_pages"],
        )
    except FileTooLargeError as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc))
    except UnsupportedFormatError as exc:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc))
    except EmptyExtractionError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    except ExtractionUnavailableError as exc:
        # The deployment cannot read this format right now, which is a
        # different answer from "Arc will never read this".
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ExtractionError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    try:
        document = await knowledge_service.ingest_document(
            context=context,
            source=source,
            provenance=(provenance or file.filename or "Uploaded document").strip(),
            content=extracted.text,
            version=1,
            external_id=external_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (PiiGuardError, EmbeddingError):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge ingestion failed",
        )

    payload = _knowledge_document_payload(document)
    # What was actually read, so a caller can tell a text-layer PDF from
    # a scan that silently contributed nothing.
    payload["extraction"] = {
        "detected_format": extracted.detected_format.value,
        "extracted_characters": extracted.char_count,
        # Machine-read text retrieves and cites exactly like a document's
        # own text layer, so the difference has to be stated here or it
        # is lost the moment the document is stored (ADR-014).
        "ocr_used": extracted.ocr_used,
        "ocr_provider": extracted.ocr_provider,
    }
    return payload


@api_router.get(
    "/tenants/{tenant_id}/knowledge/{document_id}", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def get_knowledge_document(
    tenant_id: str,
    document_id: str,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Get a knowledge document by ID within a tenant.

    Protected: requires a trusted X-10 tenant context and the
        ``knowledge:read`` permission. Cross-tenant access is denied: a member
        of tenant A can never retrieve tenant B's document, and a missing
        document is indistinguishable from an inaccessible one (404). The path
        ``tenant_id`` is validated for consistency against the trusted context.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        document = await knowledge_service.get_document(context, document_id)
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found",
        )
    return _knowledge_document_payload(document)


@api_router.put(
    "/tenants/{tenant_id}/knowledge/{document_id}", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def update_knowledge_document(
    tenant_id: str,
    document_id: str,
    knowledge_data: KnowledgeUpdateRequest,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_UPDATE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """Update a knowledge document by ID within a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:update`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context. The document is identified
    by its stable ``document_id``; ``external_id`` is not required and
    is not modified by this operation.

    Request body fields (all optional; omitted keys keep stored values):

    - ``source``: optional, KnowledgeSource enum value.
    - ``provenance``: optional, attribution string.
    - ``content``: optional, raw document content (PII-sanitized before
      persistence). Changing content increments the version and triggers
      full re-indexing. Identical sanitized content is idempotent:
      version does not increment and re-indexing is skipped.
    - ``status``: optional, KnowledgeStatus enum value (active/archived).

    Version semantics follow the existing ADR-003 re-ingestion model:
    changed content bumps version exactly once and replaces the entire
    chunk set atomically. Identical content results in no version bump
    and no unnecessary re-indexing.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        document = await knowledge_service.update_document(
            context=context,
            document_id=document_id,
            source=knowledge_data.source,
            provenance=knowledge_data.provenance,
            content=knowledge_data.content,
            status=knowledge_data.status,
        )
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except PiiGuardError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge update failed",
        )
    except EmbeddingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Knowledge update failed",
        )

    return _knowledge_document_payload(document)


@api_router.delete(
    "/tenants/{tenant_id}/knowledge/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_knowledge_document(
    tenant_id: str,
    document_id: str,
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_DELETE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> None:
    """Delete a knowledge document within a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:delete`` permission.  The path ``tenant_id`` is validated
    for consistency against the trusted context.  Dependent knowledge
    chunks are removed by the database ON DELETE CASCADE.  A missing
    document returns 404; the response is indistinguishable from a
    cross-tenant access denial.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        await knowledge_service.delete_document(context, document_id)
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found",
        )


@api_router.get("/tenants/{tenant_id}/knowledge", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_knowledge_documents(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(KNOWLEDGE_READ)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
) -> Dict[str, Any]:
    """List knowledge documents for a tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``knowledge:read`` permission. Only the caller's own tenant documents
    are returned. The path ``tenant_id`` is validated for consistency
    against the trusted context.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    documents, total = await knowledge_service.list_documents_paginated(
        context, params.limit, params.offset
    )
    return paginate([_knowledge_document_payload(d) for d in documents], total, params)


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


@api_router.get("/tenants/{tenant_id}/tools", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.post(
    "/tenants/{tenant_id}/tools/{name}/execute", responses=AUTHENTICATED_ERROR_RESPONSES
)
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


def _connector_payload(config) -> Dict[str, Any]:
    """Serialize a ConnectorConfig without exposing any credential material."""
    return {
        "id": config.id,
        "tenant_id": config.tenant_id,
        "provider": config.provider.value,
        "name": config.name,
        "target": config.target,
        "status": config.status.value,
        "created_at": config.created_at.isoformat(),
        "updated_at": config.updated_at.isoformat(),
    }


@api_router.get("/tenants/{tenant_id}/connectors", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_connectors(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_READ)),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
) -> Dict[str, Any]:
    """List the caller's tenant connector configurations.

    Protected: requires a trusted X-10 tenant context and the
    ``connector:read`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context (403 on mismatch); the trusted
    context remains authoritative for ownership. No credential material is
    ever returned.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    connectors, total = await connector_service.list_connectors_paginated(
        context, params.limit, params.offset
    )
    return paginate([_connector_payload(connector) for connector in connectors], total, params)


@api_router.post("/tenants/{tenant_id}/connectors", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_connector(
    connector_data: ConnectorCreateRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_CREATE)),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
) -> Dict[str, Any]:
    """Create a connector configuration for the trusted tenant.

    Protected: requires a trusted X-10 tenant context and the
    ``connector:create`` permission. The provider must be one of the
    code-defined approved providers (GitHub, Slack, Linear per ADR-002).
    The path ``tenant_id`` is validated for consistency against the trusted
    context (403 on mismatch). Credentials are never accepted or returned.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        created = await connector_service.create_connector(
            context, connector_data.provider, connector_data.name, connector_data.target
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Connector already exists",
        )
    return _connector_payload(created)


@api_router.post(
    "/tenants/{tenant_id}/connectors/{connector_id}/sync", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def sync_connector(
    connector_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_SYNC)),
    connector_sync_service: ConnectorSyncService = Depends(
        lambda: app_context.connector_sync_service
    ),
) -> Dict[str, Any]:
    """Synchronize one tenant-owned connector into Company Brain.

    Protected: requires a trusted X-10 tenant context and the
    ``connector:sync`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context (403 on mismatch). Fetching
    uses code-defined provider endpoints only; external data passes
    through the PII guard before ingestion. Failures are controlled and
    generic: no provider details, credentials, or internal information are
    exposed, and every attempt produces a tenant-scoped audit record.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        result = await connector_sync_service.sync(context, connector_id)
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Connector not found",
        )
    except ConnectorSyncError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Connector synchronization failed",
        )

    return {
        "connector_id": result.connector_id,
        "provider": result.provider.value,
        "status": "success",
        "items_fetched": result.items_fetched,
        "items": [
            {"source_id": item.source_id, "title": item.title, "url": item.url}
            for item in result.items
        ],
    }


# ---------------------------------------------------------------------------
# Connector credential management (V2-ADR-015, TRD 20, Issue #137)
# ---------------------------------------------------------------------------


def _credential_scope(value: str) -> CredentialScope:
    """Resolve the ``scope`` query parameter, or 400 (ADR-013).

    Defaults to ``read`` at every call site, so an administrator who does
    not know about act credentials keeps managing exactly the credential
    they used to manage. An act credential is only ever touched by a
    request that names it.
    """
    try:
        return CredentialScope(value)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="scope must be 'read' or 'act'",
        )


@api_router.get(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def get_credential_metadata(
    tenant_id: str,
    provider: str,
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> Dict[str, Any]:
    """Return safe metadata for a connector credential (never the secret).

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. Returns only provider, scope, key_version, and
    timestamps. ``scope`` selects the read credential (default) or the
    act credential (ADR-013); they are separate credentials and this
    never conflates them.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    metadata = await credential_service.get_credential_metadata(
        context, provider_enum, _credential_scope(scope)
    )
    if metadata is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Credential not found",
        )
    return metadata


@api_router.post(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def create_credential(
    tenant_id: str,
    provider: str,
    body: Dict[str, Any],
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> Dict[str, Any]:
    """Create a connector credential for the trusted tenant.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. The credential is encrypted at rest; the response
    contains only safe metadata.

    ``scope=act`` stores the credential Arc uses to ACT on the outside
    world (ADR-013). It is a separate row from the read credential and
    creating one never replaces the other -- at Slack, for example, the
    act token carries ``chat:write`` and the read token does not.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    credential_value = body.get("credential")
    if (
        not isinstance(credential_value, str)
        or not credential_value
        or not credential_value.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="credential must be a non-empty string",
        )
    if len(credential_value) > MAX_CREDENTIAL_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Credential exceeds maximum length",
        )

    try:
        result = await credential_service.create_credential(
            context, provider_enum, credential_value, _credential_scope(scope)
        )
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    return result


@api_router.put(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def rotate_credential(
    tenant_id: str,
    provider: str,
    body: Dict[str, Any],
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> Dict[str, Any]:
    """Rotate a connector credential for the trusted tenant.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. The old credential is replaced; the response
    contains only safe metadata.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    credential_value = body.get("credential")
    if (
        not isinstance(credential_value, str)
        or not credential_value
        or not credential_value.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="credential must be a non-empty string",
        )
    if len(credential_value) > MAX_CREDENTIAL_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Credential exceeds maximum length",
        )

    try:
        result = await credential_service.rotate_credential(
            context, provider_enum, credential_value, _credential_scope(scope)
        )
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )

    return result


@api_router.delete(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_credential(
    tenant_id: str,
    provider: str,
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> None:
    """Delete a connector credential for the trusted tenant.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. An audit event is recorded.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    try:
        await credential_service.delete_credential(context, provider_enum, _credential_scope(scope))
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )


@api_router.get(
    "/tenants/{tenant_id}/connectors/credentials/{provider}/audit",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def list_credential_audit(
    tenant_id: str,
    provider: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> Dict[str, Any]:
    """List credential audit records for a tenant/provider.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. Audit records contain only safe metadata.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    params = PaginationParams.from_query(limit, offset)
    records, total = await credential_service.list_audit_paginated(
        context, params.limit, params.offset, provider_enum
    )
    return paginate(
        [
            {
                "id": record.id,
                "tenant_id": record.tenant_id,
                "provider": record.provider,
                "operation": record.operation,
                "actor_user_id": record.actor_user_id,
                "key_version": record.key_version,
                "created_at": record.created_at.isoformat(),
            }
            for record in records
        ],
        total,
        params,
    )


def _webhook_event_payload(event: WebhookEvent, duplicate: bool) -> Dict[str, Any]:
    """Serialize a WebhookEvent without exposing any payload content."""
    return {
        "id": event.id,
        "tenant_id": event.tenant_id,
        "endpoint_id": event.endpoint_id,
        "event_id": event.event_id,
        "event_type": event.event_type,
        "status": event.status.value,
        "payload_size_bytes": event.payload_size_bytes,
        "created_at": event.created_at.isoformat(),
        "duplicate": duplicate,
        "error_kind": event.error_kind,
        "retry_count": event.retry_count,
        "max_retries": event.max_retries,
        "next_retry_at": event.next_retry_at.isoformat() if event.next_retry_at else None,
        "processed_at": event.processed_at.isoformat() if event.processed_at else None,
    }


# Read granularity for capped uploads. Small enough that an oversized
# file is refused one chunk past the cap, large enough that a legitimate
# 20MB document is not thousands of awaits.
_UPLOAD_CHUNK_BYTES = 64 * 1024


async def _read_upload_capped(file: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded file under a hard cumulative byte cap.

    Mirrors ``_read_capped_body`` below, for multipart uploads. The
    previous ``await file.read()`` pulled the WHOLE upload into memory
    before ``extract`` checked its size, so the limit was enforced only
    after the cost it exists to avoid had already been paid.

    Reads incrementally and stops as soon as cumulative size exceeds the
    cap, so at most ``max_bytes`` plus one chunk is ever held, and no
    parser runs on an oversized file.

    A client-side ``accept`` attribute or file-picker restriction is not
    a boundary of any kind. This is.
    """
    buffer = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File is larger than the {max_bytes // (1024 * 1024)}MB limit.",
            )
    return bytes(buffer)


async def _read_capped_body(request: Request, max_bytes: int) -> bytes:
    """Read a request body under a hard cumulative byte cap.

    Production-readiness hardening for webhook ingestion (Bala's approved
    PR #34 review follow-up): the previous ``await request.body()`` buffered
    the complete UNAUTHENTICATED body in memory before any size check.

    Behavior:
    - Content-Length is an EARLY-REJECTION FAST PATH only. It is
      client-controlled, so it never counts as enforcement; when it is
      absent, non-numeric, chunked, or lying, the streaming cap below is
      the actual limit.
    - Otherwise the body is consumed incrementally via ``request.stream()``
      and the read STOPS as soon as cumulative size exceeds ``max_bytes``.
      The remaining stream is intentionally NOT drained (draining would
      defeat the protection). On Uvicorn this is safe by construction:
      socket reads are paused at the protocol's own 64 KB high-water mark,
      and a response returned with an unconsumed body closes the
      connection instead of reusing it.
    - Bodies up to and including the cap are returned EXACTLY as received
      so HMAC verification keeps operating over the precise raw bytes.
    """
    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Webhook body cannot exceed {max_bytes} bytes",
        )

    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Webhook body cannot exceed {max_bytes} bytes",
            )
    return bytes(buffer)


@api_router.post(
    "/webhooks/{endpoint_id}/events",
    responses={401: AUTHENTICATED_ERROR_RESPONSES[401]},
)
async def ingest_webhook_event(
    endpoint_id: str,
    request: Request,
    webhook_ingestion_service: WebhookIngestionService = Depends(
        lambda: app_context.webhook_ingestion_service
    ),
    webhook_pipeline_service: WebhookPipelineService = Depends(
        lambda: app_context.webhook_pipeline_service
    ),
) -> Dict[str, Any]:
    """Receive one inbound webhook delivery and automatically dispatch
    to the downstream Skill pipeline (Issue #138, V2-ADR-017, PRD 17).

    NOT RBAC-gated by design (ADR-001 webhook security boundary):
    external senders hold no Arc identity. Authentication is per-endpoint
    HMAC-SHA256 over ``{timestamp}.{raw_body}`` with the signing secret
    and tenant binding provisioned exclusively through environment
    configuration; request input can never select a tenant.

    All authentication failures are UNIFORM 401s so senders cannot
    enumerate valid endpoints. Duplicate deliveries are idempotent:
    they return the original record with ``duplicate=true`` instead of
    creating a second row. Raw payloads are never persisted or returned.

    After successful ingestion, the event is automatically dispatched
    through the configured Skill pipeline (WebhookPipelineService).
    On success the event transitions to ``processed``. On pipeline
    failure the event transitions to ``failed`` (or remains ``processing``
    if the failure-status write itself fails). The response body
    reflects the actual persisted state. The ingestion HTTP status
    remains 200 to reflect the actual persisted state.
    """
    body = await _read_capped_body(request, MAX_BODY_BYTES)
    timestamp_header = request.headers.get("X-Arc-Timestamp", "")
    signature_header = request.headers.get("X-Arc-Signature", "")

    try:
        result = await webhook_ingestion_service.ingest(
            endpoint_id, timestamp_header, signature_header, body
        )
    except WebhookAuthenticationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook authentication failed",
        )
    except WebhookValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except WebhookIngestionError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook ingestion failed",
        )

    # Automatic dispatch (Issue #138, V2-ADR-017): route non-duplicate
    # events through the Skill pipeline immediately after ingestion.
    # Duplicate deliveries are already recorded; pipeline processing
    # is NOT re-triggered to avoid duplicate downstream execution.
    #
    # After process() completes (success or failure), the event's actual
    # DB state is re-read so the response body is accurate. Three paths:
    #   A) claim_for_processing fails → event remains received
    #   B) claim succeeds, downstream fails → event transitions to failed
    #   C) claim succeeds, mark_failed fails → event stuck in processing
    event_to_return = result.event
    if not result.duplicate:
        try:
            await webhook_pipeline_service.process(result.event.tenant_id, result.event.event_id)
        except Exception:
            logger.warning(
                "Webhook auto-dispatch failed for event '%s' in tenant '%s'",
                result.event.event_id,
                result.event.tenant_id,
                extra={
                    "endpoint_id": endpoint_id,
                    "event_id": result.event.event_id,
                    "tenant_id": result.event.tenant_id,
                },
                exc_info=True,
            )
        # Re-read the actual persisted state regardless of success or failure.
        # process() may have transitioned the event to processed/failed/processing.
        try:
            event_to_return = await webhook_ingestion_service.get_event_by_id(
                result.event.event_id, result.event.tenant_id
            )
        except NotFoundError:
            pass

    return _webhook_event_payload(event_to_return, result.duplicate)


@api_router.get("/tenants/{tenant_id}/webhooks/events", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_webhook_events(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(WEBHOOK_READ)),
    webhook_ingestion_service: WebhookIngestionService = Depends(
        lambda: app_context.webhook_ingestion_service
    ),
) -> Dict[str, Any]:
    """List the caller's tenant webhook event records.

    Protected: requires a trusted X-10 tenant context and the
    ``webhook:read`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context (403 on mismatch). Only safe
    envelope metadata is returned; payload content was never stored.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    events, total = await webhook_ingestion_service.list_events_paginated(
        context, params.limit, params.offset
    )
    return paginate([_webhook_event_payload(event, False) for event in events], total, params)


@api_router.post("/tenants/{tenant_id}/webhooks/process", responses=AUTHENTICATED_ERROR_RESPONSES)
async def process_webhook_event(
    tenant_id: str,
    event_id: str = Query(..., description="Sender-supplied event identifier"),
    context: TenantContext = Depends(require_tenant_permission(WEBHOOK_PROCESS)),
    webhook_pipeline_service: WebhookPipelineService = Depends(
        lambda: app_context.webhook_pipeline_service
    ),
) -> Dict[str, Any]:
    """Process a received webhook event through the downstream pipeline.

    Protected: requires a trusted X-10 tenant context and the
    ``webhook:process`` permission. The path ``tenant_id`` is validated
    for consistency against the trusted context (403 on mismatch).

    Atomically claims the event (received -> processing), resolves the
    configured downstream Skill action, and executes it through the
    existing SkillExecutionService. On success the event transitions
    to ``processed``; on failure it transitions to ``failed``,
    ``retrying`` or ``dead_letter`` with a safe error category. At most
    one caller can claim a given event. Calling this for a
    ``dead_letter`` event replays it with a fresh retry budget.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        result = await webhook_pipeline_service.process(
            tenant_id, event_id, replay_dead_letter=True
        )
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Webhook event not found or not in 'received' status",
        )
    except WebhookProcessingError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook processing failed",
        )

    return result


@api_router.get(
    "/tenants/{tenant_id}/observability/usage-summary", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def get_tenant_usage_summary(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=168),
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


@api_router.get(
    "/tenants/{tenant_id}/observability/llm-usage", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def get_llm_usage(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=168),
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


@api_router.get(
    "/tenants/{tenant_id}/observability/llm-usage/records", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def get_llm_usage_records(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=168),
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


@api_router.get("/platform/observability/summary", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_platform_observability_summary(
    hours: int = Query(default=24, ge=1, le=168),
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


@api_router.get("/platform/observability/tenants", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_platform_observability_by_tenant(
    hours: int = Query(default=24, ge=1, le=168),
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


@api_router.get("/observability/health", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get(
    "/tenants/{tenant_id}/observability/agent-runs", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def list_agent_run_traces(
    tenant_id: str,
    hours: int = Query(default=24, ge=1, le=168),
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


@api_router.get(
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
    }


@api_router.get("/tenants/{tenant_id}/approvals", responses=AUTHENTICATED_ERROR_RESPONSES)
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


@api_router.get(
    "/tenants/{tenant_id}/approvals/{approval_id}", responses=AUTHENTICATED_ERROR_RESPONSES
)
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


@api_router.post(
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


@api_router.post(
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
    """Resume a Skill execution after human approval.

    Accepts the ``approval_id`` returned by a previous execute/resume
    call, along with the original ``tool_calls`` and the
    ``resume_from_step`` index. The approval is atomically consumed by
    ToolExecutionService before the gated tool handler runs. Steps before
    ``resume_from_step`` are preserved from ``previous_steps`` without
    re-execution.

    Requires ``skill:execute`` and a trusted X-10 tenant context.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    approval_id = body.approval_id
    tool_calls = body.tool_calls
    resume_from_step = body.resume_from_step
    skill_inputs = body.skill_inputs

    previous_steps = [
        SkillExecutionStepOutcome(
            sequence=step.sequence,
            tool_name=step.tool_name,
            status=step.status,
            tool_version=step.tool_version,
            output=step.output,
            error_kind=step.error_kind,
        )
        for step in body.previous_steps
    ]

    try:
        result = await execution_service.execute(
            context,
            principal,
            skill_id,
            tool_calls,
            body.satisfied_preconditions,
            authorization,
            skill_inputs=skill_inputs,
            approval_id=approval_id,
            resume_from_step=resume_from_step,
            previous_steps=previous_steps,
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return _skill_execution_response(result)


@api_router.post("/agent/runs/resume", responses=AUTHENTICATED_ERROR_RESPONSES)
async def resume_agent_execution(
    body: AgentResumeRequest,
    context: TenantContext = Depends(_require_tenant_permission_from_body),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization: AuthorizationService = Depends(get_authorization_service),
    execution_service: SkillExecutionService = Depends(lambda: app_context.skill_execution_service),
) -> Dict[str, Any]:
    """Resume an Agent execution after human approval.

    Accepts the ``approval_id`` returned by a previous agent run, along
    with the ``skill_id``, ``tool_calls``, and ``resume_from_step`` from
    the original decision. The approval is atomically consumed before the
    gated tool handler runs. The LLM decision step is skipped: the
    original decision is replayed with the approval context.

    Requires ``agent:execute`` and a trusted X-10 tenant context.
    """
    approval_id = body.approval_id
    skill_id = body.skill_id
    tool_calls = body.tool_calls
    resume_from_step = body.resume_from_step
    skill_inputs = body.skill_inputs

    previous_steps = [
        SkillExecutionStepOutcome(
            sequence=step.sequence,
            tool_name=step.tool_name,
            status=step.status,
            tool_version=step.tool_version,
            output=step.output,
            error_kind=step.error_kind,
        )
        for step in body.previous_steps
    ]

    try:
        result = await execution_service.execute(
            context,
            principal,
            skill_id,
            tool_calls,
            body.satisfied_preconditions,
            authorization,
            skill_inputs=skill_inputs,
            approval_id=approval_id,
            resume_from_step=resume_from_step,
            previous_steps=previous_steps,
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return _skill_execution_response(result)


# ---------------------------------------------------------------------------
# Platform Capability management API (Issue #144, V2-ADR-004)
# ---------------------------------------------------------------------------


@api_router.get("/platform/capabilities")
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


@api_router.get("/platform/capabilities/{capability_id}")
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


@api_router.put("/platform/capabilities/{capability_id}")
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


@api_router.get("/tenants/{tenant_id}/capabilities")
async def list_tenant_capabilities(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    authorization_service: AuthorizationService = Depends(get_authorization_service),
) -> List[Dict[str, Any]]:
    _require_platform_admin(principal, authorization_service)
    svc = app_context.capability_service
    return await svc.list_tenant(tenant_id)


@api_router.get("/tenants/{tenant_id}/capabilities/{capability_id}")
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


@api_router.put("/tenants/{tenant_id}/capabilities/{capability_id}")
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
