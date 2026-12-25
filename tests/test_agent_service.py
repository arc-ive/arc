"""Agent orchestration: it acts only through ``SkillExecutionService``.

Its decisions are bounded and fail closed, and model output can never
influence the trusted ``TenantContext``.
"""

import uuid
from collections import deque
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from skill_support import build_engine, definition, publish_skill, tool_step

from arc.domain.models import AgentRunStatus, SkillExecutionStatus, SkillStatus
from arc.repositories.observability import PostgreSQLObservabilityRepository
from arc.repositories.tools import PostgreSQLToolExecutionRepository
from arc.services.agent import MAX_AGENT_STEPS, AgentExecutionService
from arc.services.llm import DeterministicLlmProvider
from arc.services.observability import ObservabilityService
from arc.services.pii import PiiGuardConfig, PiiGuardService

GATED = definition(tool_step("pay", input={"order": "A-1"}))
FAILING = definition(tool_step("boom", input={"order": "A-1"}))


async def _build_environment(repositories, db, observability_service=None):
    """The real stack plus a scripted model: ``queue`` holds its next answers."""
    engine = await build_engine(db, repositories)
    queue: deque = deque()
    provider_calls: list = []

    def _script(goal, catalog):
        provider_calls.append({"goal": goal, "catalog": [dict(item) for item in catalog]})
        return queue.popleft() if queue else None

    agent = AgentExecutionService(
        skill_service=engine.skills,
        skill_execution_service=engine.engine,
        llm_provider=DeterministicLlmProvider(skill_decision_script=_script),
        observability_service=observability_service,
    )
    return {
        "agent": agent,
        "engine": engine,
        "skill_service": engine.skills,
        "record_repo": PostgreSQLToolExecutionRepository(db),
        "provider_calls": provider_calls,
        "queue": queue,
        "tenant": engine.tenant,
        "context": engine.context,
        "principal": engine.principal,
        "authorization": engine.authorization,
    }


async def _create_skill(env, content=None, **options):
    return await publish_skill(env["skill_service"], env["context"], content, **options)


def _decision(skill_id, **inputs):
    return {"skill_id": skill_id, "inputs": inputs}


class TestCapabilityGate:
    async def test_unarmed_default_provider_fails_closed(self, repositories, db):
        env = await _build_environment(repositories, db)
        env["agent"].llm_provider = DeterministicLlmProvider()  # unarmed default

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "agent_decision_unavailable"
        assert result.steps == []
        assert env["provider_calls"] == []
        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_non_skill_selecting_provider_fails_closed(self, repositories, db):
        env = await _build_environment(repositories, db)

        class CompletionOnlyProvider:
            def complete(self, prompt: str) -> str:
                return "text"

        env["agent"].llm_provider = CompletionOnlyProvider()

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "agent_decision_unavailable"
        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_capability_denial_takes_precedence_over_provider(self, repositories, db):
        """Issue #228: the two causes stay distinguishable; gate order wins."""
        from unittest.mock import AsyncMock

        env = await _build_environment(repositories, db)
        env["agent"].llm_provider = DeterministicLlmProvider()  # unarmed default
        denying = AsyncMock()
        denying.is_enabled.return_value = False
        env["agent"].capability_service = denying

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "agent_capability_unavailable"


