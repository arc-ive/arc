"""Skill execution engine tests (real PostgreSQL, real ToolExecutionService).

The engine is security-sensitive: these tests prove that every proposed
tool call is gated by ``Skill.allowed_tools`` FIRST and then executed
EXCLUSIVELY through ``ToolExecutionService`` (platform whitelist,
centralized RBAC, per-tool permissions, execution/approval policy, input
schemas, tenant-scoped audit records). The engine holds no registry and
no handlers; failures stop the workflow; the tenant boundary always comes
from the trusted X-10 ``TenantContext``.
"""

import uuid

import pytest
from pydantic import BaseModel, ConfigDict

from arc.db.connection import NotFoundError
from arc.domain.models import (
    ApprovalStatus,
    Skill,
    SkillExecutionStatus,
    SkillStatus,
    Tenant,
    TenantContext,
    ToolExecutionStatus,
    UserRole,
)
from arc.repositories.approvals import PostgreSQLApprovalRequestRepository
from arc.repositories.skill_execution import PostgreSQLSkillExecutionRecordRepository
from arc.repositories.skills import PostgreSQLSkillRepository
from arc.repositories.tools import PostgreSQLToolExecutionRepository
from arc.security.authorization import TOOL_EXECUTE, AuthorizationService
from arc.security.encryption import EncryptionService
from arc.security.models import ApplicationRole, AuthenticatedPrincipal, Permission
from arc.services.approvals import ApprovalNotFoundError, HumanApprovalService
from arc.services.skill_execution import MAX_TOOL_CALLS, SkillExecutionService
from arc.services.skills import SkillService
from arc.services.tools import (
    SERVICE_HEALTH_TOOL,
    ToolAuditPolicy,
    ToolDefinition,
    ToolExecutionPolicy,
    ToolExecutionPolicyMode,
    ToolExecutionService,
    ToolRegistry,
    ToolRiskLevel,
)

RESTART_PERMISSION = Permission(resource="tool", action="restart")


class EchoInput(BaseModel):
    """Permissive input model for the deterministic echo test tool."""

    model_config = ConfigDict(extra="allow")


def _unique(prefix: str) -> str:
    """Return a unique identifier for test data."""
    return f"skill-exec-{prefix}-{uuid.uuid4().hex[:10]}"


def _context(tenant_id: str, user_id: str = "user-1") -> TenantContext:
    return TenantContext(
        tenant_id=tenant_id,
        tenant_name="Skill Execution Tenant",
        user_id=user_id,
        role=UserRole.MEMBER,
    )


def _principal(user_id: str = "user-1") -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(user_id=user_id)


def _authorization(user_id: str = "user-1") -> AuthorizationService:
    return AuthorizationService({user_id: ApplicationRole.OPERATIONS_USER})


