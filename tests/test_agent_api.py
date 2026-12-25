"""Agent HTTP API tests (tenant-scoped, agent:execute RBAC, bounded runs).

Covers POST /agent/runs: authentication, dedicated Agent RBAC, tenant
isolation, malformed-request rejection, structured success/controlled
failure responses, and proof that the model can never set the tenant
boundary or bypass Skill execution.
"""

import uuid

import pytest
from conftest import approve
from skill_support import definition, publish_via_api, tool_step

from arc.api.context import app_context
from arc.domain.models import Membership, Tenant, TenantContext, User, UserRole
from arc.main import app
from arc.security.dependencies import get_trusted_tenant_context
from arc.security.encryption import EncryptionService
from arc.security.models import ApplicationRole
from arc.services.agent import AgentExecutionService
from arc.services.llm import DeterministicLlmProvider


def _unique(prefix: str) -> str:
    return f"agent-api-{prefix}-{uuid.uuid4().hex[:10]}"


def _run_body(**overrides) -> dict:
    values = {"tenant_id": "placeholder", "goal": "check the payment service"}
    values.update(overrides)
    return values


async def _seed_tenant(repositories, name="Agent API Tenant"):
    tenant_repo, _, _ = repositories
    return await tenant_repo.create(Tenant(id=_unique("tenant"), name=name))


async def _seed_user(repositories):
    _, user_repo, _ = repositories
    return await user_repo.create(
        User(id=_unique("user"), email=f"{uuid.uuid4().hex}@example.com", username="agent-user")
    )


async def _seed_membership(repositories, user_id, tenant_id):
    _, _, membership_repo = repositories
    return await membership_repo.create(
        Membership(
            id=_unique("membership"), user_id=user_id, tenant_id=tenant_id, role=UserRole.MEMBER
        )
    )


