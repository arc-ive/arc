"""Bounded Agent orchestration above the Skill execution engine (ADR-006).

The Agent is the Unified Intelligence capability that decides WHICH
tenant Skill to run next. It sits strictly ABOVE the
existing ``SkillExecutionService`` and adds ONLY orchestration:

    LLM decision (untrusted)
        | strict AgentDecision.parse (fail closed)
        v tenant-scoped Skill catalog containment
        v SkillExecutionService.run       <- the single action boundary
        v observe the structured SkillRun
        v stop / chain within MAX_AGENT_STEPS

Security invariants:

- **No tool access of any kind.** The Agent holds no ``ToolRegistry``,
  no handlers, and no ``ToolExecutionService`` reference. Every action
  it can ever cause flows through ``SkillExecutionService``, which alone
  runs only the tools of the published definition, with per-tool RBAC, execution policy,
  input validation, human-approval policy, and tenant-scoped auditing.
- **Untrusted decisions fail closed.** Model output is data, never a
  grant: strict domain parsing rejects any deviation (no coercion), the
  selected ``skill_id`` must exist in the trusted tenant's own catalog,
  and deep request validation stays owned by the execution engine.
- **Tenant boundary comes only from the trusted X-10 context.** The
  model never sees or sets tenant identifiers; the catalog snapshot it
  receives contains no tenant data.
- **Strictly bounded.** At most ``MAX_AGENT_STEPS`` Skill executions per
  run; a provider decline ends the run; every controlled failure stops
  immediately; there are NO retries and NO autonomous looping.
- **Approvals stop the run.** An approval-gated Skill or tool ends the
  run with the propagated ``APPROVAL_REQUIRED`` outcome and approval ID.
- **Trace persistence is owned by the service layer** (Issue #143).
  Every invocation of ``run()`` attempts to persist an
  ``AgentRunRecord`` from the service, regardless of which
  controller/caller invoked it. Persistence failures are best-effort:
  they never fail the business response.

The default deterministic provider carries no decision script, so the
Agent fails closed (``agent_decision_unavailable``) until a decision
capability is explicitly configured. This is distinct from the
platform/tenant capability gate (``agent_capability_unavailable``).
"""

import logging
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from starlette.concurrency import run_in_threadpool

from arc.api.correlation import request_id_var
from arc.db.connection import NotFoundError
from arc.domain.models import (
    LLM_CALL_TYPE_PROPOSE_SKILL,
    AgentDecision,
    AgentExecutionResult,
    AgentRunRecord,
    AgentRunRecordStep,
    AgentRunStatus,
    AgentStepOutcome,
    SkillExecutionStatus,
    SkillStatus,
    TenantContext,
)
from arc.repositories.skills import SkillStateError
from arc.security.authorization import AuthorizationService
from arc.security.models import AuthenticatedPrincipal
from arc.services.llm import (
    AiQuotaError,
    LlmConfigurationError,
    LlmError,
    LlmProvider,
    SkillSelectingLlm,
    _current_llm_failed_usage,
    _current_llm_usage,
    call_llm,
)
from arc.services.llm_pricing import build_llm_usage_record
from arc.services.observability import ObservabilityService
from arc.services.pii import PiiGuardService
from arc.services.skill_execution import SkillExecutionService
from arc.services.skills import SkillService

logger = logging.getLogger(__name__)

# Hard upper bound on Skill executions per Agent run. The Agent is a
# bounded orchestrator, not an autonomous planner (full autonomous loops
# remain out of scope for this slice).
MAX_AGENT_STEPS = 3

# Safe, generic error kinds surfaced in structured results. Raw
# exceptions and internal details never cross this boundary.
_ERROR_CAPABILITY_UNAVAILABLE = "agent_capability_unavailable"
_ERROR_DECISION_UNAVAILABLE = "agent_decision_unavailable"
_ERROR_PROVIDER_UNAVAILABLE = "agent_provider_unavailable"
_ERROR_AI_LIMIT = "agent_ai_limit_reached"
_ERROR_INVALID_DECISION = "invalid_decision"
_ERROR_SKILL_NOT_AVAILABLE = "skill_not_available"
_ERROR_NO_DECISION = "no_decision"
_ERROR_MAX_STEPS_REACHED = "max_steps_reached"