async def _build_environment(repositories, db):
    """Wire the real service stack plus controlled test tools.

    Returns everything a test needs: the engine under test, the tool
    audit repository (to prove delegation produces real records), a fresh
    tenant with its trusted context, and the shared handler-call log.
    """
    tenant_repo, _, _ = repositories
    tenant = await tenant_repo.create(Tenant(id=_unique("tenant"), name="Skill Execution"))

    calls: list = []

    def _echo_handler(input_data, tenant_id):
        calls.append(("echo_tool", dict(input_data), tenant_id))
        return {"tenant_id": tenant_id, "echo": input_data}

    def _restricted_handler(input_data, tenant_id):
        calls.append(("restricted_tool", dict(input_data), tenant_id))
        return {"tenant_id": tenant_id, "ok": True}

    def _denied_handler(input_data, tenant_id):
        calls.append(("denied_tool", dict(input_data), tenant_id))
        return {"tenant_id": tenant_id}

    def _gated_handler(input_data, tenant_id):
        calls.append(("gated_tool", dict(input_data), tenant_id))
        return {"tenant_id": tenant_id}

    def _failing_handler(input_data, tenant_id):
        calls.append(("failing_tool", dict(input_data), tenant_id))
        raise RuntimeError("simulated handler crash")

    def _tool(name, *, permissions=None, policy=None, handler=None):
        return ToolDefinition(
            name=name,
            version="1",
            description=f"Deterministic {name} test tool",
            input_model=EchoInput,
            output_model=EchoInput,
            required_permissions=frozenset(permissions or {TOOL_EXECUTE}),
            risk_level=ToolRiskLevel.LOW,
            execution_policy=policy or ToolExecutionPolicy(),
            audit_policy=ToolAuditPolicy(record_summary_only=True),
            handler=handler or (lambda input_data, tenant_id: {"tenant_id": tenant_id}),
        )

    registry = ToolRegistry(
        {
            "check_service_health": SERVICE_HEALTH_TOOL,
            "echo_tool": _tool("echo_tool", handler=_echo_handler),
            "restricted_tool": _tool(
                "restricted_tool",
                permissions={TOOL_EXECUTE, RESTART_PERMISSION},
                handler=_restricted_handler,
            ),
            "denied_tool": _tool(
                "denied_tool", policy=ToolExecutionPolicy(ToolExecutionPolicyMode.DENY)
            ),
            "gated_tool": _tool(
                "gated_tool",
                policy=ToolExecutionPolicy(ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL),
                handler=_gated_handler,
            ),
            "failing_tool": _tool("failing_tool", handler=_failing_handler),
        }
    )

    skill_repo = PostgreSQLSkillRepository(db)
    skill_service = SkillService(skill_repo)
    record_repo = PostgreSQLToolExecutionRepository(db)
    tool_service = ToolExecutionService(registry, record_repo)
    engine = SkillExecutionService(skill_service=skill_service, tool_service=tool_service)

    context = _context(tenant.id)
    return {
        "engine": engine,
        "skill_service": skill_service,
        "tool_service": tool_service,
        "registry": registry,
        "record_repo": record_repo,
        "tenant": tenant,
        "context": context,
        "principal": _principal(),
        "authorization": _authorization(),
        "calls": calls,
    }


async def _create_skill(env, **overrides) -> Skill:
    """Create a persisted Skill owned by the environment's tenant."""
    values = {
        "id": "unassigned",
        "tenant_id": "placeholder",
        "name": _unique("skill"),
        "purpose": "Recover a degraded service",
        "allowed_tools": ["check_service_health", "echo_tool"],
    }
    values.update(overrides)
    return await env["skill_service"].create_skill(env["context"], Skill(**values))


def _call(tool_name, **input_fields):
    """Build one proposed tool call."""
    return {"tool_name": tool_name, "input": input_fields}


# ---------------------------------------------------------------------------
# Successful execution
# ---------------------------------------------------------------------------