def _run(client, tenant_id, token, body=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    payload = body if body is not None else _run_body(tenant_id=tenant_id)
    if isinstance(payload, dict):
        payload = {**payload, "tenant_id": tenant_id}
    return client.post("/agent/runs", headers=headers, json=payload)


GATED = definition(tool_step("grant_temporary_access", input={"justification": "Rota change"}))


async def _create_skill_via_api(client, tenant_id, token, content=None) -> str:
    return publish_via_api(client, tenant_id, {"Authorization": f"Bearer {token}"}, content)


def _install_agent_service(provider):
    """Swap the application agent service for one with an armed provider."""
    previous = app_context.services._services.get("agent_service")
    app_context.services.register(
        "agent_service",
        AgentExecutionService(
            skill_service=app_context.skill_service,
            skill_execution_service=app_context.skill_execution_service,
            llm_provider=provider,
            run_repo=app_context.agent_service.run_repo,
            encryption_service=EncryptionService(),
        ),
    )
    return previous


class TestAgentSecurity:
    async def test_unauthenticated_request_is_rejected_401(self, client, repositories):
        tenant = await _seed_tenant(repositories)
        response = _run(client, tenant.id, None)
        assert response.status_code == 401

    async def test_employee_can_execute_agent(
        self, client, repositories, make_token, authorization_override
    ):
        """EMPLOYEE holds agent:execute per V2-ADR-005; run proceeds."""
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)

        response = _run(client, tenant.id, token)

        # The default provider is unarmed: the capability gate fails the
        # run closed without executing anything, but the authorized caller
        # reaches it.
        assert response.status_code == 200

    async def test_agent_execute_permission_enforced_for_operations_user(
        self, client, repositories, make_token, authorization_override
    ):
        """OPERATIONS_USER holds agent:execute; run proceeds (fail-closed default)."""
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)

        response = _run(client, tenant.id, token)

        # The default provider is unarmed: the capability gate fails the
        # run closed without executing anything, but the authorized caller
        # reaches it.
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "failed"
        assert body["error_kind"] == "agent_decision_unavailable"
        assert body["steps"] == []

    async def test_tenant_mismatch_is_rejected_403(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a = await _seed_tenant(repositories, name="Context Tenant")
        tenant_b = await _seed_tenant(repositories, name="Request Tenant")
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant_a.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        async def _foreign_context():
            return TenantContext(
                tenant_id=tenant_a.id,
                tenant_name="Context Tenant",
                user_id=user.id,
                role=UserRole.MEMBER,
            )

        app.dependency_overrides[get_trusted_tenant_context] = _foreign_context
        token = make_token(user.id)

        response = _run(client, tenant_b.id, token)

        assert response.status_code == 403


class TestAgentValidation:
    async def test_non_object_body_is_400(
        self, client, repositories, make_token, authorization_override
    ):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.post(
            "/agent/runs",
            headers={"Authorization": f"Bearer {token}"},
            json=["not", "an", "object"],
        )

        assert response.status_code == 400

    async def test_missing_goal_is_400(
        self, client, repositories, make_token, authorization_override
    ):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = _run(client, tenant.id, token, {})

        assert response.status_code == 400

    @pytest.mark.parametrize("goal", ["", "   ", 42, None])
    async def test_invalid_goals_are_400(
        self, client, repositories, make_token, authorization_override, goal
    ):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = _run(client, tenant.id, token, {"goal": goal})

        assert response.status_code == 400


class TestAgentRuns:
    async def _setup(self, client, repositories, make_token, authorization_override, content=None):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)
        skill_id = await _create_skill_via_api(client, tenant.id, token, content)
        return tenant, token, skill_id

    async def test_successful_run_returns_structured_response(
        self, client, repositories, make_token, authorization_override
    ):
        tenant, token, skill_id = await self._setup(
            client, repositories, make_token, authorization_override
        )
        decisions = iter(
            [
                {"action": "run", "skill_id": skill_id, "inputs": {}},
                {"action": "finish"},
            ]
        )
        previous = _install_agent_service(
            DeterministicLlmProvider(
                skill_decision_script=lambda goal, catalog, history: next(decisions)
            )
        )
        try:
            response = _run(client, tenant.id, token)
        finally:
            if previous is None:
                app_context.services._services.pop("agent_service", None)
            else:
                app_context.services.register("agent_service", previous)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "succeeded"
        assert body["error_kind"] is None
        assert body["tenant_id"] == tenant.id
        assert len(body["steps"]) == 1
        step = body["steps"][0]
        assert step["status"] == "succeeded"
        assert step["skill_id"] == skill_id
        # Only the outputs the Skill declares, never raw tool output.
        assert step["outputs"] == {}
        assert set(step.keys()) == {
            "sequence",
            "skill_id",
            "skill_name",
            "status",
            "error_kind",
            "run_id",
            "reason",
            "inputs",
            "outputs",
        }

    async def test_approval_required_run_returns_structured_state(
        self, client, repositories, make_token, authorization_override
    ):
        tenant, token, skill_id = await self._setup(
            client, repositories, make_token, authorization_override, GATED
        )
        decisions = iter([{"action": "run", "skill_id": skill_id, "inputs": {}}])
        previous = _install_agent_service(
            DeterministicLlmProvider(
                skill_decision_script=lambda goal, catalog, history: next(decisions)
            )
        )
        try:
            response = _run(client, tenant.id, token)
        finally:
            if previous is None:
                app_context.services._services.pop("agent_service", None)
            else:
                app_context.services.register("agent_service", previous)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "approval_required"
        assert body["error_kind"] == "approval_required"
        assert body["steps"][-1]["status"] == "approval_required"


class TestAgentProviderFailure:
    """Issue #216: provider outage is a controlled error, not a raw 500."""

    async def _setup(self, client, repositories, make_token, authorization_override):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)
        skill_id = await _create_skill_via_api(client, tenant.id, token)
        return tenant, token, skill_id

    async def test_unreachable_provider_returns_controlled_failure(
        self, client, repositories, make_token, authorization_override
    ):
        from arc.services.llm import LlmError

        tenant, token, skill_id = await self._setup(
            client, repositories, make_token, authorization_override
        )

        class _ExplodingProvider:
            skill_decision_capable = True

            def propose_skill(self, goal, catalog, history=()):
                raise LlmError("connection refused")

        previous = _install_agent_service(_ExplodingProvider())
        try:
            response = _run(client, tenant.id, token)
        finally:
            if previous is None:
                app_context.services._services.pop("agent_service", None)
            else:
                app_context.services.register("agent_service", previous)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "failed"
        assert body["error_kind"] == "agent_provider_unavailable"


