"""AI Tools foundation: platform-owned registry and controlled execution.

This module implements the AI Tools slice of the approved architecture
(ADR-001):

- The tool catalog is a **platform-owned, code-defined whitelist**. Tenants
  cannot register tools, upload executable code, or define executable
  handlers. The registry exposes no runtime registration or mutation
  API: the approved catalog is closed by construction. Tenants gain
  tenant-scoped access to the platform-owned AI Tool catalog exclusively
  through the existing authorization model (``tool:read``,
  ``tool:execute``, and each tool's declared required permissions).
- Execution follows: selection -> authorization (``tool:execute``
  AND every permission declared by the tool, enforced fail-closed inside
  this service using the existing permission machinery) -> tool policy
  check -> input validation -> execution -> result handling ->
  execution/audit record. Every controlled attempt produces an observable
  tenant-scoped record, including controlled failures and
  authorization denials.
- There is no path for arbitrary Python/OS/shell/database/network
  execution: handlers are plain whitelisted functions, inputs are
  validated against the tool's declared schema before any handler runs,
  and unknown tool names fail closed without any dynamic lookup.
- The design remains framework/tool agnostic (ADR-001): no
  third-party AI-agent/tool framework is introduced. Input/output
  validation reuses the project's existing pydantic/FastAPI schema
  pattern; the catalog exposes declarative JSON Schemas.

The security boundary intentionally does NOT trust the caller: the
tenant boundary comes exclusively from the trusted ``TenantContext``,
and per-tool authorization is enforced fail-closed inside the service
using the application's existing ``AuthorizationService`` before any
handler can run.

Audit ownership boundary:

- Central authentication/RBAC failure (401/403 raised by the FastAPI
  security dependencies before this service runs, for example a caller
  without ``tool:execute``) is owned by the central security boundary:
  ``ToolExecutionService`` is NOT invoked and no
  ``tool_execution_records`` row is written, because there is no
  controlled tool attempt to attribute.
- Per-tool authorization failure (the caller holds ``tool:execute`` but
  lacks a permission declared by the tool) is owned by this service:
  the attempt is refused fail-closed inside ``execute_tool`` and the
  denial is recorded with ``authorization_outcome=DENIED``.
"""

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Pattern,
    Tuple,
)

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from arc.domain.models import (
    ConnectorProvider,
    TenantContext,
    ToolAuthorizationOutcome,
    ToolExecutionRecord,
    ToolExecutionStatus,
    ToolRiskLevel,
)
from arc.security.authorization import (
    AGENT_EXECUTE,
    CONNECTOR_ACT,
    TOOL_EXECUTE,
    AuthorizationService,
)
from arc.security.models import AuthenticatedPrincipal, Permission

# Import approval errors so execute_tool callers can catch them.
from arc.services.approvals import (  # noqa: F401 -- re-exported for callers
    ApprovalBindingError,
    ApprovalConsumedError,
    ApprovalError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalSelfDecisionError,
    ApprovalStateError,
)
from arc.services.pii import PiiGuardError, PiiGuardService

# ---------------------------------------------------------------------------
# Controlled failure types
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


class ToolError(Exception):
    """Base error for controlled AI Tool failures."""


class ToolNotFoundError(ToolError):
    """Raised when the requested tool is not in the platform-approved catalog."""


class ToolValidationError(ToolError):
    """Raised when tool input fails validation; the handler is never invoked."""


class ToolDeniedError(ToolError):
    """Raised when the attempt is denied by authorization or policy.

    Denial is fail-closed and happens before any handler can run:
    insufficient or invalid permission metadata, missing required
    permissions, or an execution policy that forbids direct execution.

    When the denial is due to a REQUIRE_HUMAN_APPROVAL policy, the
    ``approval_id`` attribute carries the ID of the newly created pending
    approval request. Callers (e.g. SkillExecutionService) can use this
    to propagate the approval context upward.
    """

    def __init__(self, tool_name: str, *, approval_id: Optional[str] = None):
        super().__init__(tool_name)
        self.approval_id = approval_id


class ToolExecutionError(ToolError):
    """Raised when a platform-approved handler fails during execution."""


# ---------------------------------------------------------------------------
# Registry primitives
# ---------------------------------------------------------------------------


class ToolExecutionPolicyMode(str, Enum):
    """Execution policy of an approved tool.

    The policy explicitly represents three states so that a high-risk
    tool can never silently bypass the approval policy:

    - ``ALLOW``: an authorized caller may execute the tool directly.
    - ``DENY``: direct execution is refused (fail closed).
    - ``REQUIRE_HUMAN_APPROVAL``: execution is refused until a human
      approval gate exists; the Human Intervention capability is NOT
      implemented in this slice, so this mode always fails closed with
      a controlled denial instead of executing.
    """

    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_HUMAN_APPROVAL = "require_human_approval"


