"""Run a published Skill definition, step by step, with a trace a person can read.

The engine compares values and fills texts; it never acts itself. Every action goes through
``ToolExecutionService``, which authorizes, limits, asks for approval and records the call.

A run is one row, stored as failed before anything happens, so a crash never looks like
success. When a person has to approve something the run stops, and its values are stored
encrypted. Only the person who started it can continue it, from that record alone, with the
version it started with. Texts that are stored in the trace pass the PII guard first; the
person who started the run sees the real values in the response.
"""

import base64
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Optional

from starlette.concurrency import run_in_threadpool

from arc.domain.models import (
    ApprovalStatus,
    SkillExecutionStatus,
    SkillRun,
    SkillRunStep,
    SkillStatus,
    SkillStepStatus,
    TenantContext,
)
from arc.domain.skill_definition import SkillDefinition
from arc.repositories.skills import SkillStateError
from arc.security.authorization import AuthorizationService
from arc.security.models import AuthenticatedPrincipal
from arc.services.approvals import ApprovalError
from arc.services.pii import PiiGuardError, PiiGuardService
from arc.services.skill_evaluation import EvaluationError, as_text, coerce_inputs, fill, holds
from arc.services.skills import SkillService
from arc.services.tools import (
    ToolDeniedError,
    ToolExecutionError,
    ToolExecutionPolicyMode,
    ToolExecutionService,
    ToolNotFoundError,
    ToolValidationError,
    redact,
)

logger = logging.getLogger("arc.services.skill_execution")

MAX_DETAIL = 500
_HIDDEN = "[hidden]"

_CLOSED = {
    ApprovalStatus.REJECTED: "The request was rejected.",
    ApprovalStatus.EXPIRED: "Nobody decided on the request in time.",
}


class _Stop(Exception):
    """Ends the run at the current step."""

    def __init__(self, status: SkillExecutionStatus, error_kind: Optional[str], reason: str):
        super().__init__(reason)
        self.status, self.error_kind, self.reason = status, error_kind, reason


class _Pause(Exception):
    def __init__(self, approval_id: str, reason: str):
        super().__init__(reason)
        self.approval_id, self.reason = approval_id, reason


@dataclass
class _Session:
    """What one call of ``run`` or ``resume`` works with."""

    context: TenantContext
    principal: AuthenticatedPrincipal
    authorization: AuthorizationService
    run: SkillRun
    definition: SkillDefinition
    values: dict[str, Any]
    idempotency_key: Optional[str] = None
    #: The step a decided approval belongs to, and that approval while it can be used.
    resumed_at: Optional[int] = None
    approval_id: Optional[str] = None
    #: Text of an approval step that the next tool's own approval stands for.
    approval_message: Optional[str] = None
    guarded: dict[str, str] = field(default_factory=dict)