class AgentExecutionService:
    """Bounded Skill orchestration on top of the existing foundations.

    Composes the existing ``SkillService`` (trusted, tenant-scoped
    catalog) with the existing ``SkillExecutionService`` (the single
    action boundary) and an optional decision-capable LLM provider.

    Trace persistence (Issue #143): every invocation of ``run()``
    attempts to persist an ``AgentRunRecord`` via the
    ``observability_service``. Persistence failures are best-effort and
    never fail the business response.
    """

    def __init__(
        self,
        skill_service: SkillService,
        skill_execution_service: SkillExecutionService,
        llm_provider: Optional[LlmProvider] = None,
        observability_service: Optional[ObservabilityService] = None,
        capability_service=None,
        pii_guard: Optional[PiiGuardService] = None,
    ):
        self.skill_service = skill_service
        self.skill_execution_service = skill_execution_service
        self.llm_provider = llm_provider
        self.observability_service = observability_service
        self.capability_service = capability_service
        self.pii_guard = pii_guard if pii_guard is not None else PiiGuardService()

    async def run(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        goal: str,
        authorization: AuthorizationService,
    ) -> AgentExecutionResult:
        """Run one bounded Agent workflow within the trusted tenant.

        Args:
            context: trusted X-10 ``TenantContext``; the sole tenant
                boundary. Model output can never influence it.
            principal: authenticated principal from the validated JWT;
                passed unchanged into every delegated Skill execution.
            goal: free-form description of what the caller wants done.
                Decision input only; never executed directly.
            authorization: the application ``AuthorizationService``,
                passed through unchanged so per-tool authorization uses
                the single centralized matrix.

        Returns:
            A structured :class:`AgentExecutionResult`. Controlled
            failures are valid engine outcomes, not exceptions.

        Raises:
            ValueError: invalid tenant context or empty goal (never a
                controlled outcome).

        Side effects:
            Every terminal outcome (success, failure, approval-required,
            max-steps) is best-effort persisted as an ``AgentRunRecord``
            via the ``observability_service``. Persistence failures are
            logged and never fail the business response.
        """
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Goal cannot be empty")

        # Platform capability gate: agent_execution must be enabled for
        # this tenant. Checked early to fail fast before any DB access.
        if self.capability_service is not None:
            if not await self.capability_service.is_enabled(context.tenant_id, "agent_execution"):
                return self._build_result(
                    context,
                    goal,
                    AgentRunStatus.FAILED,
                    _ERROR_CAPABILITY_UNAVAILABLE,
                    steps=[],
                )

        started_at = datetime.now(timezone.utc)

        if not self._decision_enabled():
            result = self._build_result(
                context,
                goal,
                AgentRunStatus.FAILED,
                _ERROR_DECISION_UNAVAILABLE,
                steps=[],
            )
            await self._persist_trace(result, started_at)
            return result

        # Generate the run ID early so every skill execution record
        # can be linked back to this agent run via agent_run_id.
        run_id = str(uuid.uuid4())

        # Trusted, tenant-scoped catalog. The snapshot given to the model
        # deliberately contains no tenant identifiers.
        catalog_by_id = {
            skill.id: skill
            for skill in await self.skill_service.list_skills(context)
            if skill.published is not None and skill.status is SkillStatus.ACTIVE
        }
        snapshot = [
            {
                "id": skill.id,
                "name": skill.name,
                "purpose": skill.purpose,
                "inputs": [item.model_dump() for item in skill.published.definition.inputs],
            }
            for skill in catalog_by_id.values()
        ]

        masked_goal = (await run_in_threadpool(self.pii_guard.sanitize, goal)).sanitized_text

        completed: List[AgentStepOutcome] = []
        for sequence in range(MAX_AGENT_STEPS):
            try:
                raw_decision = await call_llm(
                    self.llm_provider.propose_skill, masked_goal, snapshot
                )
            except Exception as exc:
                # Record any billable usage for the failed call (#267), then
                # follow the controlled-failure path with a persisted trace,
                # never a raw 500 with no record of the attempt (#265).
                await self._record_usage(context, run_id, succeeded=False)
                # Anything but a provider error means the reply itself was
                # unusable, for example one with null content.
                provider_error = isinstance(exc, (LlmError, LlmConfigurationError))
                logger.warning(
                    "agent_provider_failed tenant=%s reason=%s",
                    context.tenant_id,
                    type(exc).__name__,
                )
                result = self._failed_at_decision_boundary(
                    context,
                    goal,
                    completed,
                    _ERROR_AI_LIMIT
                    if isinstance(exc, AiQuotaError)
                    else _ERROR_PROVIDER_UNAVAILABLE
                    if provider_error
                    else _ERROR_INVALID_DECISION,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result
            # run_id, not a second identifier: the usage record has to carry
            # the same id the run is persisted under, or it correlates to
            # nothing.
            await self._record_usage(context, run_id)

            if raw_decision is None:
                # The provider declined to propose a further step: the run
                # ends here. It counts as success only when at least one
                # delegated Skill execution actually succeeded.
                if any(step.status is SkillExecutionStatus.SUCCEEDED for step in completed):
                    result = self._build_result(
                        context,
                        goal,
                        AgentRunStatus.SUCCEEDED,
                        None,
                        completed,
                        run_id=run_id,
                    )
                    await self._persist_trace(result, started_at)
                    return result
                result = self._build_result(
                    context,
                    goal,
                    AgentRunStatus.FAILED,
                    _ERROR_NO_DECISION,
                    completed,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result

            decision = AgentDecision.parse(raw_decision)
            if decision is None:
                # Unusable model output: stop without executing anything.
                result = self._failed_at_decision_boundary(
                    context,
                    goal,
                    completed,
                    _ERROR_INVALID_DECISION,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result
            if decision.skill_id not in catalog_by_id:
                # Outside the trusted tenant's own catalog (unknown,
                # cross-tenant, or deleted): fail closed, execute nothing.
                result = self._failed_at_decision_boundary(
                    context,
                    goal,
                    completed,
                    _ERROR_SKILL_NOT_AVAILABLE,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result

            try:
                executed = await self.skill_execution_service.run(
                    context,
                    principal,
                    decision.skill_id,
                    decision.inputs,
                    authorization,
                    agent_run_id=run_id,
                )
            except (NotFoundError, SkillStateError):
                # Deleted between listing and execution: indistinguishable
                # from unavailable, and nothing executed.
                result = self._failed_at_decision_boundary(
                    context,
                    goal,
                    completed,
                    _ERROR_SKILL_NOT_AVAILABLE,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result
            except ValueError:
                # The values do not fit the Skill's inputs. Nothing ran.
                result = self._failed_at_decision_boundary(
                    context,
                    goal,
                    completed,
                    _ERROR_INVALID_DECISION,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result

            # A refusal and a pause carry no error kind of their own.
            outcome = (
                None
                if executed.status is SkillExecutionStatus.SUCCEEDED
                else executed.error_kind or executed.status.value
            )
            completed.append(
                AgentStepOutcome(
                    sequence=sequence,
                    skill_id=executed.skill_id,
                    skill_name=executed.skill_name,
                    status=executed.status,
                    error_kind=outcome,
                )
            )

            if executed.status is SkillExecutionStatus.APPROVAL_REQUIRED:
                # Propagate the approval_id from the Skill layer so the
                # caller (API, external orchestrator) can resume after
                # human approval.
                result = self._build_result(
                    context,
                    goal,
                    AgentRunStatus.APPROVAL_REQUIRED,
                    outcome,
                    completed,
                    run_id=run_id,
                )
                result.approval_id = executed.approval_id
                await self._persist_trace(result, started_at)
                return result
            if executed.status is not SkillExecutionStatus.SUCCEEDED:
                # ANY controlled failure stops the run immediately.
                # There are no retries.
                result = self._build_result(
                    context,
                    goal,
                    AgentRunStatus.FAILED,
                    outcome,
                    completed,
                    run_id=run_id,
                )
                await self._persist_trace(result, started_at)
                return result

        # The hard bound was reached without the provider ever declining.
        # Fail closed rather than continuing autonomously.
        result = self._build_result(
            context,
            goal,
            AgentRunStatus.MAX_STEPS_REACHED,
            _ERROR_MAX_STEPS_REACHED,
            completed,
            run_id=run_id,
        )
        await self._persist_trace(result, started_at)
        return result

    # -- internals -----------------------------------------------------

    def _decision_enabled(self) -> bool:
        """V1 gate: a decision capability must actually be configured.

        Fails closed when no provider is wired, the wired provider does
        not implement the optional ``SkillSelectingLlm`` capability, or
        the provider declares itself not decision-capable (for example
        the deterministic provider without a decision script): missing
        collaborators can never widen Agent capability.
        """
        return (
            self.llm_provider is not None
            and isinstance(self.llm_provider, SkillSelectingLlm)
            and getattr(self.llm_provider, "skill_decision_capable", True)
        )

    async def _record_usage(self, context, agent_run_id, succeeded=True) -> None:
        """Record LLM usage if usage data is available (best effort).

        Reads the request-scoped usage ContextVars set by the provider:
        the latest attempt's report first, falling back to the
        last failed attempt's snapshot (a later attempt may fail
        without provider usage data).  Deterministic provider with no
        usage report creates no record.  Persistence failure is logged
        and never raised.
        """
        if self.observability_service is None:
            return
        usage = _current_llm_usage.get()
        if usage is None:
            usage = _current_llm_failed_usage.get()
        if usage is None:
            return
        record = build_llm_usage_record(
            usage,
            call_type=LLM_CALL_TYPE_PROPOSE_SKILL,
            succeeded=succeeded,
            tenant_id=context.tenant_id,
            request_id=request_id_var.get(),
            agent_run_id=agent_run_id,
            principal_id=context.user_id,
        )
        await self.observability_service.record_llm_usage(record)

    def _failed_at_decision_boundary(
        self,
        context: TenantContext,
        goal: str,
        completed: List[AgentStepOutcome],
        error_kind: str,
        *,
        run_id: Optional[str] = None,
    ) -> AgentExecutionResult:
        """Terminal result for a run stopped BEFORE executing a Skill.

        Used for unusable decisions and selections outside the trusted
        catalog: no further Skill executes and the executed prefix is
        preserved.
        """
        return self._build_result(
            context,
            goal,
            AgentRunStatus.FAILED,
            error_kind,
            completed,
            run_id=run_id,
        )

    @staticmethod
    def _build_result(
        context: TenantContext,
        goal: str,
        status: AgentRunStatus,
        error_kind: Optional[str],
        steps: List[AgentStepOutcome],
        *,
        run_id: Optional[str] = None,
    ) -> AgentExecutionResult:
        """Assemble the structured run result.

        ``principal_id`` is the authenticated user carried by the trusted
        context, consistent with the other structured results.
        """
        return AgentExecutionResult(
            id=run_id or str(uuid.uuid4()),
            tenant_id=context.tenant_id,
            principal_id=context.user_id,
            goal=goal,
            status=status,
            steps=steps,
            error_kind=error_kind,
        )

    async def _persist_trace(
        self,
        result: AgentExecutionResult,
        started_at: datetime,
    ) -> None:
        """Best-effort trace persistence from the service layer (Issue #143).

        Every terminal outcome of ``run()`` is routed here. The record
        includes ``started_at`` (captured before execution) and
        ``completed_at`` (set to now). Persistence failure is logged and
        never propagated — the business response is always returned.
        """
        if self.observability_service is None:
            return
        try:
            completed_at = datetime.now(timezone.utc)
            sanitized_goal = self.pii_guard.sanitize(result.goal).sanitized_text
            trace = AgentRunRecord(
                id=result.id,
                tenant_id=result.tenant_id,
                principal_id=result.principal_id,
                goal=sanitized_goal,
                status=result.status.value,
                error_kind=result.error_kind,
                steps=[
                    AgentRunRecordStep(
                        sequence=step.sequence,
                        skill_id=step.skill_id,
                        skill_name=step.skill_name,
                        status=step.status.value,
                        error_kind=step.error_kind,
                    )
                    for step in result.steps
                ],
                created_at=result.created_at,
                started_at=started_at,
                completed_at=completed_at,
            )
            await self.observability_service.record_agent_run(trace)
        except Exception:
            logger.warning("agent_run_trace_persistence_failed run_id=%s", result.id)