@dataclass(frozen=True)
class ToolExecutionPolicy:
    """Policy that constrains how an approved tool may be executed.

    ``mode`` gates execution by any authorized caller. High-risk tools
    (``ToolRiskLevel.HIGH``) must declare ``REQUIRE_HUMAN_APPROVAL`` or
    ``DENY``: the catalog build rejects a high-risk tool with ``ALLOW``
    so the approval policy can never be silently bypassed. The
    human-approval gate itself is part of the Human Intervention
    capability and is not implemented here; until it exists, that mode
    fails closed.
    """

    mode: ToolExecutionPolicyMode = ToolExecutionPolicyMode.ALLOW


@dataclass(frozen=True)
class ToolAuditPolicy:
    """Policy that constrains what an approved tool records.

    Only safe, sanitized summaries are ever persisted: never secrets,
    credentials, raw sensitive payloads, or internal stack traces.
    """

    record_summary_only: bool = True


@dataclass(frozen=True)
class ToolInvocation:
    """What an action handler is allowed to know (ADR-013).

    Pure in-process tools take ``(input_data, tenant_id)`` and need
    nothing else. A tool that acts on the outside world needs a way to
    reach the external-action boundary, and this is that way -- not a
    module-level import, so a handler cannot acquire the capability by
    reaching for it, and a registry built without the service simply
    cannot execute an action tool.

    It carries the trusted tenant CONTEXT -- the X-10 type, not a bare
    string, so the tenant a handler acts for cannot have come from
    anywhere but the established boundary. It does NOT carry the
    principal, the authorization service, or any credential: a handler
    never decides whether it is allowed to run, and never sees a secret.
    """

    context: TenantContext
    external_actions: Any


@dataclass(frozen=True)
class ToolDefinition:
    """Declarative definition of one platform-approved AI Tool.

    Every approved tool declares its purpose, version, input/output
    schemas, required permissions, risk level, execution policy, audit
    policy, and a whitelisted in-process handler. The schema metadata is
    exposed as framework-agnostic JSON Schemas; the handler is a plain
    platform-owned function and is never exposed.

    A tool declares EITHER a synchronous ``handler`` (pure, in-process,
    deterministic) OR an asynchronous ``action_handler`` (ADR-013: it may
    reach the outside world through ``ExternalActionService`` and nothing
    else). Never both, and never neither.

    The definition fails closed at construction:

    - ``required_permissions`` must be a non-empty set of ``Permission``
      objects (missing, empty, or invalid metadata is rejected);
    - a high-risk tool must declare ``REQUIRE_HUMAN_APPROVAL`` or ``DENY``
      as its execution policy, never ``ALLOW``;
    - an action tool must be HIGH risk. Anything that leaves the tenant
      boundary is gated by human approval until there is evidence to
      relax it, and making that a construction-time rule means a future
      action tool cannot be added at ``low`` risk by oversight.
    """

    name: str
    version: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    required_permissions: FrozenSet[Permission]
    risk_level: ToolRiskLevel
    execution_policy: ToolExecutionPolicy
    audit_policy: ToolAuditPolicy
    handler: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None
    action_handler: Optional[
        Callable[[Dict[str, Any], ToolInvocation], Awaitable[Dict[str, Any]]]
    ] = None

    @property
    def is_external_action(self) -> bool:
        """Whether executing this tool can affect something outside Arc."""
        return self.action_handler is not None

    def __post_init__(self):
        if not self.name:
            raise ValueError("Tool name cannot be empty")
        if not self.version:
            raise ValueError("Tool version cannot be empty")
        if (self.handler is None) == (self.action_handler is None):
            raise ValueError(
                f"Tool {self.name!r} must declare exactly one of handler or action_handler"
            )
        if self.action_handler is not None and self.risk_level != ToolRiskLevel.HIGH:
            raise ValueError(
                f"Tool {self.name!r} performs an external action and must be high-risk"
            )
        if not self.required_permissions:
            raise ValueError(f"Tool {self.name!r} must declare at least one required permission")
        if not all(isinstance(p, Permission) for p in self.required_permissions):
            raise ValueError(
                f"Tool {self.name!r} declares invalid permission metadata "
                "(all required_permissions entries must be Permission objects)"
            )
        if (
            self.risk_level == ToolRiskLevel.HIGH
            and self.execution_policy.mode == ToolExecutionPolicyMode.ALLOW
        ):
            raise ValueError(
                f"Tool {self.name!r} is high-risk and must not be directly "
                "executable without a human approval gate"
            )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """JSON Schema describing the tool's accepted input."""
        return self.input_model.model_json_schema()

    @property
    def output_schema(self) -> Dict[str, Any]:
        """JSON Schema describing the tool's output."""
        return self.output_model.model_json_schema()


