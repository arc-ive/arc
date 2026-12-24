"""Skill execution engine for Arc (controlled, deterministic, secure).

Implements the execution half of the Skills Engine (PRD 13, TRD 13/25,
ADR-001): a declared Skill becomes an executable workflow whose ONLY
action path is the existing ``ToolExecutionService``. This service is the
controlled boundary a future AI Agent will orchestrate; the Agent must
never bypass it, and it never bypasses the tool layer.

Execution flow (fail closed at every gate)::

    Trusted TenantContext (X-10) + skill:execute permission
        |
        v
    resolve Skill (tenant-scoped repository via SkillService)
        |
        v
    Skill executable? (status ACTIVE)          no -> FAILED/inactive_skill
        |
        v
    preconditions satisfied?                   no -> PRECONDITION_FAILED
        |
        v
    Skill.approval_required?                   yes -> APPROVAL_REQUIRED
        |                                            (an approval for exactly
        |                                             this run is requested,
        |                                             resume() spends it)
        v
    for each proposed tool call (in order):
        allowed by Skill.allowed_tools?         no  -> DENIED/disallowed_tool
        |
        v
    ToolExecutionService.execute_tool
        (platform registry + tool:execute + per-tool permissions +
         execution policy + human-approval policy + input schema +
         tenant-scoped audit record)
        |
        success -> record step outcome, continue
        controlled failure -> record safe error_kind, STOP (no later
                              step ever runs after a failure)
        |
        v
    SUCCEEDED (structured SkillExecutionResult)

Security invariants:

- **Single action boundary.** The engine holds NO tool registry and NO
  handlers. It cannot execute anything except by delegating to
  ``ToolExecutionService``, which enforces the platform whitelist,
  centralized RBAC, per-tool required permissions, execution policy,
  human-approval policy, input schemas, and audit recording for every
  call.
- ``Skill.allowed_tools`` is an ADDITIONAL restriction on top of RBAC —
  never a replacement. A caller holding every permission can still be
  denied by the Skill's declared tool set, and vice versa.
- Untrusted proposals only select registered tools. The proposed call
  list may come from a future LLM-driven Agent: LLM output is untrusted
  input, so proposals are validated structurally, matched against
  ``allowed_tools``, resolved through the platform registry, and can
  never name handlers, code, or arbitrary operations.
- Preconditions are deterministic label containment (the existing
  ``SkillService.preconditions_met`` primitive). No expression language,
  no ``eval``/``exec``, no dynamic evaluation of any kind.
- The tenant boundary comes exclusively from the trusted X-10
  ``TenantContext``. Request payloads, tool payloads, and proposed calls
  can never override it, and cross-tenant Skill resolution is impossible
  (the repository is queried with the context tenant only).
- Failures stop the workflow. No automatic retry, no partial-success
  invention: a failed or denied step terminates the execution and is
  reported in the structured result.
- **Resume position is server state.** A run that stops on an approval
  stores where it stopped in its own record. ``resume()`` starts from
  that record only, so a caller can neither skip steps nor claim steps
  that never ran.

Persistence note (V2-ADR-014, Issue #208): every ``execute()`` or
``resume()`` call produces exactly one ``skill_execution_records`` row — created after
skill resolution and updated with the terminal state via ``_finalize``.
All terminal outcomes persist (succeeded/denied/failed/
approval_required/precondition_failed, including capability-disabled).
Record persistence is best-effort and never alters the business result.
Tool-level audit rows ARE additionally persisted for every executed call
by ``ToolExecutionService``.
"""

import base64
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from arc.domain.models import (
    Skill,
    SkillExecutionRecord,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillExecutionStepOutcome,
    SkillStatus,
    TenantContext,
    ToolExecutionStatus,
    ToolRiskLevel,
)
from arc.repositories import SkillExecutionRecordRepository
from arc.security.authorization import AuthorizationService
from arc.security.models import AuthenticatedPrincipal
from arc.services.approvals import ApprovalError, ApprovalNotFoundError
from arc.services.skills import SkillService
from arc.services.tools import (
    ToolDeniedError,
    ToolExecutionError,
    ToolExecutionPolicyMode,
    ToolExecutionService,
    ToolNotFoundError,
    ToolValidationError,
    _summarize,
)

