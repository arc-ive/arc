"""Turn a plain sentence into runs of the company's own Skills (ADR-006).

    model output (untrusted) -> AgentDecision.parse -> the caller's own catalog
        -> every value checked against what was really said -> SkillExecutionService.run

What this service guarantees:

- It holds no tools. Every action goes through ``SkillExecutionService``, the single action
  boundary with its own authorization, approvals and records.
- Model output is data, never a grant. Anything unusable stops the run, without retries, and
  a run starts at most ``MAX_AGENT_STEPS`` Skills.
- It never invents an input. A value has to stand in the person's words or in an earlier
  result; otherwise the run stops with ``needs_input`` and a question.
- The model sees numbered placeholders instead of personal data. The real values are put back
  only in the inputs of a Skill run, and are stored only encrypted.
- The tenant comes from the trusted context alone.
- Every outcome of a run is stored as an ``AgentRunRecord``. For a finished run that is best
  effort; a run that waits for a person must be stored, or it could not go on.
"""

import json
import logging
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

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
    Skill,
    SkillExecutionStatus,
    SkillRun,
    SkillStatus,
    TenantContext,
)
from arc.domain.skill_definition import SkillInput
from arc.repositories.skills import SkillStateError
from arc.security.authorization import AuthorizationService
from arc.security.encryption import EncryptionService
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
from arc.services.skill_evaluation import SkillInputError, as_text, coerce_inputs
from arc.services.skill_execution import SkillExecutionService
from arc.services.skills import SkillService

logger = logging.getLogger(__name__)

# Hard upper bounds of one Agent run. It is a bounded orchestrator, not an
# autonomous planner.
MAX_AGENT_STEPS = 3
MAX_QUESTIONS = 5

_WAITING = (AgentRunStatus.APPROVAL_REQUIRED, AgentRunStatus.NEEDS_INPUT)


class _End(Exception):
    """Ends this call of the run. ``error_kind`` and ``reason`` are safe to show."""

    def __init__(
        self,
        status: AgentRunStatus,
        error_kind: Optional[str] = None,
        reason: Optional[str] = None,
        *,
        approval_id: Optional[str] = None,
        question: Optional[str] = None,
        missing: Optional[List[SkillInput]] = None,
    ):
        super().__init__(error_kind)
        self.status, self.error_kind, self.reason = status, error_kind, reason
        self.approval_id, self.question, self.missing = approval_id, question, missing or []


def _failed(error_kind: str, reason: Optional[str] = None) -> _End:
    return _End(AgentRunStatus.FAILED, error_kind, reason)


@dataclass
class _Run:
    """One Agent run while a request works on it. ``state`` is what survives a pause."""

    context: TenantContext
    principal: AuthenticatedPrincipal
    authorization: AuthorizationService
    id: str
    goal: str = field(repr=False)
    started_at: datetime
    masked_goal: str = ""
    #: What the model sees besides the goal: questions with answers, and Skill outcomes.
    history: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    #: Placeholder to real value. Never leaves the server.
    private: Dict[str, str] = field(default_factory=dict, repr=False)
    #: ``skill id:input name`` of what the person was asked for.
    asked: List[str] = field(default_factory=list)
    #: ``[skill id, inputs]`` of every Skill run started so far.
    started: List[list] = field(default_factory=list, repr=False)
    steps: List[AgentStepOutcome] = field(default_factory=list)

    _STATE = ("goal", "masked_goal", "history", "private", "asked", "started")

    def state(self) -> str:
        kept = {name: getattr(self, name) for name in self._STATE}
        kept["started_at"] = self.started_at.isoformat()
        kept["steps"] = [asdict(step) for step in self.steps]
        return json.dumps(kept, default=str)

    @classmethod
    def restore(cls, state: str, context, principal, authorization, run_id: str) -> "_Run":
        kept = json.loads(state)
        kept["started_at"] = datetime.fromisoformat(kept["started_at"])
        kept["steps"] = [
            AgentStepOutcome(**{**step, "status": SkillExecutionStatus(step["status"])})
            for step in kept["steps"]
        ]
        return cls(context, principal, authorization, run_id, **kept)

    def texts(self) -> List[str]:
        """Everything a value may come from: the person's words and earlier results."""
        found = [self.masked_goal]
        for entry in self.history:
            found.append(entry.get("answer", ""))
            found += [as_text(value) for value in entry.get("outputs", {}).values()]
        return found