class ToolRegistry:
    """Platform-owned, closed whitelist of approved AI Tools.

    The registry is built once from the code-defined catalog and exposes
    only read operations. There is no registration or mutation API: a
    tool is executable if and only if it is part of this static whitelist.
    """

    def __init__(self, tools: Optional[Mapping[str, ToolDefinition]] = None):
        self._tools: Dict[str, ToolDefinition] = dict(tools) if tools else {}

    def get(self, name: str) -> Optional[ToolDefinition]:
        """Return the approved tool definition for ``name``, or None."""
        return self._tools.get(name)

    def list(self) -> List[ToolDefinition]:
        """Return the approved tool definitions in catalog order."""
        return list(self._tools.values())


# ---------------------------------------------------------------------------
# Summary sanitization: safe execution records
# ---------------------------------------------------------------------------


_SENSITIVE_KEYS: FrozenSet[str] = frozenset(
    {
        "password",
        "passwd",
        "token",
        "secret",
        "api_key",
        "apikey",
        "access_key",
        "access_token",
        "refresh_token",
        "private_key",
        "client_secret",
        "authorization",
        "credential",
        "credentials",
    }
)


# Sensitive value patterns that should be redacted even in free-form strings.
# These cover common secret formats: JWTs, API keys, tokens, passwords, etc.
# The pattern is intentionally conservative: if a value matches, it is
# considered sensitive and replaced with [REDACTED].
_SENSITIVE_VALUE_PATTERNS: Tuple[Pattern[str], ...] = (
    re.compile(r"sk[-_][a-zA-Z0-9\-_]{20,}"),  # API keys (sk-...)
    re.compile(r"eyJ[a-zA-Z0-9_-]{10,}(?:\.[a-zA-Z0-9_-]+){2,}"),  # JWTs (3+ segments, 10+ first)
    re.compile(r"Bearer\s+[A-Za-z0-9\-_]{20,}"),  # Bearer tokens
    re.compile(r"SUPER_SECRET[-\w]*"),  # Test sentinel (with suffix)
    re.compile(r"(?i)password\s*[:=]\s*\S+"),  # password=...
    re.compile(r"(?i)token\s*[:=]\s*\S+"),  # token=...
    re.compile(r"(?i)secret\s*[:=]\s*\S+"),  # secret=...
    re.compile(r"(?i)api[_-]?key\s*[:=]\s*\S+"),  # api_key=...
    re.compile(r"(?i)authorization\s*[:=]\s*\S+"),  # authorization=...
)