class TestProviderFailure:
    """Issue #216: provider outage is a controlled failure with a trace."""

    @pytest.mark.parametrize(
        "error",
        [
            "LlmError",
            "LlmRetryableError",
            "LlmConfigurationError",
        ],
    )
    async def test_provider_error_returns_controlled_failure(self, repositories, db, error):
        import arc.services.llm as llm_module

        exc_class = getattr(llm_module, error)

        class _ExplodingProvider:
            skill_decision_capable = True

            def propose_skill(self, goal, catalog):
                raise exc_class("connection refused")

        env = await _build_environment_with_observability(repositories, db)
        env["agent"].llm_provider = _ExplodingProvider()

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "agent_provider_unavailable"
        assert result.steps == []

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].error_kind == "agent_provider_unavailable"

    async def test_null_content_is_an_unusable_decision_with_a_trace(self, repositories, db):
        """A provider may answer 200 with ``content: null``."""
        from arc.services.llm import OpenRouterProvider

        provider = OpenRouterProvider(api_key="test-key", model="test-model")
        provider._post = lambda *args, **kwargs: None
        env = await _build_environment_with_observability(repositories, db)
        await _create_skill(env)
        env["agent"].llm_provider = provider

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "invalid_decision"
        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert [trace.error_kind for trace in traces] == ["invalid_decision"]