async def test_successful_execution_returns_structured_result(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.SUCCEEDED
    assert result.error_kind is None
    assert result.tenant_id == env["tenant"].id
    assert result.principal_id == "user-1"
    assert result.skill_id == skill.id
    assert [step.tool_name for step in result.steps] == ["check_service_health"]
    assert result.steps[0].status is ToolExecutionStatus.SUCCESS
    assert result.steps[0].tool_version == "1"
    assert result.steps[0].output["tenant_id"] == env["tenant"].id


async def test_successful_execution_produces_real_tool_audit_record(repositories, db):
    """Prove delegation: the audit row comes from ToolExecutionService."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("echo_tool", marker="m1")],
        [],
        env["authorization"],
    )

    records = await env["record_repo"].list_for_tenant(env["tenant"].id)
    assert len(records) == 1
    assert records[0].tool_name == "echo_tool"
    assert records[0].user_id == "user-1"
    assert records[0].status is ToolExecutionStatus.SUCCESS


async def test_multi_step_execution_runs_in_declared_order(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("echo_tool", marker="first"), _call("echo_tool", marker="second")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.SUCCEEDED
    assert [step.output["echo"]["marker"] for step in result.steps] == ["first", "second"]
    assert [step.sequence for step in result.steps] == [0, 1]
    assert [(name, payload["marker"]) for name, payload, _ in env["calls"]] == [
        ("echo_tool", "first"),
        ("echo_tool", "second"),
    ]


# ---------------------------------------------------------------------------
# Resolution and executability gates
# ---------------------------------------------------------------------------


async def test_unknown_skill_raises_not_found(repositories, db):
    env = await _build_environment(repositories, db)

    with pytest.raises(NotFoundError):
        await env["engine"].execute(
            env["context"],
            env["principal"],
            "missing-skill-id",
            [_call("check_service_health")],
            [],
            env["authorization"],
        )


async def test_cross_tenant_skill_is_indistinguishable_from_missing(repositories, db):
    env = await _build_environment(repositories, db)
    tenant_repo, _, _ = repositories
    other_tenant = await tenant_repo.create(Tenant(id=_unique("other-tenant"), name="Other"))
    other_context = _context(other_tenant.id, user_id="user-2")
    foreign = await env["skill_service"].create_skill(
        other_context,
        Skill(id="unassigned", tenant_id="placeholder", name=_unique("skill"), purpose="p"),
    )

    with pytest.raises(NotFoundError):
        await env["engine"].execute(
            env["context"],
            env["principal"],
            foreign.id,
            [_call("check_service_health")],
            [],
            env["authorization"],
        )
    assert env["calls"] == []


async def test_inactive_skill_fails_closed_without_execution(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, status=SkillStatus.INACTIVE)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "inactive_skill"
    assert result.steps == []
    assert env["calls"] == []
    assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []


# ---------------------------------------------------------------------------
# Preconditions (deterministic label containment)
# ---------------------------------------------------------------------------


async def test_unmet_precondition_blocks_before_any_tool_call(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, preconditions=["service_health_degraded"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.PRECONDITION_FAILED
    assert result.error_kind == "precondition_failed"
    assert result.steps == []
    assert env["calls"] == []
    assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []


async def test_satisfied_preconditions_allow_execution(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, preconditions=["service_health_degraded"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        ["service_health_degraded", "extra_unrelated_condition"],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# Approval requirements (fail closed, structured escalation state)
# ---------------------------------------------------------------------------


async def test_approval_required_skill_never_executes_anything(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, approval_required=True)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.APPROVAL_REQUIRED
    assert result.error_kind == "approval_required"
    assert result.steps == []
    assert env["calls"] == []
    assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []


async def test_human_approval_policy_tool_fails_closed_inside_skill(repositories, db):
    """A gated tool inside an approval-free Skill still fails closed."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, allowed_tools=["check_service_health", "gated_tool"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("gated_tool")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "tool_denied"
    assert result.steps[-1].error_kind == "tool_denied"
    assert "gated_tool" not in [name for name, _, _ in env["calls"]]


# ---------------------------------------------------------------------------
# Tool boundary enforcement (allowed_tools AND RBAC AND policy)
# ---------------------------------------------------------------------------


async def test_disallowed_registered_tool_denied_before_tool_service(repositories, db):
    """allowed_tools is enforced BEFORE the platform registry is consulted."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, allowed_tools=["check_service_health"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health"), _call("echo_tool", marker="never")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.DENIED
    assert result.error_kind == "disallowed_tool"
    assert len(result.steps) == 2
    assert result.steps[0].status is ToolExecutionStatus.SUCCESS
    assert result.steps[1].error_kind == "disallowed_tool"
    # The disallowed proposal never reached any handler...
    assert env["calls"] == []
    # ...and exactly one delegated (audited) attempt was made.
    assert len(await env["record_repo"].list_for_tenant(env["tenant"].id)) == 1


async def test_arbitrary_proposal_names_are_denied(repositories, db):
    """Untrusted proposals can only ever select declared tools."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    for malicious in ("eval", "exec", "__import__", "os.system", "../../etc/passwd"):
        result = await env["engine"].execute(
            env["context"],
            env["principal"],
            skill.id,
            [_call(malicious)],
            [],
            env["authorization"],
        )
        assert result.status is SkillExecutionStatus.DENIED
        assert result.steps[-1].error_kind == "disallowed_tool"
    assert env["calls"] == []


async def test_empty_allowed_tools_allows_nothing(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, allowed_tools=[])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.DENIED
    assert result.steps[-1].error_kind == "disallowed_tool"


async def test_tool_permission_requirement_still_applies_inside_skill(repositories, db):
    """allowed_tools NEVER replaces centralized per-tool RBAC."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, allowed_tools=["check_service_health", "restricted_tool"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("restricted_tool")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "tool_denied"
    assert env["calls"] == []  # the restricted handler never ran

    records = await env["record_repo"].list_for_tenant(env["tenant"].id)
    assert len(records) == 1
    assert records[0].authorization_outcome.value == "denied"


async def test_deny_policy_tool_is_refused_inside_skill(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, allowed_tools=["check_service_health", "denied_tool"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("denied_tool")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "tool_denied"
    assert "denied_tool" not in [name for name, _, _ in env["calls"]]


async def test_unknown_but_declared_tool_stops_workflow(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, allowed_tools=["check_service_health", "ghost_tool"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("ghost_tool")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.steps[-1].error_kind == "unknown_tool"
    # The unknown-tool refusal produced a controlled audit record.
    assert len(await env["record_repo"].list_for_tenant(env["tenant"].id)) == 1


async def test_invalid_tool_input_stops_workflow(repositories, db):
    """check_service_health accepts no parameters; extra input fails."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health", unexpected="value")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.steps[-1].error_kind == "invalid_input"
    assert env["calls"] == []