def _redact_string(value: str) -> str:
    """Redact sensitive patterns within a free-form string.

    Any substring matching a sensitive value pattern is replaced with
    [REDACTED]. This ensures free-form text containing secrets does not
    reach audit records.
    """
    result = value
    for pattern in _SENSITIVE_VALUE_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def redact(value: Any) -> Any:
    """Replace sensitive values with a safe marker.

    Data minimization for execution records:

    - Values under sensitive keys (``password``, ``token``, ``api_key``,
      ``secret``, ``access_token``, ``client_secret``, ``authorization``,
      etc.) are replaced with ``[REDACTED]``. Key matching is
      case-insensitive and applied at every nesting depth (objects,
      arrays, and deeply nested structures).

    - Free-form string values are also scanned for sensitive patterns
      (API keys, JWTs, Bearer tokens, passwords, etc.). Any matching
      substring is replaced with ``[REDACTED]``.

    The resulting structure is safe to persist: no secrets, credentials,
    raw sensitive payloads, or implementation details reach the audit log.
    """
    if isinstance(value, dict):
        return {
            key: (
                "[REDACTED]"
                if isinstance(key, str) and key.lower() in _SENSITIVE_KEYS
                else redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


def _summarize(value: Any, max_length: int = 512) -> str:
    """Return a safe, truncated summary of a value for an execution record.

    Values are redacted (sensitive keys, at any nesting depth),
    JSON-encoded, and truncated so records never contain raw sensitive
    payloads, secrets, or implementation details.

    If the redacted value cannot be JSON-encoded (for example a
    self-referential structure or a dict with non-string keys), the
    fallback is a fixed safe classification marker instead of a raw
    ``str()``: ``str()`` of an unserializable structure can contain
    sensitive values and would bypass the keyed redaction policy.
    """
    try:
        encoded = json.dumps(redact(value), sort_keys=True, default=str, ensure_ascii=True)
    except (TypeError, ValueError, RecursionError):
        encoded = f"[unserializable {type(value).__name__} payload redacted]"
    return encoded[:max_length]


# ---------------------------------------------------------------------------
# Platform-approved catalog
# ---------------------------------------------------------------------------


class ServiceHealthInput(BaseModel):
    """Input for ``check_service_health``: no parameters are accepted."""

    model_config = ConfigDict(extra="forbid")


class ServiceHealthEntry(BaseModel):
    """Simulated health of one Arc internal service."""

    name: str
    status: str


class ServiceHealthOutput(BaseModel):
    """Output of ``check_service_health``.

    ``tenant_id`` is echoed from the trusted tenant context, never from
    caller input.
    """

    tenant_id: str
    services: List[ServiceHealthEntry]


# Controlled/simulated implementation: the health
# monitoring subsystem is a separate Person C slice; this tool returns a
# deterministic synthetic health snapshot for Arc's simulated services.
_SIMULATED_SERVICES: Tuple[Tuple[str, str], ...] = (
    ("api-gateway", "healthy"),
    ("knowledge-service", "healthy"),
    ("webhook-service", "healthy"),
)


def _check_service_health_handler(input_data: Dict[str, Any], tenant_id: str) -> Dict[str, Any]:
    """Platform-approved handler for ``check_service_health``.

    Deterministic and tenant-scoped: the result is derived only from the
    trusted tenant context and fixed synthetic service state.
    """
    return {
        "tenant_id": tenant_id,
        "services": [{"name": name, "status": status} for name, status in _SIMULATED_SERVICES],
    }


# ---------------------------------------------------------------------------
# High-risk tool that exercises the HumanApproval gate (Issue #213,
# V2-ADR-011). The handler is deterministic and safe for tests: it performs
# no real-world mutation and returns a synthetic grant record. Risk is HIGH
# so the approval policy can be exercised without a genuinely dangerous
# operation.
# ---------------------------------------------------------------------------


class GrantTemporaryAccessInput(BaseModel):
    """Input for ``grant_temporary_access``: justification is required."""

    justification: str

    model_config = ConfigDict(extra="forbid")


class GrantTemporaryAccessOutput(BaseModel):
    """Output of ``grant_temporary_access``."""

    tenant_id: str
    justification: str
    granted: bool


def _grant_temporary_access_handler(input_data: Dict[str, Any], tenant_id: str) -> Dict[str, Any]:
    """Deterministic handler for ``grant_temporary_access``.

    No external mutation; the result is derived only from the trusted
    tenant context and the validated justification.
    """
    return {
        "tenant_id": tenant_id,
        "justification": input_data["justification"],
        "granted": True,
    }


GRANT_TEMPORARY_ACCESS_TOOL = ToolDefinition(
    name="grant_temporary_access",
    version="1",
    description=(
        "Grant temporary elevated access for the trusted tenant. "
        "Classified HIGH risk and gated by human approval (V2-ADR-011)."
    ),
    input_model=GrantTemporaryAccessInput,
    output_model=GrantTemporaryAccessOutput,
    required_permissions=frozenset({TOOL_EXECUTE}),
    risk_level=ToolRiskLevel.HIGH,
    execution_policy=ToolExecutionPolicy(mode=ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL),
    audit_policy=ToolAuditPolicy(record_summary_only=True),
    handler=_grant_temporary_access_handler,
)

SERVICE_HEALTH_TOOL = ToolDefinition(
    name="check_service_health",
    version="1",
    description=(
        "Check the health of Arc's simulated internal services for the "
        "trusted tenant (controlled/simulated implementation)."
    ),
    input_model=ServiceHealthInput,
    output_model=ServiceHealthOutput,
    required_permissions=frozenset({TOOL_EXECUTE}),
    risk_level=ToolRiskLevel.LOW,
    execution_policy=ToolExecutionPolicy(),
    audit_policy=ToolAuditPolicy(record_summary_only=True),
    handler=_check_service_health_handler,
)

# ---------------------------------------------------------------------------
# First external action (ADR-013, Issue #304). Everything above this line
# is in-process; this is the first tool whose success means something
# happened outside Arc, and it is deliberately the narrowest useful one:
# post a message to a Slack channel the tenant has already configured as a
# connector.
#
# The tool itself holds no policy. It validates its input, hands a
# validated target and body to ExternalActionService, and reports what
# came back. Authorization (connector:act), the approval gate (HIGH risk
# + REQUIRE_HUMAN_APPROVAL, single-use, bound to a digest of these exact
# arguments), the capability ceiling, the destination check and the act
# credential all live outside it.
# ---------------------------------------------------------------------------


class PostChannelMessageInput(BaseModel):
    """Input for ``post_channel_message``.

    ``channel`` is a name, never a URL or an ID -- and it must match an
    ACTIVE connector the tenant configured, which the external-action
    boundary checks. ``message`` is the exact text that will be posted.
    """

    channel: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=3000)

    model_config = ConfigDict(extra="forbid")


class PostChannelMessageOutput(BaseModel):
    """Output of ``post_channel_message``.

    ``reference`` is the provider's own identifier for the message that
    was created, so the audit trail points at the real artifact rather
    than at Arc's claim that it posted one.
    """

    tenant_id: str
    provider: str
    channel: str
    reference: str


async def _post_channel_message_handler(
    input_data: Dict[str, Any], invocation: ToolInvocation
) -> Dict[str, Any]:
    """Platform-approved handler for ``post_channel_message`` (ADR-013).

    Reaches the outside world through ExternalActionService and nothing
    else: no client, no URL, no credential. A controlled
    ``ExternalActionError`` propagates, so ``execute_tool`` records the
    failure and the caller is never told a message was sent when none was.
    """
    outcome = await invocation.external_actions.perform(
        invocation.context,
        ConnectorProvider.SLACK,
        input_data["channel"],
        input_data["message"],
    )
    return {
        "tenant_id": invocation.context.tenant_id,
        "provider": outcome.provider.value,
        "channel": outcome.target,
        "reference": outcome.reference,
    }


POST_CHANNEL_MESSAGE_TOOL = ToolDefinition(
    name="post_channel_message",
    version="1",
    description=(
        "Post a message to a Slack channel the tenant has configured as a "
        "connector. Leaves the tenant boundary, so it is classified HIGH "
        "risk and gated by human approval (ADR-013)."
    ),
    input_model=PostChannelMessageInput,
    output_model=PostChannelMessageOutput,
    required_permissions=frozenset({TOOL_EXECUTE, CONNECTOR_ACT}),
    risk_level=ToolRiskLevel.HIGH,
    execution_policy=ToolExecutionPolicy(mode=ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL),
    audit_policy=ToolAuditPolicy(record_summary_only=True),
    action_handler=_post_channel_message_handler,
)

PLATFORM_TOOLS: Tuple[ToolDefinition, ...] = (
    SERVICE_HEALTH_TOOL,
    GRANT_TEMPORARY_ACCESS_TOOL,
    POST_CHANNEL_MESSAGE_TOOL,
)


def build_platform_tool_registry(extra: Tuple[ToolDefinition, ...] = ()) -> ToolRegistry:
    """Build the platform-owned registry from the approved catalog.

    ``extra`` is for the simulated tool of the development demo.
    """
    return ToolRegistry({tool.name: tool for tool in (*PLATFORM_TOOLS, *extra)})


# ---------------------------------------------------------------------------
# Execution service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolExecutionResult:
    """Outcome of a controlled tool execution."""

    tool_name: str
    tool_version: str
    output: Dict[str, Any]


def approval_arguments_digest(tool, raw_input: Dict[str, Any]) -> str:
    """Canonical arguments digest (ADR-005) for approval binding.

    Shared by the tool consumption path and skill-level resume
    verification so both compute the identical digest. Raises
    ``ValidationError`` when the input does not validate against the
    tool's input model.
    """
    validated = tool.input_model.model_validate(raw_input)
    return hashlib.sha256(
        json.dumps(
            validated.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


class ToolExecutionService:
    """Controlled AI Tool execution with observable records.

    The service accepts a trusted ``TenantContext`` established by X-10
    and derives the tenant boundary exclusively from it; the caller-
    supplied path ``tenant_id`` is never an authority here. Per-tool
    authorization is enforced fail-closed INSIDE this service using the
    application's existing ``AuthorizationService`` and the authenticated
    principal: the caller must hold ``tool:execute`` AND every permission
    declared by the tool, otherwise the attempt is denied before any
    handler can run.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        record_repo,
        approval_service=None,
        pii_guard: Optional[PiiGuardService] = None,
        capability_service=None,
        encryption_service=None,
        external_action_service=None,
    ):
        self.registry = registry
        self.record_repo = record_repo
        # Optional external-action boundary (ADR-013). Only tools that
        # declare an ``action_handler`` need it. Left unwired, such a tool
        # fails closed with a controlled error rather than silently
        # behaving like an in-process tool that did nothing.
        self.external_action_service = external_action_service
        # Optional encryption-at-rest for the approved call's arguments
        # (issue #300). Without it an approval is still created and still
        # fully enforced -- it simply cannot be resumed from the server
        # side later, which degrades honestly rather than silently.
        self.encryption_service = encryption_service
        # Optional Human Intervention gate (V1 foundation). When wired, a
        # REQUIRE_HUMAN_APPROVAL policy stop records a pending approval bound
        # to the EXACT validated request; the fail-closed denial below is
        # unchanged. Consumption happens only via a later authorized
        # execute_tool call in a future integration slice.
        self.approval_service = approval_service
        # Optional PII guard: when wired, tool output summaries are
        # sanitized through Presidio before persistence. If unsupplied or
        # if sanitization fails, the redacted/summarized values are
        # persisted as-is (intentional fail-open for the audit trail:
        # unlike Knowledge/Skill PII guards which fail closed, tool audit
        # records must never be lost due to a PII processing error).
        self.pii_guard = pii_guard
        # Optional capability service: when wired, tool execution checks
        # the platform/tenant capability before proceeding.
        self.capability_service = capability_service

    def list_tools(self, context: TenantContext) -> List[ToolDefinition]:
        """Return the platform-owned AI Tool catalog for the trusted tenant.

        The catalog is platform-owned, versioned, and identical for every
        tenant; tenants gain tenant-scoped access to it exclusively
        through the existing authorization model. The trusted context is
        required so the listing is always made inside an authenticated,
        tenant-scoped request.
        """
        return self.registry.list()

    async def execute_tool(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        tool_name: str,
        raw_input: Dict[str, Any],
        authorization: AuthorizationService,
        approval_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        via_agent: bool = False,
        approval_message: Optional[str] = None,
    ) -> ToolExecutionResult:
        """Execute an approved tool flow.

        Flow: selection -> authorization (``tool:execute`` AND every
        declared required permission, fail closed) -> tool policy check ->
        input validation -> execution -> result handling -> execution/
        audit record. Every controlled attempt, including controlled
        failures and authorization denials, produces an observable
        tenant-scoped record.

        When ``approval_id`` is supplied the tool's policy MUST be
        ``REQUIRE_HUMAN_APPROVAL``. The service atomically consumes the
        approved request (re-validating tenant/version/digest binding)
        BEFORE the handler runs. On consumption failure no handler
        invocation occurs. Supplying ``approval_id`` for a non-approval
        policy (e.g. ``ALLOW``) has no effect -- it is silently ignored.

        ``via_agent`` marks a call made inside an Agent run. It relaxes
        authorization (see ``_authorized``), so it must only ever be set
        by ``SkillExecutionService`` from its own run record, never from
        request data.
        """
        if context is None or not context.is_valid:
            # Fail closed with no record: there is no trusted tenant to
            # attribute an audit record to.
            raise ToolDeniedError(tool_name)

        # Platform capability gate: tool_execution must be enabled for
        # this tenant. Checked early to fail fast before any tool lookup.
        if self.capability_service is not None:
            if not await self.capability_service.is_enabled(context.tenant_id, "tool_execution"):
                raise ToolDeniedError(tool_name)

        tool = self.registry.get(tool_name)
        if tool is None:
            await self._record_failure(
                context=context,
                user_id=principal.user_id,
                authorization_outcome=ToolAuthorizationOutcome.DENIED,
                tool_name=tool_name,
                tool_version="unknown",
                risk_level=ToolRiskLevel.LOW,
                input_summary=_summarize(raw_input),
                error_kind="unknown_tool",
            )
            raise ToolNotFoundError(tool_name)

        if not self._authorized(tool, principal, authorization, via_agent):
            if not tool.required_permissions or not all(
                isinstance(p, Permission) for p in tool.required_permissions
            ):
                error_kind = "invalid_permission_metadata"
            else:
                error_kind = "authorization_denied"
            await self._record_failure(
                context=context,
                user_id=principal.user_id,
                authorization_outcome=ToolAuthorizationOutcome.DENIED,
                tool_name=tool.name,
                tool_version=tool.version,
                risk_level=tool.risk_level,
                input_summary=_summarize(raw_input),
                error_kind=error_kind,
            )
            raise ToolDeniedError(tool_name)

        policy_outcome = tool.execution_policy.mode
        if (
            tool.risk_level == ToolRiskLevel.HIGH
            and policy_outcome == ToolExecutionPolicyMode.ALLOW
        ):
            # Defense in depth: a high-risk tool must never silently
            # bypass the approval policy, even if a malformed definition
            # somehow bypassed catalog validation.
            await self._record_failure(
                context=context,
                user_id=principal.user_id,
                authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                tool_name=tool.name,
                tool_version=tool.version,
                risk_level=tool.risk_level,
                input_summary=_summarize(raw_input),
                error_kind="invalid_policy_metadata",
            )
            raise ToolDeniedError(tool_name)
        if policy_outcome == ToolExecutionPolicyMode.DENY:
            await self._record_failure(
                context=context,
                user_id=principal.user_id,
                authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                tool_name=tool.name,
                tool_version=tool.version,
                risk_level=tool.risk_level,
                input_summary=_summarize(raw_input),
                error_kind="not_allowed",
            )
            raise ToolDeniedError(tool_name)
        if policy_outcome == ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL:
            # Human Intervention approval gate (V1 foundation).
            #
            # TWO paths through this policy mode:
            #
            # 1. approval_id supplied -> consume existing approved request,
            #    then fall through to the normal execution path below.
            # 2. approval_id absent -> create a new pending approval and
            #    deny the attempt (the existing V1 creation path).

            # Validate arguments with the SAME canonical input model the
            # execution path uses -- both creation and consumption paths
            # share this validation so the digest always matches.
            try:
                validated = tool.input_model.model_validate(raw_input)
            except ValidationError:
                await self._record_failure(
                    context=context,
                    user_id=principal.user_id,
                    authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                    tool_name=tool.name,
                    tool_version=tool.version,
                    risk_level=tool.risk_level,
                    input_summary=_summarize(raw_input),
                    error_kind="invalid_input",
                )
                raise ToolValidationError(tool_name)

            # ADR-005 canonical serialization: sorted keys, compact
            # separators, UTF-8, SHA-256 lowercase hex.
            arguments_digest = approval_arguments_digest(tool, raw_input)

            if approval_id is not None:
                # --- CONSUMPTION PATH ---
                if self.approval_service is None:
                    # No approval service wired: cannot consume. Fail
                    # closed -- the caller must not bypass the gate.
                    await self._record_failure(
                        context=context,
                        user_id=principal.user_id,
                        authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                        tool_name=tool.name,
                        tool_version=tool.version,
                        risk_level=tool.risk_level,
                        input_summary=_summarize(raw_input),
                        error_kind="requires_human_approval",
                    )
                    raise ToolDeniedError(tool_name)

                # Atomically consume the approval. This re-validates tenant,
                # requester, tool, version, and digest binding. Any failure
                # (not found, wrong binding, expired, already consumed,
                # not yet approved) must prevent handler invocation.
                try:
                    await self.approval_service.consume_approval(
                        context,
                        approval_id,
                        tool.name,
                        tool.version,
                        arguments_digest,
                    )
                except ApprovalError:
                    # Consumption failed -- do NOT invoke handler.
                    # Record a failure with an appropriate error kind and
                    # deny execution. The specific approval error type
                    # is surfaced as a ToolDeniedError so the API layer
                    # can translate it (the approval error hierarchy is
                    # re-exported for callers that need finer handling).
                    await self._record_failure(
                        context=context,
                        user_id=principal.user_id,
                        authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                        tool_name=tool.name,
                        tool_version=tool.version,
                        risk_level=tool.risk_level,
                        input_summary=_summarize(raw_input),
                        error_kind="approval_consumption_failed",
                    )
                    raise ToolDeniedError(tool_name)

                # Consumption succeeded -- fall through to the normal
                # execution path (input_data, handler, audit record).

            else:
                # --- CREATION PATH ---
                new_approval_id = None
                if self.approval_service is not None:
                    # Store the exact arguments encrypted so the approved
                    # call can be replayed after a second person decides.
                    # input_summary is redacted and truncated and cannot
                    # reconstruct them; approval is asynchronous, so the
                    # requester's browser cannot be relied on to hold them.
                    encrypted_input = None
                    input_key_version = None
                    if self.encryption_service is not None:
                        try:
                            encrypted_input, input_key_version = self.encryption_service.encrypt(
                                json.dumps(raw_input, sort_keys=True, default=str)
                            )
                        except Exception:
                            # Never block the approval on this: the gate
                            # is the point, resume is the convenience.
                            logger.warning(
                                "approval_input_not_stored tool=%s digest_prefix=%s",
                                tool.name,
                                arguments_digest[:12],
                            )

                    new_approval_id = await self.approval_service.record_required_approval(
                        tenant_id=context.tenant_id,
                        requester_user_id=principal.user_id,
                        tool_name=tool.name,
                        tool_version=tool.version,
                        risk_level=tool.risk_level.value,
                        input_summary=_summarize(
                            {"message": approval_message, "input": raw_input}
                            if approval_message
                            else raw_input,
                            max_length=2000 if approval_message else 512,
                        ),
                        arguments_digest=arguments_digest,
                        encrypted_input=encrypted_input,
                        input_key_version=input_key_version,
                    )

                await self._record_failure(
                    context=context,
                    user_id=principal.user_id,
                    authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                    tool_name=tool.name,
                    tool_version=tool.version,
                    risk_level=tool.risk_level,
                    input_summary=_summarize(raw_input),
                    error_kind="requires_human_approval",
                )
                raise ToolDeniedError(tool.name, approval_id=new_approval_id)

        # Normal execution path (ALLOW policy, or post-consumption).
        # If we reached here with approval_id, consumption already
        # succeeded and validated the binding. Reuse the pre-validated
        # model when it was already computed above (REQUIRE_HUMAN_APPROVAL
        # path); validate fresh for the ALLOW/DENY paths.
        if "validated" not in locals():
            try:
                validated = tool.input_model.model_validate(raw_input)
            except ValidationError:
                await self._record_failure(
                    context=context,
                    user_id=principal.user_id,
                    authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                    tool_name=tool.name,
                    tool_version=tool.version,
                    risk_level=tool.risk_level,
                    input_summary=_summarize(raw_input),
                    error_kind="invalid_input",
                )
                raise ToolValidationError(tool_name)

        input_data = validated.model_dump()

        # Idempotency check (V2-ADR-019): if an idempotency_key is
        # provided and a prior successful execution exists, skip the
        # handler and return the previous result. This prevents duplicate
        # side effects on webhook retry after a crash.
        if idempotency_key is not None:
            prior = await self.record_repo.find_successful_by_idempotency_key(
                idempotency_key, context.tenant_id
            )
            if prior is not None:
                return ToolExecutionResult(
                    tool_name=tool.name,
                    tool_version=tool.version,
                    output=self._earlier_output(prior),
                )

        if tool.is_external_action and self.external_action_service is None:
            # Fail closed and say why. An action tool whose boundary is
            # not wired must not look like a success that did nothing.
            await self._record_failure(
                context=context,
                user_id=principal.user_id,
                authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                tool_name=tool.name,
                tool_version=tool.version,
                risk_level=tool.risk_level,
                input_summary=_summarize(input_data),
                error_kind="external_actions_unavailable",
            )
            raise ToolExecutionError(tool_name)

        try:
            if tool.action_handler is not None:
                output = await tool.action_handler(
                    input_data,
                    ToolInvocation(
                        context=context,
                        external_actions=self.external_action_service,
                    ),
                )
            else:
                output = tool.handler(input_data, context.tenant_id)
        except Exception:
            await self._record_failure(
                context=context,
                user_id=principal.user_id,
                authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                tool_name=tool.name,
                tool_version=tool.version,
                risk_level=tool.risk_level,
                input_summary=_summarize(input_data),
                error_kind="execution_error",
            )
            raise ToolExecutionError(tool_name)

        await self._record_success(
            context=context,
            user_id=principal.user_id,
            tool=tool,
            input_summary=_summarize(input_data),
            output_summary=_summarize(output),
            idempotency_key=idempotency_key,
            encrypted_output=self._encrypted_output(output) if idempotency_key else None,
        )
        return ToolExecutionResult(
            tool_name=tool.name,
            tool_version=tool.version,
            output=output,
        )

    def _authorized(
        self,
        tool: ToolDefinition,
        principal: AuthenticatedPrincipal,
        authorization: AuthorizationService,
        via_agent: bool,
    ) -> bool:
        """Fail-closed per-tool authorization check.

        Grants execution only when the caller holds ``tool:execute`` AND
        every permission declared by the tool. Missing, empty, or
        invalid permission metadata denies the attempt.

        Inside an Agent run ``agent:execute`` stands in for
        ``tool:execute``, for ``ALLOW`` tools only. Every other declared
        permission is still required, and a gated or denied tool (so
        every high-risk one) keeps the full requirement.
        """
        if not tool.required_permissions:
            return False
        if not all(isinstance(p, Permission) for p in tool.required_permissions):
            return False
        required = {TOOL_EXECUTE, *tool.required_permissions}
        if via_agent and tool.execution_policy.mode is ToolExecutionPolicyMode.ALLOW:
            required = (required - {TOOL_EXECUTE}) | {AGENT_EXECUTE}
        return all(authorization.has_permission(principal, permission) for permission in required)

    def _encrypted_output(self, output: Dict[str, Any]) -> Optional[bytes]:
        """What a repeated call will return. The action happened, so this never raises."""
        if self.encryption_service is None:
            return None
        try:
            return self.encryption_service.encrypt(json.dumps(output, default=str))[0]
        except Exception:
            logger.warning("tool_output_not_stored")
            return None

    def _earlier_output(self, record: ToolExecutionRecord) -> Dict[str, Any]:
        """The stored output of the first call, or nothing without an encryption key."""
        if record.encrypted_output is None or self.encryption_service is None:
            return {}
        return json.loads(self.encryption_service.decrypt(record.encrypted_output))

    async def _record_success(
        self,
        context: TenantContext,
        user_id: str,
        tool: ToolDefinition,
        input_summary: str,
        output_summary: str,
        idempotency_key: Optional[str] = None,
        encrypted_output: Optional[bytes] = None,
    ) -> None:
        if self.pii_guard is not None:
            try:
                input_summary = self.pii_guard.sanitize(input_summary).sanitized_text
                output_summary = self.pii_guard.sanitize(output_summary).sanitized_text
            except PiiGuardError:
                pass
        await self.record_repo.create_record(
            ToolExecutionRecord(
                id=str(uuid.uuid4()),
                tenant_id=context.tenant_id,
                user_id=user_id,
                tool_name=tool.name,
                tool_version=tool.version,
                status=ToolExecutionStatus.SUCCESS,
                authorization_outcome=ToolAuthorizationOutcome.GRANTED,
                risk_level=tool.risk_level,
                input_summary=input_summary,
                output_summary=output_summary,
                idempotency_key=idempotency_key,
                encrypted_output=encrypted_output,
            )
        )

    async def _record_failure(
        self,
        context: TenantContext,
        user_id: str,
        authorization_outcome: ToolAuthorizationOutcome,
        tool_name: str,
        tool_version: str,
        risk_level: ToolRiskLevel,
        input_summary: str,
        error_kind: str,
    ) -> None:
        if self.pii_guard is not None:
            try:
                input_summary = self.pii_guard.sanitize(input_summary).sanitized_text
            except PiiGuardError:
                pass
        await self.record_repo.create_record(
            ToolExecutionRecord(
                id=str(uuid.uuid4()),
                tenant_id=context.tenant_id,
                user_id=user_id,
                tool_name=tool_name,
                tool_version=tool_version,
                status=ToolExecutionStatus.FAILED,
                authorization_outcome=authorization_outcome,
                risk_level=risk_level,
                input_summary=input_summary,
                error_kind=error_kind,
            )
        )