class TestAgentResumeApprovalVerification:
    """The agent endpoint resumes the same stored run, knowing only the approval ID."""

    async def _stopped_run(self, client, repositories, make_token, authorization_override):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)
        skill_id = await _create_skill_via_api(client, tenant.id, token, GATED)
        previous = _install_agent_service(
            DeterministicLlmProvider(
                skill_decision_script=lambda goal, catalog, history: {
                    "action": "run",
                    "skill_id": skill_id,
                    "inputs": {},
                }
            )
        )
        try:
            body = _run(client, tenant.id, token).json()
        finally:
            app_context.services.register("agent_service", previous)
        assert body["status"] == "approval_required"
        return tenant, token, body["id"], body["approval_id"]

    def _resume(self, client, tenant_id, token, run_id):
        return client.post(
            "/agent/runs/resume",
            headers={"Authorization": f"Bearer {token}"},
            json={"tenant_id": tenant_id, "run_id": run_id},
        )

    async def test_only_an_own_run_with_a_decision_resumes(
        self, client, repositories, make_token, authorization_override
    ):
        _, _, foreign_run, _ = await self._stopped_run(
            client, repositories, make_token, authorization_override
        )
        tenant, token, run_id, _ = await self._stopped_run(
            client, repositories, make_token, authorization_override
        )

        for unknown in ("fabricated-nope", foreign_run):
            assert self._resume(client, tenant.id, token, unknown).status_code == 404
        assert self._resume(client, tenant.id, token, run_id).status_code == 409

    async def test_an_approved_run_succeeds_once(
        self, client, repositories, db, make_token, authorization_override
    ):
        tenant, token, run_id, approval_id = await self._stopped_run(
            client, repositories, make_token, authorization_override
        )
        await approve(db, tenant.id, approval_id)

        previous = _install_agent_service(
            DeterministicLlmProvider(skill_decision_script=lambda *_: {"action": "finish"})
        )
        try:
            first = self._resume(client, tenant.id, token, run_id)
        finally:
            app_context.services.register("agent_service", previous)
        assert first.status_code == 200
        assert first.json()["status"] == "succeeded"
        assert first.json()["steps"][0]["run_id"]

        replay = self._resume(client, tenant.id, token, run_id)
        assert replay.status_code == 409

    async def test_a_question_is_answered_through_the_api(
        self, client, repositories, make_token, authorization_override
    ):
        tenant = await _seed_tenant(repositories)
        user = await _seed_user(repositories)
        await _seed_membership(repositories, user.id, tenant.id)
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)
        content = definition(inputs=[{"name": "service", "label": "Service"}])
        skill_id = await _create_skill_via_api(client, tenant.id, token, content)
        replies = iter([{}, {"service": "billing"}, None])

        def script(goal, catalog, history):
            inputs = next(replies)
            if inputs is None:
                return {"action": "finish"}
            return {"action": "run", "skill_id": skill_id, "inputs": inputs}

        previous = _install_agent_service(DeterministicLlmProvider(skill_decision_script=script))
        try:
            asked = _run(client, tenant.id, token).json()
            body = {"tenant_id": tenant.id, "run_id": asked["id"]}
            headers = {"Authorization": f"Bearer {token}"}
            url = "/agent/runs/resume"
            silent = client.post(url, headers=headers, json=body)
            done = client.post(url, headers=headers, json={**body, "answer": "It is billing"})
        finally:
            app_context.services.register("agent_service", previous)

        assert (asked["status"], asked["question"]) == ("needs_input", "Please tell me: Service.")
        assert asked["missing_inputs"] == [
            {"name": "service", "label": "Service", "type": "text", "choices": [], "required": True}
        ]
        assert silent.status_code == 400
        assert (done.status_code, done.json()["status"]) == (200, "succeeded")

    async def test_suspended_tenant_is_403(
        self, client, repositories, db, make_token, authorization_override
    ):
        tenant, token, run_id, _ = await self._stopped_run(
            client, repositories, make_token, authorization_override
        )
        async with db._connection_pool.acquire() as conn:
            await conn.execute("UPDATE tenants SET status = 'suspended' WHERE id = $1", tenant.id)

        assert _run(client, tenant.id, token).status_code == 403
        assert self._resume(client, tenant.id, token, run_id).status_code == 403