class AgentExecutionService:
    """Bounded Skill orchestration on top of the catalog and the Skill engine.

    ``run_repo`` and ``encryption_service`` keep a run that waits for a person. Without them
    a run that has a question ends as ``resume_unavailable``.
    """

    def __init__(
        self,
        skill_service: SkillService,
        skill_execution_service: SkillExecutionService,
        llm_provider: Optional[LlmProvider] = None,
        observability_service: Optional[ObservabilityService] = None,
        capability_service=None,
        pii_guard: Optional[PiiGuardService] = None,
        run_repo=None,
        encryption_service: Optional[EncryptionService] = None,
    ):
        self.skill_service = skill_service
        self.skill_execution_service = skill_execution_service
        self.llm_provider = llm_provider
        self.observability_service = observability_service
        self.capability_service = capability_service
        self.pii_guard = pii_guard if pii_guard is not None else PiiGuardService()
        self.run_repo = run_repo
        self.encryption_service = encryption_service

    async def run(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        goal: str,
        authorization: AuthorizationService,
    ) -> AgentExecutionResult:
        """Start one bounded run for ``goal``. Every outcome is a returned status.

        Raises ``ValueError`` for an invalid context or an empty goal.
        """
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Goal cannot be empty")

        run = _Run(
            context, principal, authorization, str(uuid.uuid4()), goal, datetime.now(timezone.utc)
        )
        if not await self._enabled(context):
            return self._result(run, _failed("agent_capability_unavailable"))
        if not self._decision_enabled():
            return await self._finish(run, _failed("agent_decision_unavailable"))
        run.masked_goal = await self._mask(run, goal)
        return await self._advance(run)

    async def resume(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        run_id: str,
        authorization: AuthorizationService,
        *,
        answer: Optional[str] = None,
    ) -> AgentExecutionResult:
        """Continue the caller's own run with an answer, or after somebody decided.

        Raises ``NotFoundError`` for a run the caller did not start, ``SkillStateError`` when
        it cannot continue now, and ``ValueError`` when the answer does not fit the pause.
        """
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        status, sealed = await self.run_repo.get_agent_run_state(
            run_id, context.tenant_id, context.user_id
        )
        if sealed is None:
            raise SkillStateError("This agent run is not waiting for anything.")
        if not await self._enabled(context):
            raise SkillStateError("The agent is switched off for this company.")
        try:
            run = _Run.restore(
                self.encryption_service.decrypt(sealed), context, principal, authorization, run_id
            )
        except Exception as exc:
            logger.warning("agent_run_state_unreadable run=%s", run_id)
            raise SkillStateError(
                "The stored values of this run cannot be read. Start it again."
            ) from exc

        answer = (answer or "").strip()
        if status == AgentRunStatus.NEEDS_INPUT.value:
            if not answer:
                raise ValueError("An answer is needed to continue.")
            run.history[-1]["answer"] = await self._mask(run, answer)
            await self._claim(run)
            return await self._advance(run)

        if answer:
            raise ValueError("This run waits for an approval, not for an answer.")
        # The Skill engine decides whether it may continue, and lets only one caller through.
        try:
            executed = await self.skill_execution_service.resume_for_agent(
                context, principal, run_id, authorization
            )
        except (NotFoundError, SkillStateError):
            raise
        except Exception:
            await self._claim(run)
            raise
        await self._claim(run)
        run.steps.pop()
        return await self._advance(run, executed)

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------
    async def _advance(
        self, run: _Run, executed: Optional[SkillRun] = None
    ) -> AgentExecutionResult:
        try:
            if executed is not None:
                await self._observe(run, executed)
            catalog = await self._catalog(run)
            while len(run.steps) < MAX_AGENT_STEPS:
                await self._turn(run, catalog)
            raise _End(AgentRunStatus.MAX_STEPS_REACHED, "max_steps_reached")
        except _End as end:
            return await self._finish(run, end)
        except Exception:
            await self._finish(run, _failed("internal_error"))
            raise

    async def _catalog(self, run: _Run) -> Dict[str, Skill]:
        """The Skills this person can run now."""
        role = run.authorization.role_for(run.principal.user_id)
        return {
            skill.id: skill
            for skill in await self.skill_service.list_skills(run.context)
            if skill.published is not None
            and skill.status is SkillStatus.ACTIVE
            and (
                not skill.published.definition.allowed_roles
                or role in skill.published.definition.allowed_roles
            )
        }

    async def _turn(self, run: _Run, catalog: Dict[str, Skill]) -> None:
        """One decision, and the Skill run it leads to."""
        decision = AgentDecision.parse(await self._ask_model(run, catalog))
        if decision is None:
            raise _failed("invalid_decision")
        if decision.action == "finish":
            if run.steps:
                raise _End(AgentRunStatus.SUCCEEDED)
            raise _failed("no_decision", "No skill of this company fits the request.")
        if decision.action == "ask":
            raise self._question(run, decision.question, [])

        skill = catalog.get(decision.skill_id)
        if skill is None:
            # Unknown, of another company, or not for this person: nothing runs.
            raise _failed("skill_not_available")
        inputs = self._inputs(run, skill, decision)
        if [skill.id, inputs] in run.started:
            # The model has nothing new to do. Never repeat an action.
            raise _End(AgentRunStatus.SUCCEEDED)
        run.started.append([skill.id, inputs])
        try:
            executed = await self.skill_execution_service.run(
                run.context,
                run.principal,
                skill.id,
                inputs,
                run.authorization,
                agent_run_id=run.id,
            )
        except (NotFoundError, SkillStateError) as exc:
            # Deleted or paused since the catalog was read.
            raise _failed("skill_not_available") from exc
        await self._observe(run, executed)

    def _inputs(self, run: _Run, skill: Skill, decision: AgentDecision) -> Dict[str, Any]:
        """The real input values, or a question about those that nobody gave."""
        declared = {item.name: item for item in skill.published.definition.inputs}
        given = {name: value for name, value in decision.inputs.items() if value not in (None, "")}
        if given.keys() - declared.keys():
            raise _failed("invalid_decision")
        texts = run.texts()
        asked = {name for name in declared if f"{skill.id}:{name}" in run.asked}
        unclear = []
        for name, value in list(given.items()):
            item = declared[name]
            if is_grounded(item, value, decision.evidence.get(name), texts, name in asked):
                continue
            del given[name]
            if item.required or name not in asked:
                unclear.append(name)
        try:
            inputs = coerce_inputs(
                skill.published.definition,
                {name: _reveal(value, run.private) for name, value in given.items()},
            )
        except SkillInputError as exc:
            unclear += [name for name in exc.missing + exc.invalid if name not in unclear]
        if not unclear:
            return inputs
        missing = [item for name, item in declared.items() if name in unclear]
        run.asked += [f"{skill.id}:{name}" for name in unclear if name not in asked]
        raise self._question(run, f"Please tell me: {'; '.join(map(_describe, missing))}.", missing)

    def _question(self, run: _Run, question: str, missing: List[SkillInput]) -> _End:
        if sum("question" in entry for entry in run.history) >= MAX_QUESTIONS:
            return _failed("too_many_questions", "The request is still unclear. Start a new one.")
        run.history.append({"question": question})
        return _End(
            AgentRunStatus.NEEDS_INPUT,
            "needs_input",
            question=_reveal(question, run.private),
            missing=missing,
        )

    async def _observe(self, run: _Run, executed: SkillRun) -> None:
        """Record what a Skill run did. Anything but success ends or pauses the Agent run."""
        succeeded = executed.status is SkillExecutionStatus.SUCCEEDED
        # A refusal and a pause carry no error kind of their own.
        kind = None if succeeded else executed.error_kind or executed.status.value
        run.steps.append(
            AgentStepOutcome(
                sequence=len(run.steps),
                skill_id=executed.skill_id,
                skill_name=executed.skill_name,
                status=executed.status,
                error_kind=kind,
                run_id=executed.id,
                reason=executed.reason,
                inputs=executed.inputs,
                outputs=executed.outputs,
            )
        )
        if executed.status is SkillExecutionStatus.APPROVAL_REQUIRED:
            raise _End(
                AgentRunStatus.APPROVAL_REQUIRED,
                kind,
                executed.reason,
                approval_id=executed.approval_id,
            )
        if not succeeded:
            refused = executed.status is SkillExecutionStatus.REFUSED
            raise _End(
                AgentRunStatus.REFUSED if refused else AgentRunStatus.FAILED, kind, executed.reason
            )
        run.history.append(
            {
                "skill": executed.skill_name,
                "status": executed.status.value,
                "outputs": await self._mask(run, executed.outputs),
            }
        )

    async def _ask_model(self, run: _Run, catalog: Dict[str, Skill]) -> Any:
        if not self._decision_enabled():
            raise _failed("agent_decision_unavailable")
        # shortcut: the whole catalog goes into every prompt, preselect by the goal when
        # companies have more skills than a small model can read (about 50).
        snapshot = [
            {
                "id": skill.id,
                "name": skill.name,
                "purpose": skill.purpose,
                "inputs": [
                    item.model_dump(exclude_defaults=True) | {"type": item.type}
                    for item in skill.published.definition.inputs
                ],
            }
            for skill in catalog.values()
        ]
        try:
            raw = await call_llm(
                self.llm_provider.propose_skill, run.masked_goal, snapshot, run.history
            )
        except Exception as exc:
            # A failed call can still be billed (#267). Anything but a provider error means
            # the reply itself was unusable, for example one with null content.
            await self._record_usage(run, succeeded=False)
            logger.warning(
                "agent_provider_failed tenant=%s reason=%s",
                run.context.tenant_id,
                type(exc).__name__,
            )
            if isinstance(exc, AiQuotaError):
                raise _failed("agent_ai_limit_reached") from exc
            if isinstance(exc, (LlmError, LlmConfigurationError)):
                raise _failed("agent_provider_unavailable") from exc
            raise _failed("invalid_decision") from exc
        await self._record_usage(run)
        return raw

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _enabled(self, context: TenantContext) -> bool:
        return self.capability_service is None or await self.capability_service.is_enabled(
            context.tenant_id, "agent_execution"
        )

    def _decision_enabled(self) -> bool:
        """Whether a provider that can choose Skills is really configured."""
        return (
            self.llm_provider is not None
            and isinstance(self.llm_provider, SkillSelectingLlm)
            and getattr(self.llm_provider, "skill_decision_capable", True)
        )

    async def _mask(self, run: _Run, value: Any) -> Any:
        """Replace personal data in a text, or in every text of nested values."""

        def mask(item: Any) -> Any:
            if isinstance(item, dict):
                return {key: mask(inner) for key, inner in item.items()}
            if isinstance(item, list):
                return [mask(inner) for inner in item]
            if isinstance(item, str):
                return self.pii_guard.pseudonymize(item, run.private)
            return item

        return await run_in_threadpool(mask, value)

    async def _claim(self, run: _Run) -> None:
        if not await self.run_repo.claim_agent_run(run.id, run.context.tenant_id):
            raise SkillStateError("This agent run is already being continued.")

    async def _record_usage(self, run: _Run, succeeded: bool = True) -> None:
        """Record LLM usage if the provider reported any (best effort)."""
        if self.observability_service is None:
            return
        usage = _current_llm_usage.get() or _current_llm_failed_usage.get()
        if usage is None:
            return
        record = build_llm_usage_record(
            usage,
            call_type=LLM_CALL_TYPE_PROPOSE_SKILL,
            succeeded=succeeded,
            tenant_id=run.context.tenant_id,
            request_id=request_id_var.get(),
            agent_run_id=run.id,
            principal_id=run.context.user_id,
        )
        await self.observability_service.record_llm_usage(record)

    # ------------------------------------------------------------------
    # Ends and pauses
    # ------------------------------------------------------------------
    async def _finish(self, run: _Run, end: _End) -> AgentExecutionResult:
        if end.status in _WAITING:
            if self.run_repo is not None and self.encryption_service is not None:
                sealed, _ = self.encryption_service.encrypt(run.state())
                await self.run_repo.create_agent_run_record(
                    await self._record(run, end, completed_at=None), sealed
                )
                return self._result(run, end)
            end = _failed(
                "resume_unavailable",
                "Runs that wait for a person require CONNECTOR_ENCRYPTION_KEY to be set.",
            )
        if self.observability_service is not None:
            try:
                await self.observability_service.record_agent_run(
                    await self._record(run, end, completed_at=datetime.now(timezone.utc))
                )
            except Exception:
                logger.warning("agent_run_trace_persistence_failed run_id=%s", run.id)
        return self._result(run, end)

    async def _record(
        self, run: _Run, end: _End, completed_at: Optional[datetime]
    ) -> AgentRunRecord:
        """What is stored in clear: no answers, reasons or outputs, and the goal masked."""
        goal = await run_in_threadpool(self.pii_guard.sanitize, run.goal)
        return AgentRunRecord(
            id=run.id,
            tenant_id=run.context.tenant_id,
            principal_id=run.context.user_id,
            goal=goal.sanitized_text,
            status=end.status.value,
            error_kind=end.error_kind,
            steps=[
                AgentRunRecordStep(
                    sequence=step.sequence,
                    skill_id=step.skill_id,
                    skill_name=step.skill_name,
                    status=step.status.value,
                    error_kind=step.error_kind,
                    run_id=step.run_id,
                )
                for step in run.steps
            ],
            created_at=run.started_at,
            started_at=run.started_at,
            completed_at=completed_at,
        )

    @staticmethod
    def _result(run: _Run, end: _End) -> AgentExecutionResult:
        return AgentExecutionResult(
            id=run.id,
            tenant_id=run.context.tenant_id,
            principal_id=run.context.user_id,
            goal=run.goal,
            status=end.status,
            steps=list(run.steps),
            error_kind=end.error_kind,
            approval_id=end.approval_id,
            reason=end.reason,
            question=end.question,
            missing_inputs=end.missing,
            created_at=run.started_at,
        )