async def test_handler_failure_stops_workflow(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(
        env,
        allowed_tools=[
            "check_service_health",
            "failing_tool",
            "echo_tool",
        ],
    )

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [
            _call("check_service_health"),
            _call("failing_tool"),
            _call("echo_tool", marker="must-never-run"),
        ],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "execution_error"
    assert [step.status for step in result.steps] == [
        ToolExecutionStatus.SUCCESS,
        ToolExecutionStatus.FAILED,
    ]
    assert result.steps[-1].error_kind == "execution_error"
    assert "echo_tool" not in [name for name, _, _ in env["calls"]]


# ---------------------------------------------------------------------------
# Tenant isolation
# ---------------------------------------------------------------------------


async def test_trusted_tenant_context_cannot_be_overridden(repositories, db):
    """Payload tenant hints never override the trusted context tenant."""
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("echo_tool", tenant_id="tenant-B")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.SUCCEEDED
    step_output = result.steps[0].output
    assert step_output["tenant_id"] == env["tenant"].id
    assert step_output["echo"]["tenant_id"] == "tenant-B"  # inert request data


async def test_invalid_tenant_context_fails_closed(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    with pytest.raises(ValueError, match="Invalid tenant context"):
        await env["engine"].execute(
            None,
            env["principal"],
            skill.id,
            [_call("check_service_health")],
            [],
            env["authorization"],
        )


# ---------------------------------------------------------------------------
# Malformed proposals fail closed (ValueError), before any execution
# ---------------------------------------------------------------------------


async def test_malformed_proposals_raise_value_error(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)
    engine = env["engine"]

    malformed_calls = [
        ([], "proposed tool call is required"),
        ("not-a-list", "proposed tool call is required"),
        ([_call("check_service_health")] * (MAX_TOOL_CALLS + 1), "at most"),
        (["not-an-object"], "must be an object"),
        ([{"input": {}}], "tool_name"),
        ([{"tool_name": ""}], "tool_name"),
        ([{"tool_name": "echo_tool", "input": "not-an-object"}], "input"),
        ([{"tool_name": "check_service_health", "parameters": {}}], "unknown fields"),
    ]
    for tool_calls, fragment in malformed_calls:
        with pytest.raises(ValueError, match=fragment):
            await engine.execute(
                env["context"],
                env["principal"],
                skill.id,
                tool_calls,
                [],
                env["authorization"],
            )
    assert env["calls"] == []


# ---------------------------------------------------------------------------
# Per-tool-call approval flow (REQUIRE_HUMAN_APPROVAL inside non-approval Skill)
# ---------------------------------------------------------------------------


async def _build_environment_with_approval(repositories, db):
    """The real stack plus the real approval service and skill run records."""
    env = await _build_environment(repositories, db)
    approval_service = HumanApprovalService(PostgreSQLApprovalRequestRepository(db))
    env["tool_service"].approval_service = approval_service
    env["tool_service"].encryption_service = EncryptionService()
    env["engine"] = SkillExecutionService(
        skill_service=env["skill_service"],
        tool_service=env["tool_service"],
        approval_service=approval_service,
        record_repo=PostgreSQLSkillExecutionRecordRepository(db),
    )
    env["approval_service"] = approval_service
    return env


async def _start(env, skill, calls, **kwargs):
    return await env["engine"].execute(
        env["context"], env["principal"], skill.id, calls, [], env["authorization"], **kwargs
    )


async def _decide(env, approval_id, decision=ApprovalStatus.APPROVED):
    await env["approval_service"].decide_request(
        env["context"], "approver-1", approval_id, decision
    )


async def _resume(env, approval_id, **kwargs):
    return await env["engine"].resume(
        env["context"], env["principal"], approval_id, env["authorization"], **kwargs
    )


async def _approvals(env):
    rows, _ = await env["approval_service"].list_requests_paginated(env["context"], 100, 0)
    return rows


async def test_gated_tool_creates_approval_and_returns_id(repositories, db):
    """A gated tool inside a non-approval-required Skill creates an approval
    and returns the approval_id in the result."""
    env = await _build_environment_with_approval(repositories, db)
    skill = await _create_skill(env, allowed_tools=["check_service_health", "gated_tool"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("gated_tool")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.APPROVAL_REQUIRED
    assert result.error_kind == "approval_required"
    assert result.approval_id is not None
    assert result.approval_id.startswith("appr-")
    assert len(result.steps) == 1
    assert result.steps[0].error_kind == "approval_required"
    # Handler must NOT have run.
    assert env["calls"] == []
    # Exactly one pending approval was created.
    assert len(await _approvals(env)) == 1


async def test_resume_continues_after_the_completed_steps(repositories, db):
    """The approval ID alone resumes the run, and finished steps never run twice."""
    env = await _build_environment_with_approval(repositories, db)
    skill = await _create_skill(env, allowed_tools=["echo_tool", "gated_tool"])
    initial = await _start(
        env, skill, [_call("echo_tool", marker="a"), _call("gated_tool", marker="b")]
    )
    assert initial.status is SkillExecutionStatus.APPROVAL_REQUIRED
    await _decide(env, initial.approval_id)

    resumed = await _resume(env, initial.approval_id)

    assert resumed.status is SkillExecutionStatus.SUCCEEDED
    assert [(step.sequence, step.tool_name) for step in resumed.steps] == [
        (0, "echo_tool"),
        (1, "gated_tool"),
    ]
    assert [(name, payload) for name, payload, _ in env["calls"]] == [
        ("echo_tool", {"marker": "a"}),
        ("gated_tool", {"marker": "b"}),
    ]


async def test_consumed_approval_cannot_be_replayed(repositories, db):
    """Replaying a consumed approval_id fails at the ToolExecutionService level."""
    env = await _build_environment_with_approval(repositories, db)
    skill = await _create_skill(env, allowed_tools=["gated_tool"])
    initial = await _start(env, skill, [_call("gated_tool")])
    await _decide(env, initial.approval_id)

    first = await _resume(env, initial.approval_id)
    assert first.status is SkillExecutionStatus.SUCCEEDED

    replay = await _resume(env, initial.approval_id)
    assert replay.status is SkillExecutionStatus.FAILED
    assert replay.error_kind == "tool_denied"
    assert len(env["calls"]) == 1  # Handler must not have run again.


async def test_agent_propagates_approval_id(repositories, db):
    """Approval_id is propagated from SkillExecutionResult to AgentExecutionResult."""
    from unittest.mock import MagicMock

    from arc.services.agent import AgentExecutionService
    from arc.services.llm import SkillSelectingLlm

    env = await _build_environment_with_approval(repositories, db)
    skill = await _create_skill(env, allowed_tools=["gated_tool"])

    # Create a mock LLM provider that returns a decision for the gated tool.
    mock_llm = MagicMock(spec=SkillSelectingLlm)
    mock_llm.skill_decision_capable = True
    mock_llm.propose_skill.return_value = {
        "skill_id": skill.id,
        "tool_calls": [_call("gated_tool")],
        "satisfied_preconditions": [],
    }

    agent_service = AgentExecutionService(
        skill_service=env["skill_service"],
        skill_execution_service=env["engine"],
        llm_provider=mock_llm,
    )

    result = await agent_service.run(
        env["context"],
        env["principal"],
        "test goal",
        env["authorization"],
    )

    assert result.status.value == "approval_required"
    assert result.approval_id is not None
    assert result.approval_id.startswith("appr-")
    assert len(result.steps) == 1
    assert result.steps[0].status.value == "approval_required"


async def test_employee_reaches_allow_tools_through_the_agent_only(repositories, db):
    """agent:execute replaces tool:execute for ALLOW tools inside an Agent run,
    and nowhere else."""
    from unittest.mock import MagicMock

    from arc.services.agent import AgentExecutionService
    from arc.services.llm import SkillSelectingLlm
    from arc.services.tools import ToolDeniedError

    env = await _build_environment_with_approval(repositories, db)
    env["authorization"] = AuthorizationService({"user-1": ApplicationRole.EMPLOYEE})
    skill = await _create_skill(env, allowed_tools=["echo_tool", "restricted_tool", "gated_tool"])
    llm = MagicMock(spec=SkillSelectingLlm)
    llm.skill_decision_capable = True
    agent = AgentExecutionService(
        skill_service=env["skill_service"],
        skill_execution_service=env["engine"],
        llm_provider=llm,
    )

    async def _run(tool_name):
        decision = {
            "skill_id": skill.id,
            "tool_calls": [_call(tool_name)],
            "satisfied_preconditions": [],
        }
        llm.propose_skill.side_effect = [decision, None]
        return await agent.run(env["context"], env["principal"], "goal", env["authorization"])

    assert (await _run("echo_tool")).status.value == "succeeded"
    assert len(env["calls"]) == 1

    # Another declared permission is still required, and a gated tool keeps
    # its full requirement: denied, without even an approval request.
    for tool_name in ("restricted_tool", "gated_tool"):
        result = await _run(tool_name)
        assert result.status.value == "failed"
        assert result.approval_id is None
    assert await _approvals(env) == []

    # The same principal outside an Agent run is refused.
    direct = await _start(env, skill, [_call("echo_tool")])
    assert direct.error_kind == "tool_denied"
    with pytest.raises(ToolDeniedError):
        await env["tool_service"].execute_tool(
            env["context"], env["principal"], "echo_tool", {}, env["authorization"]
        )
    assert len(env["calls"]) == 1


async def test_non_string_precondition_labels_rejected(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    with pytest.raises(ValueError, match="list of strings"):
        await env["engine"].execute(
            env["context"],
            env["principal"],
            skill.id,
            [_call("check_service_health")],
            ["ok", 42],
            env["authorization"],
        )
    assert env["calls"] == []


# ---------------------------------------------------------------------------
# Declared skill inputs (Issue #241)
# ---------------------------------------------------------------------------


async def test_missing_declared_inputs_refused(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, inputs=["incident_description"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "invalid_skill_inputs"
    assert env["calls"] == []


async def test_unexpected_inputs_refused(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env)

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
        skill_inputs={"surprise": "x"},
    )

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "invalid_skill_inputs"
    assert env["calls"] == []


async def test_declared_inputs_accepted(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, inputs=["incident_description", "severity_level"])

    result = await env["engine"].execute(
        env["context"],
        env["principal"],
        skill.id,
        [_call("check_service_health")],
        [],
        env["authorization"],
        skill_inputs={"incident_description": "outage", "severity_level": "high"},
    )

    assert result.status is SkillExecutionStatus.SUCCEEDED
    assert [step.tool_name for step in result.steps] == ["check_service_health"]


async def test_malformed_skill_inputs_raise_value_error(repositories, db):
    env = await _build_environment(repositories, db)
    skill = await _create_skill(env, inputs=["incident_description"])

    with pytest.raises(ValueError, match="skill_inputs must be an object"):
        await env["engine"].execute(
            env["context"],
            env["principal"],
            skill.id,
            [_call("check_service_health")],
            [],
            env["authorization"],
            skill_inputs=["not-a-dict"],
        )
    assert env["calls"] == []


# ---------------------------------------------------------------------------
# Skill-level approval and resume verification
# ---------------------------------------------------------------------------


async def _stopped_gated_skill(env, *calls):
    """Start an approval_required Skill and return it with its approval ID."""
    skill = await _create_skill(
        env, approval_required=True, allowed_tools=["echo_tool", "gated_tool"]
    )
    result = await _start(env, skill, list(calls) or [_call("echo_tool", marker="mine")])
    assert result.status is SkillExecutionStatus.APPROVAL_REQUIRED
    assert result.approval_id is not None
    assert env["calls"] == []
    return skill, result.approval_id


async def test_approved_skill_runs_exactly_once(repositories, db):
    """The Skill's own approval covers one run, even with no gated tool in it."""
    env = await _build_environment_with_approval(repositories, db)
    skill, approval_id = await _stopped_gated_skill(
        env, _call("echo_tool", marker="x" * 900), _call("echo_tool", marker="last")
    )
    (approval,) = await _approvals(env)
    assert approval.id == approval_id
    assert approval.tool_name == f"skill:{skill.name}"
    assert approval.skill_id == skill.id
    # The approver sees every call, however long the first one is.
    assert '"last"' in approval.input_summary

    await _decide(env, approval_id)
    resumed = await _resume(env, approval_id)
    assert resumed.status is SkillExecutionStatus.SUCCEEDED
    assert len(env["calls"]) == 2

    replay = await _resume(env, approval_id)
    assert replay.status is SkillExecutionStatus.FAILED
    assert replay.error_kind == "invalid_approval"
    assert len(env["calls"]) == 2


async def test_skill_approval_does_not_approve_a_gated_tool(repositories, db):
    """The two gates stay separate: the tool inside asks for its own approval."""
    env = await _build_environment_with_approval(repositories, db)
    _, skill_approval = await _stopped_gated_skill(env, _call("gated_tool"))
    await _decide(env, skill_approval)

    second = await _resume(env, skill_approval)
    assert second.status is SkillExecutionStatus.APPROVAL_REQUIRED
    assert second.approval_id != skill_approval
    assert env["calls"] == []

    await _decide(env, second.approval_id)
    assert (await _resume(env, second.approval_id)).status is SkillExecutionStatus.SUCCEEDED
    assert len(env["calls"]) == 1


async def test_requester_cannot_approve_their_own_skill_run(repositories, db):
    from arc.services.approvals import ApprovalSelfDecisionError

    env = await _build_environment_with_approval(repositories, db)
    _, approval_id = await _stopped_gated_skill(env)

    with pytest.raises(ApprovalSelfDecisionError):
        await env["approval_service"].decide_request(
            env["context"], "user-1", approval_id, ApprovalStatus.APPROVED
        )


@pytest.mark.parametrize("state", ["pending", "rejected", "expired"])
async def test_unusable_approval_refused(repositories, db, state):
    env = await _build_environment_with_approval(repositories, db)
    _, approval_id = await _stopped_gated_skill(env)
    if state == "rejected":
        await _decide(env, approval_id, ApprovalStatus.REJECTED)
    if state == "expired":
        await _decide(env, approval_id)
        async with db._connection_pool.acquire() as conn:
            await conn.execute(
                "UPDATE approval_requests SET created_at = NOW() - INTERVAL '25 hours', "
                "expires_at = NOW() - INTERVAL '1 hour' WHERE id = $1",
                approval_id,
            )

    result = await _resume(env, approval_id)

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "invalid_approval"
    assert env["calls"] == []


async def test_approval_without_own_stopped_run_is_not_found(repositories, db):
    """Fabricated, cross-tenant, another user's, another skill's: one answer."""
    env = await _build_environment_with_approval(repositories, db)
    _, approval_id = await _stopped_gated_skill(env)
    await _decide(env, approval_id)
    tenant_repo, _, _ = repositories
    other = await tenant_repo.create(Tenant(id=_unique("tenant"), name="Other"))
    before = len(await _approvals(env))

    attempts = [
        (env["context"], "user-1", "fabricated", None),
        (_context(other.id), "user-1", approval_id, None),
        (_context(env["tenant"].id, "user-2"), "user-2", approval_id, None),
        (env["context"], "user-1", approval_id, "another-skill"),
    ]
    for context, user_id, candidate, skill_id in attempts:
        with pytest.raises(ApprovalNotFoundError):
            await env["engine"].resume(
                context,
                _principal(user_id),
                candidate,
                _authorization(user_id),
                skill_id=skill_id,
            )

    assert env["calls"] == []
    # Resume must never mint an approval for an invalid ID.
    assert len(await _approvals(env)) == before


@pytest.mark.parametrize(
    "calls",
    [
        [{"tool_name": "gated_tool", "input": {}}],
        [{"tool_name": "echo_tool", "input": {"marker": "other"}}],
        [{"tool_name": "echo_tool", "input": {"marker": "mine"}}] * 2,
    ],
    ids=["other-tool", "other-arguments", "extra-call"],
)
async def test_resent_calls_must_match_the_stopped_run(repositories, db, calls):
    env = await _build_environment_with_approval(repositories, db)
    _, approval_id = await _stopped_gated_skill(env)
    await _decide(env, approval_id)

    refused = await _resume(env, approval_id, tool_calls=calls)
    assert refused.status is SkillExecutionStatus.FAILED
    assert refused.error_kind == "invalid_approval"
    assert env["calls"] == []

    # The refusal did not spend the approval.
    accepted = await _resume(
        env, approval_id, tool_calls=[_call("echo_tool", marker="mine")], skill_inputs={}
    )
    assert accepted.status is SkillExecutionStatus.SUCCEEDED


async def test_calls_must_be_resent_without_an_encryption_key(repositories, db):
    env = await _build_environment_with_approval(repositories, db)
    env["tool_service"].encryption_service = None
    _, approval_id = await _stopped_gated_skill(env)
    await _decide(env, approval_id)

    with pytest.raises(ValueError, match="resend"):
        await _resume(env, approval_id)
    resumed = await _resume(env, approval_id, tool_calls=[_call("echo_tool", marker="mine")])
    assert resumed.status is SkillExecutionStatus.SUCCEEDED


async def test_skill_gated_after_the_stop_refuses_the_resume(repositories, db):
    """A run stopped before the Skill required approval has not passed that gate."""
    env = await _build_environment_with_approval(repositories, db)
    skill = await _create_skill(env, allowed_tools=["gated_tool"])
    initial = await _start(env, skill, [_call("gated_tool")])
    await _decide(env, initial.approval_id)
    skill.approval_required = True
    await env["skill_service"].update_skill(env["context"], skill)

    result = await _resume(env, initial.approval_id)

    assert result.error_kind == "invalid_approval"
    assert env["calls"] == []


async def test_resume_without_verification_service_fails_closed(repositories, db):
    """An unwired approval service cannot silently skip resume verification."""
    env = await _build_environment_with_approval(repositories, db)
    _, approval_id = await _stopped_gated_skill(env)
    await _decide(env, approval_id)
    env["engine"].approval_service = None

    result = await _resume(env, approval_id)

    assert result.status is SkillExecutionStatus.FAILED
    assert result.error_kind == "invalid_approval"
    assert env["calls"] == []