class SkillExecutionService:
    def __init__(
        self,
        skill_service: SkillService,
        tool_service: ToolExecutionService,
        run_repo,
        pii_guard: PiiGuardService,
        capability_service=None,
        approval_service=None,
    ):
        self.skill_service = skill_service
        self.tool_service = tool_service
        self.run_repo = run_repo
        self.pii_guard = pii_guard
        self.capability_service = capability_service
        self.approval_service = approval_service

    async def run(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        skill_id: str,
        inputs: dict[str, Any],
        authorization: AuthorizationService,
        *,
        agent_run_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SkillRun:
        """Run the published version. Every outcome of a started run is a returned status.

        ``agent_run_id`` relaxes ``tool:execute`` for harmless tools, so only the agent service
        may set it. With an ``idempotency_key`` a repeated run does not repeat its actions.

        Raises ``NotFoundError``, ``SkillStateError`` when the Skill cannot run at all, and
        ``SkillInputError`` when the inputs do not fit.
        """
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        skill = await self.skill_service.get_skill(context, skill_id)
        if skill.published is None:
            raise SkillStateError("This skill has no published version yet.")
        if skill.status is not SkillStatus.ACTIVE:
            raise SkillStateError(f"This skill is {skill.status.value}.")
        definition = skill.published.definition
        values = {"inputs": coerce_inputs(definition, inputs), "steps": {}}

        run = SkillRun(
            id=str(uuid.uuid4()),
            tenant_id=context.tenant_id,
            skill_id=skill.id,
            skill_name=skill.name,
            version=skill.published.version,
            started_by=context.user_id,
            started_at=datetime.now(timezone.utc),
            error_kind="interrupted",
            steps=[
                SkillRunStep(
                    id=step.id,
                    kind=step.kind,
                    title=step.title,
                    sources=[source.model_dump() for source in step.sources],
                )
                for step in definition.steps
            ],
            inputs=values["inputs"],
            agent_run_id=agent_run_id,
        )
        session = _Session(
            context, principal, authorization, run, definition, values, idempotency_key
        )
        await self.run_repo.create(await self._masked(session))
        return await self._advance(session, 0)

    async def resume(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        run_id: str,
        authorization: AuthorizationService,
        *,
        agent_run_id: Optional[str] = None,
    ) -> SkillRun:
        """Continue the caller's own run after somebody decided.

        Raises ``NotFoundError`` for a run the caller did not start, and ``SkillStateError``
        when it cannot continue now.
        """
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        run = await self.run_repo.get(run_id, context.tenant_id, started_by=context.user_id)
        if run.status is not SkillExecutionStatus.APPROVAL_REQUIRED:
            raise SkillStateError("This run is not waiting for an approval.")
        if run.agent_run_id != agent_run_id:
            raise SkillStateError("This run is part of an agent run. Continue that one.")
        try:
            request = await self.approval_service.get_request(context, run.approval_id)
        except ApprovalError as exc:
            raise SkillStateError("The approval of this run cannot be read.") from exc
        decision = request.status
        if decision is ApprovalStatus.PENDING:
            raise SkillStateError("Nobody has decided on this request yet.")
        if decision is ApprovalStatus.APPROVED and request.expires_at <= datetime.now(timezone.utc):
            decision = ApprovalStatus.EXPIRED
        if decision not in _CLOSED:
            skill = await self.skill_service.get_skill(context, run.skill_id)
            if skill.status is not SkillStatus.ACTIVE:
                raise SkillStateError(f"This skill is {skill.status.value}.")
        version = await self.skill_service.get_version(context, run.skill_id, run.version)

        if not await self.run_repo.claim_paused(run.id, context.tenant_id, context.user_id):
            raise SkillStateError("This run is already being continued.")
        session = _Session(context, principal, authorization, run, version.definition, {})
        run.status, run.error_kind, run.reason = SkillExecutionStatus.FAILED, "interrupted", None
        run.approval_id, state, run.state = None, run.state, None
        if decision in _CLOSED:
            return await self._finish(
                session,
                SkillExecutionStatus.REFUSED,
                f"approval_{decision.value}",
                _CLOSED[decision],
            )
        try:
            stored = json.loads(
                self.tool_service.encryption_service.decrypt(base64.b64decode(state))
            )
        except Exception:
            logger.warning("skill_run_state_unreadable run=%s", run.id)
            return await self._finish(
                session,
                SkillExecutionStatus.FAILED,
                "resume_unavailable",
                "The stored values of this run cannot be read. Start it again.",
            )
        session.values = stored["values"]
        run.inputs = session.values["inputs"]
        session.resumed_at = stored["step"]
        session.approval_message = stored["message"]
        # Two runs can ask for the very same action and share one request. It lets one of
        # them act; the other asks again.
        if decision is ApprovalStatus.APPROVED:
            session.approval_id = request.id
        return await self._advance(session, session.resumed_at)

    async def resume_for_agent(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        agent_run_id: str,
        authorization: AuthorizationService,
    ) -> SkillRun:
        """Continue the Skill run that an Agent run of the caller waits for."""
        run_id = await self.run_repo.find_paused_of_agent(
            agent_run_id, context.tenant_id, context.user_id
        )
        return await self.resume(
            context, principal, run_id, authorization, agent_run_id=agent_run_id
        )

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------
    async def _advance(self, session: _Session, start: int) -> SkillRun:
        index = None
        try:
            await self._may_run(session)
            for index in range(start, len(session.definition.steps)):
                await self._step(session, index)
            index = None
            self._conclude(session)
        except _Pause as pause:
            return await self._pause(session, index, pause)
        except _Stop as stop:
            return await self._finish(session, stop.status, stop.error_kind, stop.reason, index)
        except EvaluationError as exc:
            return await self._finish(
                session, SkillExecutionStatus.FAILED, "missing_value", str(exc), index
            )
        except Exception:
            await self._finish(
                session,
                SkillExecutionStatus.FAILED,
                "internal_error",
                "Something went wrong on our side.",
                index,
            )
            raise
        return await self._finish(session, SkillExecutionStatus.SUCCEEDED)

    async def _may_run(self, session: _Session) -> None:
        if self.capability_service is not None and not await self.capability_service.is_enabled(
            session.context.tenant_id, "skill_execution"
        ):
            raise _Stop(
                SkillExecutionStatus.FAILED,
                "capability_disabled",
                "Running skills is switched off for this company.",
            )
        roles = session.definition.allowed_roles
        if roles and session.authorization.role_for(session.principal.user_id) not in roles:
            raise _Stop(
                SkillExecutionStatus.DENIED, "role_not_allowed", "Your role may not run this skill."
            )

    async def _step(self, session: _Session, index: int) -> None:
        step, trace, values = (
            session.definition.steps[index],
            session.run.steps[index],
            session.values,
        )
        # A step that somebody approved is not asked again whether it applies.
        if index != session.resumed_at and not holds(step.when, values, _today()):
            trace.status = SkillStepStatus.SKIPPED
            return
        if step.kind == "check":
            if not holds(step.require, values, _today()):
                raise _Stop(
                    SkillExecutionStatus.REFUSED, None, as_text(fill(step.otherwise, values))
                )
        elif step.kind == "decide":
            chosen = next(
                (case.value for case in step.cases if holds(case.when, values, _today())),
                step.default,
            )
            value = fill(chosen, values)
            values["steps"][step.id] = {"value": value}
            trace.detail = as_text(value)[:MAX_DETAIL]
        elif step.kind == "approval":
            await self._approve(session, index)
            return
        else:
            await self._call_tool(session, index)
        trace.status = SkillStepStatus.DONE

    async def _approve(self, session: _Session, index: int) -> None:
        step, trace, run = session.definition.steps[index], session.run.steps[index], session.run
        message = as_text(fill(step.message, session.values))
        trace.detail = message[:MAX_DETAIL]
        name = f"skill:{run.skill_name}"[:255]
        digest = hashlib.sha256(
            json.dumps(
                [run.id, run.skill_id, run.version, step.id, message, session.values],
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()
        if index == session.resumed_at and session.approval_id:
            try:
                await self.approval_service.consume_approval(
                    session.context, session.approval_id, name, str(run.version), digest
                )
            except ApprovalError as exc:
                raise _Stop(
                    SkillExecutionStatus.FAILED,
                    "invalid_approval",
                    "The approval is no longer valid.",
                ) from exc
            trace.status = SkillStepStatus.DONE
            return
        if self._next_asks_itself(session, index):
            # The tool's own request is bound to its exact arguments, so it is the one to ask.
            session.approval_message = message
            trace.status = SkillStepStatus.WAITING
            return
        self._needs_encryption()
        approval_id = await self.approval_service.record_required_approval(
            tenant_id=run.tenant_id,
            requester_user_id=run.started_by,
            tool_name=name,
            tool_version=str(run.version),
            risk_level="high",
            input_summary=redact(message),
            arguments_digest=digest,
        )
        if approval_id is None:
            raise _Stop(
                SkillExecutionStatus.FAILED,
                "approval_unavailable",
                "The request could not be stored.",
            )
        raise _Pause(approval_id, message)

    def _next_asks_itself(self, session: _Session, index: int) -> bool:
        """Whether the next step that applies is a tool that asks for approval on its own."""
        for step in session.definition.steps[index + 1 :]:
            if holds(step.when, session.values, _today()):
                return step.kind == "tool" and self._is_gated(step.tool)
        return False

    def _is_gated(self, tool_name: str) -> bool:
        tool = self.tool_service.registry.get(tool_name)
        return (
            tool is not None
            and tool.execution_policy.mode is ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL
        )

    def _needs_encryption(self) -> None:
        """Nobody is asked to approve a run that could not continue afterwards."""
        if self.tool_service.encryption_service is None:
            raise _Stop(
                SkillExecutionStatus.FAILED,
                "resume_unavailable",
                "Runs that need an approval require CONNECTOR_ENCRYPTION_KEY to be set.",
            )

    async def _call_tool(self, session: _Session, index: int) -> None:
        step, trace, run = session.definition.steps[index], session.run.steps[index], session.run
        approval_id = session.approval_id if index == session.resumed_at else None
        if approval_id is not None:
            # An approval step just before was decided with this same request.
            for earlier in run.steps[:index]:
                if earlier.status is SkillStepStatus.WAITING:
                    earlier.status = SkillStepStatus.DONE
        elif self._is_gated(step.tool):
            self._needs_encryption()
        key = session.idempotency_key
        try:
            result = await self.tool_service.execute_tool(
                session.context,
                session.principal,
                step.tool,
                fill(step.input, session.values),
                session.authorization,
                approval_id=approval_id,
                idempotency_key=f"{key}:{step.id}" if key else None,
                via_agent=run.agent_run_id is not None,
                approval_message=session.approval_message,
            )
        except ToolDeniedError as exc:
            if exc.approval_id:
                raise _Pause(
                    exc.approval_id, session.approval_message or f"{step.title} needs an approval."
                ) from exc
            raise _Stop(
                SkillExecutionStatus.DENIED, "tool_denied", f"You may not use the tool {step.tool}."
            ) from exc
        except ToolNotFoundError as exc:
            raise _Stop(
                SkillExecutionStatus.FAILED, "unknown_tool", f"There is no tool named {step.tool}."
            ) from exc
        except ToolValidationError as exc:
            raise _Stop(
                SkillExecutionStatus.FAILED,
                "invalid_input",
                f"The tool {step.tool} did not accept its input.",
            ) from exc
        except ToolExecutionError as exc:
            raise _Stop(
                SkillExecutionStatus.FAILED, "execution_error", f"The tool {step.tool} failed."
            ) from exc
        session.approval_message = None
        session.values["steps"][step.id] = result.output
        trace.detail = _readable(result.output)
        trace.status = SkillStepStatus.DONE
        # Something happened outside: a crash after this must not hide it.
        await self._save(session)

    def _conclude(self, session: _Session) -> None:
        for condition in session.definition.verify:
            if not holds([condition], session.values, _today()):
                raise _Stop(
                    SkillExecutionStatus.FAILED,
                    "verification_failed",
                    f"The final check on {condition.left} did not hold.",
                )
        session.run.outputs = {
            name: fill(text, session.values) for name, text in session.definition.outputs.items()
        }

    # ------------------------------------------------------------------
    # Ends and pauses
    # ------------------------------------------------------------------
    async def _pause(self, session: _Session, index: int, pause: _Pause) -> SkillRun:
        run = session.run
        state = json.dumps(
            {"step": index, "values": session.values, "message": session.approval_message},
            default=str,
        )
        ciphertext, _ = self.tool_service.encryption_service.encrypt(state)
        run.steps[index].status = SkillStepStatus.WAITING
        run.status, run.error_kind = SkillExecutionStatus.APPROVAL_REQUIRED, None
        run.reason, run.approval_id = pause.reason, pause.approval_id
        run.state = base64.b64encode(ciphertext).decode()
        await self._save(session)
        return run

    async def _finish(
        self,
        session: _Session,
        status: SkillExecutionStatus,
        error_kind: Optional[str] = None,
        reason: Optional[str] = None,
        index: Optional[int] = None,
    ) -> SkillRun:
        """End the run. ``index`` is the step that ended it, if one did."""
        run = session.run
        ended = (
            SkillStepStatus.REFUSED
            if status in (SkillExecutionStatus.REFUSED, SkillExecutionStatus.DENIED)
            else SkillStepStatus.FAILED
        )
        for step in run.steps:
            if step.status is SkillStepStatus.WAITING:
                step.status = ended if ended is SkillStepStatus.REFUSED else SkillStepStatus.PENDING
        if index is not None:
            step = run.steps[index]
            step.status, step.detail, step.error_kind = ended, reason, error_kind
        run.status, run.error_kind, run.reason = status, error_kind, reason
        run.finished_at = datetime.now(timezone.utc)
        await self._save(session)
        return run

    async def _save(self, session: _Session) -> None:
        await self.run_repo.save(await self._masked(session))

    async def _masked(self, session: _Session) -> SkillRun:
        return await run_in_threadpool(self._storable, session.run, session.guarded)

    def _storable(self, run: SkillRun, known: dict[str, str]) -> SkillRun:
        """A copy of the run without secrets or personal data."""

        def clean(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: clean(item) for key, item in value.items()}
            if isinstance(value, list):
                return [clean(item) for item in value]
            if not isinstance(value, str) or not value:
                return value
            if value not in known:
                try:
                    known[value] = self.pii_guard.sanitize(value).sanitized_text
                except PiiGuardError:
                    known[value] = _HIDDEN
            return known[value]

        return replace(
            run,
            reason=clean(redact(run.reason)),
            inputs=clean(redact(run.inputs)),
            outputs=clean(redact(run.outputs)),
            steps=[replace(step, detail=clean(redact(step.detail))) for step in run.steps],
        )

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    async def get_run(
        self, context: TenantContext, run_id: str, started_by: Optional[str] = None
    ) -> SkillRun:
        return await self.run_repo.get(run_id, context.tenant_id, started_by)

    async def list_runs(
        self,
        context: TenantContext,
        limit: int,
        offset: int,
        skill_id: Optional[str] = None,
        started_by: Optional[str] = None,
    ) -> tuple:
        return await self.run_repo.list_paginated(
            context.tenant_id, limit, offset, skill_id, started_by
        )


def _today():
    return datetime.now(timezone.utc).date()


def _readable(output: dict[str, Any]) -> Optional[str]:
    """A tool's output as one line. The company's own id says nothing to the reader."""
    parts = [f"{key}: {as_text(value)}" for key, value in output.items() if key != "tenant_id"]
    return ", ".join(parts)[:MAX_DETAIL] or None