# ----------------------------------------------------------------------
# Is a value really from the person or an earlier result?
# ----------------------------------------------------------------------
# Also with separators: 1,000,000 or 10,00,000.
_NUMBER = re.compile(r"(?<![\w.,-])-?(?:\d{1,3}(?:,\d{2,3})*,\d{3}|\d+)(?:\.\d+)?")


def is_grounded(
    item: SkillInput, value: Any, evidence: Optional[str], texts: List[str], asked: bool
) -> bool:
    """Whether the model took ``value`` from ``texts`` instead of making it up.

    Text and numbers have to stand there. A date, a choice and a yes or no may be a
    translation of what was said ("yesterday"); then the quoted words have to stand there.
    """
    if item.type == "boolean":
        words = ("yes", "true") if value in (True, "true") else ("no", "false")
        if asked and any(_said(word, texts) for word in words):
            return True
    elif item.type == "number" and _as_number(value) is not None:
        return any(
            float(found.replace(",", "")) == _as_number(value)
            for text in texts
            for found in _NUMBER.findall(text)
        )
    elif _said(str(value), texts) or _said(str(value).replace("_", " "), texts):
        return True
    return item.type in ("boolean", "date", "choice") and _said(evidence or "", texts)


def _as_number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _said(words: str, texts: List[str]) -> bool:
    """Whole words, in this order. Case and spacing do not matter."""
    wanted = " ".join(words.split()).casefold()
    if not wanted:
        return False
    pattern = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
    return any(pattern.search(" ".join(text.split()).casefold()) for text in texts)


def _reveal(value: Any, private: Dict[str, str]) -> Any:
    """Put the real values back in place of their placeholders."""
    if not isinstance(value, str):
        return value
    return re.sub(r"<[A-Z_]+_\d+>", lambda found: private.get(found[0], found[0]), value)


def _describe(item: SkillInput) -> str:
    kind = {
        "number": "a number",
        "date": "a date like 2026-01-31",
        "boolean": "yes or no",
        "choice": f"one of {', '.join(item.choices)}",
    }.get(item.type)
    return f"{item.label} ({kind})" if kind else item.label