class TestBoundedOrchestration:
    async def test_success_then_provider_decline_is_succeeded(self, repositories, db):
        env = await _build_environment(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.SUCCEEDED
        assert result.error_kind is None
        assert len(result.steps) == 1
        assert result.steps[0].skill_id == skill.id
        assert result.steps[0].status is SkillExecutionStatus.SUCCEEDED
        assert len(env["provider_calls"]) == 2  # one decision + one decline
        records = await env["record_repo"].list_for_tenant(env["tenant"].id)
        assert len(records) == 1  # real delegated tool execution audited

    async def test_three_successful_decisions_reach_hard_bound(self, repositories, db):
        env = await _build_environment(repositories, db)
        skills = [await _create_skill(env) for _ in range(3)]
        for skill in skills:
            env["queue"].append(_decision(skill.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.MAX_STEPS_REACHED
        assert result.error_kind == "max_steps_reached"
        assert len(result.steps) == MAX_AGENT_STEPS
        assert [step.sequence for step in result.steps] == [0, 1, 2]
        assert len(env["provider_calls"]) == MAX_AGENT_STEPS  # never a fourth ask
        assert len(await env["record_repo"].list_for_tenant(env["tenant"].id)) == 3

    async def test_skill_failure_stops_immediately_without_retry(self, repositories, db):
        env = await _build_environment(repositories, db)
        bad = await _create_skill(env, FAILING)
        good = await _create_skill(env)
        env["queue"].extend([_decision(bad.id), _decision(good.id), _decision(good.id)])

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "execution_error"
        assert len(result.steps) == 1
        assert result.steps[-1].error_kind == "execution_error"
        assert len(env["provider_calls"]) == 1  # no second decision, no retry

    async def test_values_that_do_not_fit_the_skill_execute_nothing(self, repositories, db):
        env = await _build_environment(repositories, db)
        content = definition(inputs=[{"name": "incident", "label": "Incident"}])
        skill = await _create_skill(env, content)
        env["queue"].append(_decision(skill.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "invalid_decision"
        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_approval_required_propagates_and_stops(self, repositories, db):
        env = await _build_environment(repositories, db)
        gated = await _create_skill(env, GATED)
        env["queue"].append(_decision(gated.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.APPROVAL_REQUIRED
        assert result.error_kind == "approval_required"
        assert result.steps[-1].status is SkillExecutionStatus.APPROVAL_REQUIRED
        assert env["engine"].calls == []


class TestDecisionBoundaryFailures:
    async def test_invalid_decisions_execute_nothing(self, repositories, db):
        env = await _build_environment(repositories, db)
        skill = await _create_skill(env)

        malformed = [
            {},
            {"skill_id": skill.id},
            {"skill_id": 42, "inputs": {}},
            {"skill_id": skill.id, "inputs": []},
            {"skill_id": skill.id, "inputs": {}, "tool_calls": [{"tool_name": "pay"}]},
        ]
        for payload in malformed:
            env["queue"].clear()
            env["queue"].append(payload)
            result = await env["agent"].run(
                env["context"], env["principal"], "goal", env["authorization"]
            )
            assert result.status is AgentRunStatus.FAILED
            assert result.error_kind == "invalid_decision"
            assert result.steps == []

        # A provider decline (None) with no executed step is no_decision,
        # not an invalid decision (contract: None means "stop proposing").
        env["queue"].clear()
        env["queue"].append(None)
        declined = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert declined.status is AgentRunStatus.FAILED
        assert declined.error_kind == "no_decision"

        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_out_of_catalog_skill_executes_nothing(self, repositories, db):
        env = await _build_environment(repositories, db)
        await _create_skill(env)
        env["queue"].append(_decision(f"foreign-{uuid.uuid4().hex}"))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "skill_not_available"
        assert result.steps == []
        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_cross_tenant_skill_cannot_execute(self, repositories, db):
        env = await _build_environment(repositories, db)
        await _create_skill(env)

        other = await build_engine(db, repositories)
        foreign = await publish_skill(other.skills, other.context)
        env["queue"].append(_decision(foreign.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "skill_not_available"
        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_a_paused_or_unpublished_skill_is_not_offered(self, repositories, db):
        env = await _build_environment(repositories, db)
        paused = await _create_skill(env)
        await env["skill_service"].set_status(env["context"], paused.id, SkillStatus.PAUSED)
        await env["skill_service"].create_skill(
            env["context"],
            name="Draft",
            purpose="p",
            definition=paused.published.definition,
        )
        env["queue"].append(_decision(paused.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert env["provider_calls"][0]["catalog"] == []
        assert result.error_kind == "skill_not_available"
        assert result.steps == []


class TestTrustBoundaries:
    async def test_catalog_snapshot_is_tenant_scoped_and_has_no_tenant_ids(self, repositories, db):
        env = await _build_environment(repositories, db)
        own = await _create_skill(env)

        other = await build_engine(db, repositories)
        await publish_skill(other.skills, other.context)

        env["queue"].append(None)  # immediate decline after first catalog ask
        await env["agent"].run(env["context"], env["principal"], "goal", env["authorization"])

        snapshot = env["provider_calls"][0]["catalog"]
        ids = {item["id"] for item in snapshot}
        assert ids == {own.id}
        for item in snapshot:
            assert set(item.keys()) == {"id", "name", "purpose", "inputs"}
            assert "tenant_id" not in item

    async def test_model_supplied_tenant_hint_never_overrides_context(self, repositories, db):
        env = await _build_environment(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([{**_decision(skill.id), "tenant_id": "tenant-B"}, None])

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        assert result.error_kind == "invalid_decision"
        assert result.tenant_id == env["tenant"].id
        assert await env["record_repo"].list_for_tenant(env["tenant"].id) == []

    async def test_agent_holds_no_tool_registry_or_audit_collaborators(self, repositories, db):
        env = await _build_environment(repositories, db)
        attrs = vars(env["agent"])
        expected = {
            "skill_service",
            "skill_execution_service",
            "llm_provider",
            "observability_service",
            "capability_service",
            "pii_guard",
        }
        assert set(attrs) == expected
        forbidden = ("tool", "registry", "handler", "audit", "record")
        assert not any(name in attrs for name in forbidden)


class TestRequestValidation:
    async def test_empty_goal_rejected(self, repositories, db):
        env = await _build_environment(repositories, db)
        with pytest.raises(ValueError, match="Goal cannot be empty"):
            await env["agent"].run(env["context"], env["principal"], "   ", env["authorization"])

    async def test_invalid_context_rejected(self, repositories, db):
        env = await _build_environment(repositories, db)
        with pytest.raises(ValueError, match="Invalid tenant context"):
            await env["agent"].run(None, env["principal"], "goal", env["authorization"])


# ------------------------------------------------------------------
# Issue #143: Service-layer trace persistence
# ------------------------------------------------------------------


async def _build_environment_with_observability(repositories, db):
    """Build the full stack with a real ObservabilityService wired."""
    observability_repo = PostgreSQLObservabilityRepository(db)
    observability_svc = ObservabilityService(repository=observability_repo)
    env = await _build_environment(
        repositories,
        db,
        observability_service=observability_svc,
    )
    env["observability_service"] = observability_svc
    return env


class TestTracePersistence:
    """Prove every terminal outcome persists an AgentRunRecord from the service."""

    async def test_success_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        # Trace persisted by the service layer
        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        trace = traces[0]
        assert trace.id == result.id
        assert trace.tenant_id == env["tenant"].id
        assert trace.status == "succeeded"
        assert trace.error_kind is None
        assert len(trace.steps) == 1
        assert trace.steps[0].skill_id == skill.id

    async def test_failure_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        bad = await _create_skill(env, FAILING)
        env["queue"].extend([_decision(bad.id)])

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.FAILED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].status == "failed"
        assert traces[0].error_kind == "execution_error"

    async def test_approval_required_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        gated = await _create_skill(env, GATED)
        env["queue"].append(_decision(gated.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.APPROVAL_REQUIRED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].status == "approval_required"

    async def test_max_steps_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skills = [await _create_skill(env) for _ in range(3)]
        for skill in skills:
            env["queue"].append(_decision(skill.id))

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.MAX_STEPS_REACHED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].status == "max_steps_reached"
        assert len(traces[0].steps) == 3

    async def test_no_decision_persists_trace(self, repositories, db):
        """Provider declines with no executed steps — trace still persists."""
        env = await _build_environment_with_observability(repositories, db)
        await _create_skill(env)
        env["queue"].append(None)

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "no_decision"

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].status == "failed"
        assert traces[0].error_kind == "no_decision"
        assert traces[0].steps == []

    async def test_invalid_decision_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        await _create_skill(env)
        env["queue"].append({})

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "invalid_decision"

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].error_kind == "invalid_decision"

    async def test_decision_unavailable_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        env["agent"].llm_provider = DeterministicLlmProvider()  # unarmed

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.FAILED
        assert result.error_kind == "agent_decision_unavailable"

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].error_kind == "agent_decision_unavailable"


class TestTraceDuration:
    """Verify started_at and completed_at are populated and ordered."""

    async def test_timestamps_present_and_ordered(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        before = datetime.now(timezone.utc)
        await env["agent"].run(env["context"], env["principal"], "goal", env["authorization"])
        after = datetime.now(timezone.utc)

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        trace = traces[0]

        assert trace.started_at is not None
        assert trace.completed_at is not None
        assert trace.started_at >= before
        assert trace.completed_at <= after
        assert trace.completed_at >= trace.started_at

    async def test_timestamps_present_on_failure(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        bad = await _create_skill(env, FAILING)
        env["queue"].append(_decision(bad.id))

        await env["agent"].run(env["context"], env["principal"], "goal", env["authorization"])

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        trace = traces[0]
        assert trace.started_at is not None
        assert trace.completed_at is not None
        assert trace.completed_at >= trace.started_at


class TestTraceMetadata:
    """Verify trace captures the full metadata."""

    async def test_trace_captures_tenant_principal_goal_steps(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        await env["agent"].run(
            env["context"], env["principal"], "check the payment service", env["authorization"]
        )

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        trace = traces[0]
        assert trace.tenant_id == env["tenant"].id
        assert trace.principal_id == env["principal"].user_id
        assert trace.goal == "check the payment service"
        assert len(trace.steps) == 1
        assert trace.steps[0].skill_id == skill.id
        assert trace.steps[0].skill_name == skill.name


class TestBestEffortPersistence:
    """Trace persistence failures must never fail the business response."""

    async def test_persistence_failure_does_not_fail_business_response(self, repositories, db):
        env = await _build_environment(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        # Inject a broken observability service that always raises
        broken_obs = AsyncMock()
        broken_obs.record_agent_run = AsyncMock(side_effect=RuntimeError("db down"))
        env["agent"].observability_service = broken_obs

        # Business response must still succeed
        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        # The persistence was attempted
        broken_obs.record_agent_run.assert_called_once()


class TestNoDuplicatePersistence:
    """Controller-mediated execution must produce exactly one trace record."""

    async def test_single_persistence_per_run(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        # No duplicate: the controller no longer persists
        assert traces[0].id == result.id


class TestServiceIndependence:
    """Trace persists when invoking the service directly (no controller)."""

    async def test_service_direct_invocation_persists_trace(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        # Direct service call — no API controller involved
        result = await env["agent"].run(
            env["context"], env["principal"], "goal", env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        # Trace still persisted by the service
        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].id == result.id


class TestAgentGoalPiiSanitization:
    """V2-ADR-025: PII in agent goals must be sanitized before persistence.

    The user-supplied goal flows through:
      request → agent.run() → AgentExecutionResult → _persist_trace → AgentRunRecord
    PII must not survive into the persisted trace.

    Default PiiGuardService detects: PERSON, EMAIL_ADDRESS, PHONE_NUMBER,
    CREDIT_CARD, IBAN_CODE, IP_ADDRESS.  US_SSN requires explicit config
    (see Issue #167 / PR #173).
    """

    async def test_email_in_goal_sanitized_before_persistence(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        goal_with_email = "Send report to john@example.com"
        result = await env["agent"].run(
            env["context"], env["principal"], goal_with_email, env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert "john@example.com" not in traces[0].goal

    async def test_phone_in_goal_sanitized_before_persistence(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        goal_with_phone = "Call 555-123-4567 about the incident"
        result = await env["agent"].run(
            env["context"], env["principal"], goal_with_phone, env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert "555-123-4567" not in traces[0].goal

    async def test_multiple_pii_types_in_goal_sanitized(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        goal_multi_pii = "Contact alice@corp.com or 555-987-6543 about the server"
        result = await env["agent"].run(
            env["context"], env["principal"], goal_multi_pii, env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert "alice@corp.com" not in traces[0].goal
        assert "555-987-6543" not in traces[0].goal

    async def test_non_pii_goal_unchanged(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        clean_goal = "Check the production deployment status"
        result = await env["agent"].run(
            env["context"], env["principal"], clean_goal, env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert traces[0].goal == clean_goal

    async def test_pii_sanitization_does_not_break_agent_execution(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        goal_with_pii = "Process user john@example.com for the audit"
        result = await env["agent"].run(
            env["context"], env["principal"], goal_with_pii, env["authorization"]
        )
        # Agent execution must complete successfully despite PII in goal
        assert result.status is AgentRunStatus.SUCCEEDED
        assert len(result.steps) == 1

    async def test_failed_agent_still_sanitizes_goal(self, repositories, db):
        env = await _build_environment_with_observability(repositories, db)
        bad = await _create_skill(env, FAILING)
        env["queue"].extend([_decision(bad.id)])

        goal_with_pii = "Fix user john@example.com in the broken system"
        result = await env["agent"].run(
            env["context"], env["principal"], goal_with_pii, env["authorization"]
        )
        assert result.status is AgentRunStatus.FAILED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert "john@example.com" not in traces[0].goal

    async def test_custom_pii_guard_includes_ssn(self, repositories, db):
        """Verify PiiGuardService can be injected with custom config."""
        custom_guard = PiiGuardService(
            config=PiiGuardConfig(enabled_categories={"US_SSN", "EMAIL_ADDRESS"})
        )
        env = await _build_environment_with_observability(repositories, db)
        env["agent"].pii_guard = custom_guard
        skill = await _create_skill(env)
        env["queue"].extend([_decision(skill.id), None])

        result = await env["agent"].run(
            env["context"], env["principal"], "SSN 111-22-3333", env["authorization"]
        )
        assert result.status is AgentRunStatus.SUCCEEDED

        traces = await env["observability_service"].list_agent_run_traces(env["tenant"].id, hours=1)
        assert len(traces) == 1
        assert "111-22-3333" not in traces[0].goal