# Upper bound on proposed tool calls per execution. A Skill execution is
# a bounded, deterministic workflow — not an autonomous planning loop
# (explicitly out of scope until the Agent slice).
MAX_TOOL_CALLS = 10

# Safe, generic error kinds surfaced in structured results. Raw
# exceptions, policies, and internal details never cross this boundary;
# the precise denial reason for calls that reached the tool service is
# observable in the persisted ``tool_execution_records`` audit row.
_ERROR_INACTIVE_SKILL = "inactive_skill"
_ERROR_PRECONDITION_FAILED = "precondition_failed"
_ERROR_APPROVAL_REQUIRED = "approval_required"
_ERROR_DISALLOWED_TOOL = "disallowed_tool"
_ERROR_UNKNOWN_TOOL = "unknown_tool"
_ERROR_TOOL_DENIED = "tool_denied"
_ERROR_INVALID_INPUT = "invalid_input"
_ERROR_EXECUTION_FAILED = "execution_error"
_ERROR_CAPABILITY_DISABLED = "capability_disabled"
_ERROR_INVALID_APPROVAL = "invalid_approval"
_ERROR_INVALID_SKILL_INPUTS = "invalid_skill_inputs"

logger = logging.getLogger("arc.skill_execution")


class SkillExecutionService:
    """Controlled Skill execution on top of the existing foundations.

    Composes the existing ``SkillService`` (tenant-scoped resolution and
    the TRD 25 validation primitives) with the existing
    ``ToolExecutionService`` (the platform action boundary). The engine
    adds ONLY orchestration: ordering, gating, and structured outcomes.
    """

    def __init__(
        self,
        skill_service: SkillService,
        tool_service: ToolExecutionService,
        record_repo: Optional[SkillExecutionRecordRepository] = None,
        capability_service=None,
        approval_service=None,
    ):
        self.skill_service = skill_service
        self.tool_service = tool_service
        self.record_repo = record_repo
        self.capability_service = capability_service
        self.approval_service = approval_service

    async def execute(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        skill_id: str,
        tool_calls: List[Dict[str, Any]],
        satisfied_conditions: Iterable[str],
        authorization: AuthorizationService,
        *,
        skill_inputs: Optional[Dict[str, str]] = None,
        agent_run_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SkillExecutionResult:
        """Execute a Skill within the trusted tenant.

        Args:
            context: trusted X-10 ``TenantContext``; the sole tenant
                boundary. Caller-supplied tenant identifiers are never
                consulted.
            principal: authenticated principal from the validated JWT;
                attributes every delegated tool call.
            skill_id: identifier of the Skill to resolve within the
                trusted tenant.
            tool_calls: ordered proposed invocations, each
                ``{"tool_name": str, "input": dict}``. Proposals are
                untrusted input (they may originate from LLM output):
                they are validated structurally, checked against
                ``Skill.allowed_tools``, and executed exclusively through
                ``ToolExecutionService``.
            satisfied_conditions: asserted condition labels used for the
                deterministic precondition check.
            skill_inputs: values for the skill's declared inputs. Must
                supply every declared input and nothing undeclared;
                otherwise execution is refused before any tool call.
            authorization: the application ``AuthorizationService``,
                passed through to ``ToolExecutionService`` unchanged so
                per-tool authorization uses the single centralized matrix.
            agent_run_id: identifier of the parent agent run
                (V2-ADR-014). Set ONLY by ``AgentExecutionService``: it
                also marks the tool calls as made through the Agent,
                which relaxes ``tool:execute``, so request data must
                never reach it.
            idempotency_key: when provided, passed through to
                ToolExecutionService to prevent duplicate handler
                invocations for the same logical operation (V2-ADR-019).
                The key must be deterministic and unique per
                (tenant, event, tool, step). If a prior successful
                execution with the same key exists, the handler is
                skipped.

        Returns:
            A structured :class:`SkillExecutionResult`. Controlled
            failures (unmet preconditions, approval-gated Skills,
            disallowed/unknown/denied tools, invalid input, handler
            failure) are returned as terminal statuses — they are valid
            engine outcomes, not exceptions.

        Raises:
            NotFoundError: the Skill does not exist within the trusted
                tenant (cross-tenant Skills are indistinguishable from
                missing ones).
            ValueError: invalid tenant context or malformed request
                metadata (never a controlled outcome).
        """
        return await self._run(
            context,
            principal,
            skill_id,
            tool_calls,
            satisfied_conditions,
            authorization,
            skill_inputs=skill_inputs,
            agent_run_id=agent_run_id,
            idempotency_key=idempotency_key,
        )

    async def resume(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        approval_id: str,
        authorization: AuthorizationService,
        *,
        skill_id: Optional[str] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        satisfied_conditions: Iterable[str] = (),
        skill_inputs: Optional[Dict[str, str]] = None,
    ) -> SkillExecutionResult:
        """Continue the caller's own run that stopped on ``approval_id``.

        Everything that decides what runs next comes from the stored
        record: the skill, the position, the completed steps and whether
        an Agent started the run. The calls themselves are recovered from
        the record too. A caller may re-send them (the only way without
        an encryption key), but they must match the stored digest.

        Raises:
            ApprovalNotFoundError: the caller has no run stopped on this
                approval (unknown, cross-tenant, someone else's).
            NotFoundError: the Skill was deleted meanwhile.
            ValueError: invalid tenant context or malformed metadata, or
                the stored calls cannot be recovered and were not re-sent.
        """
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        record = None
        if self.record_repo is not None:
            record = await self.record_repo.find_paused(
                context.tenant_id, context.user_id, approval_id, skill_id
            )
        if record is None:
            raise ApprovalNotFoundError("No skill run is waiting on this approval")
        paused = json.loads(record.metadata_json)

        if tool_calls is None:
            try:
                stored = json.loads(
                    self.tool_service.encryption_service.decrypt(base64.b64decode(paused["run"]))
                )
            except Exception as exc:
                raise ValueError("Stored tool calls could not be recovered; resend them") from exc
            tool_calls = stored["tool_calls"]
            satisfied_conditions = stored["satisfied_conditions"]
            skill_inputs = stored["skill_inputs"]

        return await self._run(
            context,
            principal,
            record.skill_id,
            tool_calls,
            satisfied_conditions,
            authorization,
            skill_inputs=skill_inputs,
            agent_run_id=record.agent_run_id,
            paused=paused,
        )

    async def _run(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        skill_id: str,
        tool_calls: List[Dict[str, Any]],
        satisfied_conditions: Iterable[str],
        authorization: AuthorizationService,
        *,
        skill_inputs: Optional[Dict[str, str]] = None,
        agent_run_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        paused: Optional[Dict[str, Any]] = None,
    ) -> SkillExecutionResult:
        """Run a Skill from the start, or from a stored ``paused`` position."""
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")

        self._validate_proposed_calls(tool_calls)
        conditions = self._validated_conditions(satisfied_conditions)

        # Skill resolution comes first: the record carries a FK to the
        # skills table, so an unknown skill (404) cannot produce a row.
        skill = await self.skill_service.get_skill(context, skill_id)

        # Create the persistence record early so that every terminal
        # outcome after resolution is auditable.
        record_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        record = SkillExecutionRecord(
            id=record_id,
            tenant_id=context.tenant_id,
            skill_id=skill.id,
            skill_version=skill.version,
            principal_id=context.user_id,
            agent_run_id=agent_run_id,
            status=SkillExecutionStatus.FAILED,
            started_at=now,
        )
        await self._persist_record(record)

        try:
            # Platform capability gate (Issue #208): evaluated AFTER the
            # record exists so a disabled capability still persists a
            # terminal FAILED row for auditability.
            if self.capability_service is not None:
                if not await self.capability_service.is_enabled(
                    context.tenant_id, "skill_execution"
                ):
                    return await self._finalize(
                        record,
                        self._build_result(
                            context,
                            skill,
                            SkillExecutionStatus.FAILED,
                            error_kind=_ERROR_CAPABILITY_DISABLED,
                            steps=[],
                        ),
                    )

            if skill.status is not SkillStatus.ACTIVE:
                return await self._finalize(
                    record,
                    self._build_result(
                        context,
                        skill,
                        SkillExecutionStatus.FAILED,
                        error_kind=_ERROR_INACTIVE_SKILL,
                        steps=[],
                    ),
                )

            if not self.skill_service.preconditions_met(skill, conditions):
                return await self._finalize(
                    record,
                    self._build_result(
                        context,
                        skill,
                        SkillExecutionStatus.PRECONDITION_FAILED,
                        error_kind=_ERROR_PRECONDITION_FAILED,
                        steps=[],
                    ),
                )

            # Declared skill inputs must be supplied exactly: every declared
            # input present, nothing undeclared. Runs before any tool call.
            provided_inputs = self._validated_skill_inputs(skill_inputs)
            if not self.skill_service.skill_inputs_met(skill, provided_inputs):
                return await self._finalize(
                    record,
                    self._build_result(
                        context,
                        skill,
                        SkillExecutionStatus.FAILED,
                        error_kind=_ERROR_INVALID_SKILL_INPUTS,
                        steps=[],
                    ),
                )

            run = {
                "tool_calls": tool_calls,
                "satisfied_conditions": conditions,
                "skill_inputs": provided_inputs,
            }
            run_digest = self._run_digest(skill, run)
            skill_approval_name = f"skill:{skill.name}"[:255]

            if paused is None and skill.approval_required:
                approval_id = await self._request_skill_approval(
                    context, principal, skill, skill_approval_name, run, run_digest
                )
                self._store_position(record, approval_id, "skill", 0, [], run, run_digest)
                return await self._finalize(
                    record,
                    self._build_result(
                        context,
                        skill,
                        SkillExecutionStatus.APPROVAL_REQUIRED,
                        error_kind=_ERROR_APPROVAL_REQUIRED,
                        steps=[],
                        approval_id=approval_id,
                    ),
                )

            start = 0
            completed: List[SkillExecutionStepOutcome] = []
            tool_approval_id = None
            if paused is not None:
                try:
                    await self._accept_resume(
                        context, skill, skill_approval_name, tool_calls, run_digest, paused
                    )
                except ApprovalError as exc:
                    logger.warning(
                        "skill_resume_approval_rejected skill=%s tenant=%s reason=%s",
                        skill.id,
                        context.tenant_id,
                        type(exc).__name__,
                    )
                    return await self._finalize(
                        record,
                        self._build_result(
                            context,
                            skill,
                            SkillExecutionStatus.FAILED,
                            error_kind=_ERROR_INVALID_APPROVAL,
                            steps=[],
                        ),
                    )
                start = paused["step"]
                # Outputs are never stored, so earlier steps report an empty one.
                completed = [
                    SkillExecutionStepOutcome(
                        sequence=sequence,
                        tool_name=tool_name,
                        status=ToolExecutionStatus.SUCCESS,
                        tool_version=tool_version,
                        output={},
                    )
                    for sequence, (tool_name, tool_version) in enumerate(paused["completed"])
                ]
                if paused["gate"] == "tool":
                    tool_approval_id = paused["approval_id"]

            for sequence in range(start, len(tool_calls)):
                call = tool_calls[sequence]
                tool_name = call["tool_name"]
                tool_input = call.get("input", {})

                # Gate 1 — the Skill's own declared tool set.
                if not self.skill_service.is_tool_allowed(skill, tool_name):
                    return await self._finalize(
                        record,
                        self._stopped_result(
                            context,
                            skill,
                            SkillExecutionStatus.DENIED,
                            _ERROR_DISALLOWED_TOOL,
                            completed,
                            sequence,
                            tool_name,
                        ),
                    )

                # Gates 2..N — delegated to ToolExecutionService.
                # When resuming the approval-gated step, pass the approval_id
                # so the tool service atomically consumes it before executing.
                call_approval_id = tool_approval_id if sequence == start else None
                # Per-step idempotency key: when a webhook-level key is
                # provided, append the step index to distinguish individual
                # tool invocations within the same event.
                step_idempotency_key = None
                if idempotency_key is not None:
                    step_idempotency_key = f"{idempotency_key}:{sequence}"
                try:
                    executed = await self.tool_service.execute_tool(
                        context,
                        principal,
                        tool_name,
                        tool_input,
                        authorization,
                        approval_id=call_approval_id,
                        idempotency_key=step_idempotency_key,
                        via_agent=agent_run_id is not None,
                    )
                except ToolDeniedError as exc:
                    # If the tool service created a new approval (REQUIRE_HUMAN_APPROVAL
                    # policy on a later tool call), propagate the approval_id upward.
                    if exc.approval_id is not None:
                        self._store_position(
                            record, exc.approval_id, "tool", sequence, completed, run, run_digest
                        )
                        return await self._finalize(
                            record,
                            self._approval_required_result(
                                context,
                                skill,
                                completed,
                                sequence,
                                tool_name,
                                exc.approval_id,
                            ),
                        )
                    return await self._finalize(
                        record,
                        self._stopped_result(
                            context,
                            skill,
                            SkillExecutionStatus.FAILED,
                            _ERROR_TOOL_DENIED,
                            completed,
                            sequence,
                            tool_name,
                        ),
                    )
                except ToolNotFoundError:
                    return await self._finalize(
                        record,
                        self._stopped_result(
                            context,
                            skill,
                            SkillExecutionStatus.FAILED,
                            _ERROR_UNKNOWN_TOOL,
                            completed,
                            sequence,
                            tool_name,
                        ),
                    )
                except ToolValidationError:
                    return await self._finalize(
                        record,
                        self._stopped_result(
                            context,
                            skill,
                            SkillExecutionStatus.FAILED,
                            _ERROR_INVALID_INPUT,
                            completed,
                            sequence,
                            tool_name,
                        ),
                    )
                except ToolExecutionError:
                    return await self._finalize(
                        record,
                        self._stopped_result(
                            context,
                            skill,
                            SkillExecutionStatus.FAILED,
                            _ERROR_EXECUTION_FAILED,
                            completed,
                            sequence,
                            tool_name,
                        ),
                    )

                completed.append(
                    SkillExecutionStepOutcome(
                        sequence=sequence,
                        tool_name=tool_name,
                        status=ToolExecutionStatus.SUCCESS,
                        tool_version=executed.tool_version,
                        output=executed.output,
                    )
                )

            return await self._finalize(
                record,
                self._build_result(
                    context,
                    skill,
                    SkillExecutionStatus.SUCCEEDED,
                    error_kind=None,
                    steps=completed,
                ),
            )
        except Exception:
            # Unexpected failure AFTER the record exists (Issue #208):
            # persist a terminal FAILED row best-effort, then re-raise so
            # the API's generic 500 (never DB details) still applies. The
            # business exception remains authoritative; audit never masks it.
            record.status = SkillExecutionStatus.FAILED
            record.completed_at = datetime.now(timezone.utc)
            record.failure_code = _ERROR_EXECUTION_FAILED
            record.failure_message = _ERROR_EXECUTION_FAILED
            record.result_summary = f"status={SkillExecutionStatus.FAILED.value} steps=0"
            await self._update_record(record)
            raise

    # -- internals -----------------------------------------------------

    @staticmethod
    def _run_digest(skill: Skill, run: Dict[str, Any]) -> str:
        """Bind an approval or a stored position to one exact run of one Skill version."""
        # A Skill can start requiring approval without a new version, and a
        # run stopped before that has not passed the new gate.
        binding = {
            "skill_id": skill.id,
            "skill_version": skill.version,
            "approval_required": skill.approval_required,
        }
        return hashlib.sha256(
            json.dumps(
                {**binding, **run},
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()

    async def _request_skill_approval(
        self,
        context: TenantContext,
        principal: AuthenticatedPrincipal,
        skill: Skill,
        approval_name: str,
        run: Dict[str, Any],
        run_digest: str,
    ) -> Optional[str]:
        """Ask a second person to approve this exact run of the Skill.

        Separate from any tool approval: a gated tool inside the Skill
        still asks for its own. The ``skill:`` name can never match a
        registered tool, so neither approval can be spent as the other.
        """
        if self.approval_service is None:
            return None
        # Summarized per call so a long first input cannot hide a later call.
        summary = "; ".join(
            f"{call['tool_name'][:255]} {_summarize(call.get('input', {}))}"
            for call in run["tool_calls"]
        )
        if run["skill_inputs"]:
            summary = f"{summary}; skill inputs {_summarize(run['skill_inputs'])}"
        return await self.approval_service.record_required_approval(
            tenant_id=context.tenant_id,
            requester_user_id=principal.user_id,
            tool_name=approval_name,
            tool_version=skill.version,
            risk_level=(skill.risk or ToolRiskLevel.HIGH).value,
            input_summary=summary,
            arguments_digest=run_digest,
        )

    def _store_position(
        self,
        record: SkillExecutionRecord,
        approval_id: Optional[str],
        gate: str,
        step: int,
        completed: List[SkillExecutionStepOutcome],
        run: Dict[str, Any],
        run_digest: str,
    ) -> None:
        """Put everything ``resume()`` needs on the record of a paused run."""
        if approval_id is None:
            return
        position = {
            "approval_id": approval_id,
            "gate": gate,
            "step": step,
            "completed": [[done.tool_name, done.tool_version] for done in completed],
            "run_digest": run_digest,
        }
        # Raw inputs are only ever stored encrypted. Without a key the caller re-sends them.
        encryption_service = self.tool_service.encryption_service
        if encryption_service is not None:
            try:
                ciphertext, _ = encryption_service.encrypt(json.dumps(run, default=str))
                position["run"] = base64.b64encode(ciphertext).decode("ascii")
            except Exception:
                logger.warning("skill_run_input_not_stored record_id=%s", record.id)
        record.metadata_json = json.dumps(position)

    async def _accept_resume(
        self,
        context: TenantContext,
        skill: Skill,
        approval_name: str,
        tool_calls: List[Dict[str, Any]],
        run_digest: str,
        paused: Dict[str, Any],
    ) -> None:
        """Refuse a resume unless its approval still covers this exact run.

        A skill approval is consumed here, before any step. A tool
        approval is consumed by ``ToolExecutionService`` at its step.
        Raises an :class:`ApprovalError`; callers must not execute any
        tool afterwards.
        """
        if self.approval_service is None:
            raise ApprovalError("approval verification unavailable")
        if run_digest != paused["run_digest"]:
            raise ApprovalError("the run differs from the one that was stopped")
        if paused["gate"] == "skill":
            await self.approval_service.consume_approval(
                context, paused["approval_id"], approval_name, skill.version, run_digest
            )
            return
        # A tool that no longer asks for approval would never consume it, so a
        # resume could be replayed without end.
        tool = self.tool_service.registry.get(tool_calls[paused["step"]]["tool_name"])
        if (
            tool is None
            or tool.execution_policy.mode is not ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL
        ):
            raise ApprovalError("the stopped step no longer requires approval")

    async def _persist_record(self, record: SkillExecutionRecord) -> None:
        """Best-effort record persistence. Failures are logged, not raised."""
        if self.record_repo is None:
            return
        try:
            await self.record_repo.create_record(record)
        except Exception:
            logger.warning(
                "skill_execution_record_create_failed record_id=%s tenant=%s skill_id=%s",
                record.id,
                record.tenant_id,
                record.skill_id,
                exc_info=True,
            )

    async def _finalize(
        self, record: SkillExecutionRecord, result: SkillExecutionResult
    ) -> SkillExecutionResult:
        """Update the persistence record with terminal state and return."""
        record.status = result.status
        record.completed_at = datetime.now(timezone.utc)
        if result.error_kind:
            record.failure_code = result.error_kind
            record.failure_message = result.error_kind
        # PII-safe result summary: only status and step count, never raw output.
        step_count = len(result.steps)
        record.result_summary = f"status={result.status.value} steps={step_count}"
        await self._update_record(record)
        result.agent_run_id = record.agent_run_id
        return result

    async def _update_record(self, record: SkillExecutionRecord) -> None:
        """Best-effort record update. Failures are logged, not raised."""
        if self.record_repo is None:
            return
        try:
            await self.record_repo.update_record(record)
        except Exception:
            logger.warning(
                "skill_execution_record_update_failed record_id=%s tenant=%s skill_id=%s",
                record.id,
                record.tenant_id,
                record.skill_id,
                exc_info=True,
            )

    @staticmethod
    def _validate_proposed_calls(tool_calls: List[Dict[str, Any]]) -> None:
        """Structurally validate proposed tool calls before any execution."""
        if not isinstance(tool_calls, list) or not tool_calls:
            raise ValueError("At least one proposed tool call is required")
        if len(tool_calls) > MAX_TOOL_CALLS:
            raise ValueError(f"A Skill execution accepts at most {MAX_TOOL_CALLS} tool calls")
        for index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                raise ValueError(f"Tool call {index} must be an object")
            unknown = set(call) - {"tool_name", "input"}
            if unknown:
                raise ValueError(
                    f"Tool call {index} has unknown fields: {sorted(unknown)}. "
                    "Each tool call accepts only 'tool_name' and 'input'."
                )
            tool_name = call.get("tool_name")
            if not isinstance(tool_name, str) or not tool_name:
                raise ValueError(f"Tool call {index} requires a non-empty tool_name")
            tool_input = call.get("input", {})
            if not isinstance(tool_input, dict):
                raise ValueError(f"Tool call {index} input must be an object")

    @staticmethod
    def _validated_skill_inputs(skill_inputs) -> Dict[str, str]:
        """Validate the shape of supplied skill inputs (not the declaration)."""
        if skill_inputs is None:
            return {}
        if not isinstance(skill_inputs, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in skill_inputs.items()
        ):
            raise ValueError("skill_inputs must be an object mapping input names to strings")
        return dict(skill_inputs)

    @staticmethod
    def _validated_conditions(satisfied_conditions: Iterable[str]) -> List[str]:
        """Validate and materialize the asserted condition labels."""
        if satisfied_conditions is None:
            return []
        conditions = list(satisfied_conditions)
        if not all(isinstance(condition, str) for condition in conditions):
            raise ValueError("Satisfied conditions must be a list of strings")
        return conditions

    def _stopped_result(
        self,
        context: TenantContext,
        skill: Skill,
        status: SkillExecutionStatus,
        error_kind: str,
        completed: List[SkillExecutionStepOutcome],
        failed_sequence: int,
        failed_tool_name: str,
    ) -> SkillExecutionResult:
        """Build the terminal result for an execution stopped at one step.

        Steps before the failure are preserved; the failed step is
        recorded with its safe error kind; steps after it never ran.
        """
        steps = list(completed)
        steps.append(
            SkillExecutionStepOutcome(
                sequence=failed_sequence,
                tool_name=failed_tool_name,
                status=ToolExecutionStatus.FAILED,
                error_kind=error_kind,
            )
        )
        return self._build_result(context, skill, status, error_kind=error_kind, steps=steps)

    def _approval_required_result(
        self,
        context: TenantContext,
        skill: Skill,
        completed: List[SkillExecutionStepOutcome],
        failed_sequence: int,
        failed_tool_name: str,
        approval_id: str,
    ) -> SkillExecutionResult:
        """Build an APPROVAL_REQUIRED result carrying the approval_id.

        Steps before the approval gate are preserved (they already
        succeeded). The approval-gated step is recorded as
        APPROVAL_REQUIRED so the caller knows which step needs human
        approval. The ``approval_id`` is carried in the result for
        downstream propagation.
        """
        steps = list(completed)
        steps.append(
            SkillExecutionStepOutcome(
                sequence=failed_sequence,
                tool_name=failed_tool_name,
                status=ToolExecutionStatus.FAILED,
                error_kind=_ERROR_APPROVAL_REQUIRED,
            )
        )
        result = self._build_result(
            context,
            skill,
            SkillExecutionStatus.APPROVAL_REQUIRED,
            error_kind=_ERROR_APPROVAL_REQUIRED,
            steps=steps,
            approval_id=approval_id,
        )
        return result

    @staticmethod
    def _build_result(
        context: TenantContext,
        skill: Skill,
        status: SkillExecutionStatus,
        error_kind: Optional[str],
        steps: List[SkillExecutionStepOutcome],
        *,
        approval_id: Optional[str] = None,
    ) -> SkillExecutionResult:
        """Assemble the structured execution result.

        ``principal_id`` is the authenticated user carried by the trusted
        context, consistent with the Approved Context Contract and
        ``IntelligenceAnswer`` conventions.
        """
        return SkillExecutionResult(
            id=str(uuid.uuid4()),
            tenant_id=context.tenant_id,
            principal_id=context.user_id,
            skill_id=skill.id,
            skill_name=skill.name,
            skill_version=skill.version,
            status=status,
            steps=steps,
            error_kind=error_kind,
            approval_id=approval_id,
        )
