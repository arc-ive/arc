"""Phase 2 multi-tenant security matrix (API level).

Invariant: a principal of Tenant A must not read, modify, delete, execute,
or operate on Tenant B resources. Every test builds two real tenants with
real member users and asserts denial + non-disclosure across direct access,
listings, and search.
"""

import uuid

from skill_support import definition, publish_via_api

from arc.domain.models import Membership, Tenant, User, UserRole, WebhookEvent
from arc.repositories.webhook_events import PostgreSQLWebhookEventRepository
from arc.security.models import ApplicationRole


def _unique(prefix: str) -> str:
    return f"tim-{prefix}-{uuid.uuid4().hex[:10]}"


async def _tenant(repositories, name):
    tenant_repo, _, _ = repositories
    return await tenant_repo.create(Tenant(id=_unique("tenant"), name=name))


async def _user(repositories, tenant_id, role=UserRole.MEMBER):
    _, user_repo, membership_repo = repositories
    user = await user_repo.create(
        User(id=_unique("user"), email=f"{uuid.uuid4().hex}@example.com", username="tim-user")
    )
    await membership_repo.create(
        Membership(id=_unique("membership"), user_id=user.id, tenant_id=tenant_id, role=role)
    )
    return user


async def _two_tenants(client, repositories, make_token, authorization_override):
    """Return (tenant_a, token_a, tenant_b, token_b) with member users."""
    tenant_a = await _tenant(repositories, "Tenant A")
    tenant_b = await _tenant(repositories, "Tenant B")
    user_a = await _user(repositories, tenant_a.id)
    user_b = await _user(repositories, tenant_b.id)
    # NOTE: authorization_override replaces the whole assignment map,
    # so both users must be registered in a single call.
    authorization_override(
        {
            user_a.id: ApplicationRole.COMPANY_ADMINISTRATOR,
            user_b.id: ApplicationRole.COMPANY_ADMINISTRATOR,
        }
    )
    return tenant_a, make_token(user_a.id), tenant_b, make_token(user_b.id)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


class TestSkillsIsolation:
    async def test_another_companys_skills_and_runs_do_not_exist(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        skill_id = publish_via_api(client, tenant_b.id, _auth(token_b))
        own = f"/tenants/{tenant_b.id}/skills/{skill_id}"
        draft = {"definition": definition()}
        assert client.put(f"{own}/draft", headers=_auth(token_b), json=draft).status_code == 200
        run = client.post(f"{own}/runs", headers=_auth(token_b), json={"inputs": {}}).json()
        assert run["status"] == "succeeded"

        skill = f"/skills/{skill_id}"
        run_path = f"/skill-runs/{run['id']}"
        calls = [
            ("GET", skill, None),
            ("PUT", f"{skill}/draft", draft),
            ("PUT", f"{skill}/status", {"status": "archived"}),
            ("GET", f"{skill}/versions", None),
            ("GET", f"{skill}/versions/1", None),
            ("POST", f"{skill}/versions/2/publish", {}),
            ("POST", f"{skill}/versions/2/reject", {}),
            ("POST", f"{skill}/review/dismiss", {}),
            ("POST", f"{skill}/runs", {"inputs": {}}),
            ("GET", run_path, None),
            ("POST", f"{run_path}/resume", None),
        ]
        for method, path, body in calls:
            # Through the own company the ids are unknown; the other company is closed.
            for tenant_id, status in ((tenant_a.id, 404), (tenant_b.id, 403)):
                response = client.request(
                    method, f"/tenants/{tenant_id}{path}", headers=_auth(token_a), json=body
                )
                assert response.status_code == status, (method, path, response.text)

        # Deleting something unknown answers 204, and must leave it alone.
        for tenant_id, status in ((tenant_a.id, 204), (tenant_b.id, 403)):
            path = f"/tenants/{tenant_id}{skill}"
            assert client.delete(path, headers=_auth(token_a)).status_code == status

        for path in ("/skills", "/skill-runs"):
            listing = client.get(f"/tenants/{tenant_a.id}{path}", headers=_auth(token_a)).json()
            assert (listing["items"], listing["total"]) == ([], 0)
        kept = client.get(own, headers=_auth(token_b)).json()
        assert (kept["status"], kept["published_version"], kept["draft_version"]) == (
            "active",
            1,
            2,
        )


class TestKnowledgeIsolation:
    async def _seed_doc(self, client, tenant_id, token, content):
        response = client.post(
            f"/tenants/{tenant_id}/knowledge",
            headers=_auth(token),
            json={
                "source": "policy",
                "provenance": "matrix",
                "content": content,
            },
        )
        assert response.status_code == 200
        return response.json()

    async def test_cross_tenant_document_get_is_404(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        doc = await self._seed_doc(client, tenant_b.id, token_b, "tenant bee secret policy")

        response = client.get(
            f"/tenants/{tenant_a.id}/knowledge/{doc['id']}", headers=_auth(token_a)
        )
        assert response.status_code == 404

    async def test_cross_tenant_documents_excluded_from_search(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        marker = _unique("marker")
        await self._seed_doc(client, tenant_b.id, token_b, f"tenant bee {marker} policy")

        response = client.get(
            f"/tenants/{tenant_a.id}/knowledge/search",
            headers=_auth(token_a),
            params={"query": marker, "limit": 5},
        )
        assert response.status_code == 200
        assert response.json() == []

    async def test_cross_tenant_documents_excluded_from_list(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        doc = await self._seed_doc(client, tenant_b.id, token_b, "tenant bee list policy")

        listing = client.get(f"/tenants/{tenant_a.id}/knowledge", headers=_auth(token_a))
        assert listing.status_code == 200
        ids = [item["id"] for item in listing.json()["items"]]
        assert doc["id"] not in ids


class TestApprovalsIsolation:
    async def test_cross_tenant_approval_get_is_404(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real pending approval in B; reading it as A must not disclose it.
        gated = client.post(
            f"/tenants/{tenant_b.id}/tools/grant_temporary_access/execute",
            headers=_auth(token_b),
            json={"input": {"justification": "matrix probe"}},
        )
        assert gated.status_code == 200
        tenant_b_approval_id = gated.json()["approval_id"]

        response = client.get(
            f"/tenants/{tenant_a.id}/approvals/{tenant_b_approval_id}",
            headers=_auth(token_a),
        )
        assert response.status_code == 404

    async def test_cross_tenant_approvals_excluded_from_list(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real pending approval in B via the gated-tool path (no handler
        # runs). A REQUIRE_HUMAN_APPROVAL gating is a controlled 200 with
        # status approval_required, not a 403 denial.
        gated = client.post(
            f"/tenants/{tenant_b.id}/tools/grant_temporary_access/execute",
            headers=_auth(token_b),
            json={"input": {"justification": "matrix probe"}},
        )
        assert gated.status_code == 200
        gated_body = gated.json()
        assert gated_body["status"] == "approval_required"
        tenant_b_approval_id = gated_body["approval_id"]
        assert tenant_b_approval_id, "gated tool must return the pending approval id"

        listing = client.get(f"/tenants/{tenant_a.id}/approvals", headers=_auth(token_a))
        assert listing.status_code == 200
        tenant_a_ids = [item["id"] for item in listing.json()["items"]]
        assert tenant_b_approval_id not in tenant_a_ids
        assert tenant_a_ids == []


class TestAgentRunsIsolation:
    async def test_cross_tenant_agent_runs_excluded_from_list(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real trace row in B: deterministic provider declines, run fails
        # closed AND persists its trace.
        run = client.post(
            "/agent/runs",
            headers=_auth(token_b),
            json={"tenant_id": tenant_b.id, "goal": "matrix probe"},
        )
        assert run.status_code == 200
        run_id = run.json()["id"]

        listing = client.get(
            f"/tenants/{tenant_a.id}/observability/agent-runs", headers=_auth(token_a)
        )
        assert listing.status_code == 200
        ids = [item["id"] for item in listing.json()["items"]]
        assert run_id not in ids

    async def test_cross_tenant_agent_trace_is_404(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real trace row in B; reading it as A must not disclose it.
        run = client.post(
            "/agent/runs",
            headers=_auth(token_b),
            json={"tenant_id": tenant_b.id, "goal": "matrix probe"},
        )
        assert run.status_code == 200
        run_id = run.json()["id"]

        response = client.get(
            f"/tenants/{tenant_a.id}/observability/agent-runs/{run_id}",
            headers=_auth(token_a),
        )
        assert response.status_code == 404


class TestConnectorsIsolation:
    async def test_cross_tenant_connector_get_is_404(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        created = client.post(
            f"/tenants/{tenant_b.id}/connectors",
            headers=_auth(token_b),
            json={"provider": "github", "name": _unique("conn"), "target": "example/acme"},
        )
        assert created.status_code == 200
        connector_id = created.json()["id"]

        response = client.get(
            f"/tenants/{tenant_a.id}/connectors/{connector_id}", headers=_auth(token_a)
        )
        assert response.status_code == 404

    async def test_cross_tenant_connectors_excluded_from_list(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        created = client.post(
            f"/tenants/{tenant_b.id}/connectors",
            headers=_auth(token_b),
            json={"provider": "github", "name": _unique("conn"), "target": "example/acme"},
        )
        connector_id = created.json()["id"]

        listing = client.get(f"/tenants/{tenant_a.id}/connectors", headers=_auth(token_a))
        assert listing.status_code == 200
        ids = [item["id"] for item in listing.json()["items"]]
        assert connector_id not in ids


class TestWebhooksIsolation:
    async def test_cross_tenant_webhook_events_excluded_from_list(
        self, client, db, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real event row in B, seeded at the repository: inbound ingest is
        # HMAC-gated by endpoint configuration (uniform 401 without it),
        # so the API cannot create one here; the list's tenant filtering
        # is what this test proves.
        event = await PostgreSQLWebhookEventRepository(db).create(
            WebhookEvent(
                id=_unique("event"),
                tenant_id=tenant_b.id,
                endpoint_id="matrix-endpoint",
                event_id=_unique("sender-event"),
                event_type="matrix.probe",
            )
        )

        listing = client.get(f"/tenants/{tenant_a.id}/webhooks/events", headers=_auth(token_a))
        assert listing.status_code == 200
        ids = [item["id"] for item in listing.json()["items"]]
        assert event.id not in ids
        assert ids == []


class TestObservabilityIsolation:
    async def test_cross_tenant_usage_contains_no_foreign_rows(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real activity in B: a gated-tool call records a tool execution
        # row and a pending approval row, both attributed to B.
        gated = client.post(
            f"/tenants/{tenant_b.id}/tools/grant_temporary_access/execute",
            headers=_auth(token_b),
            json={"input": {"justification": "matrix probe"}},
        )
        assert gated.status_code == 200
        assert gated.json()["status"] == "approval_required"

        # The summary carries aggregates only, so "no foreign rows" means
        # B's activity must not move any of A's counters.
        response = client.get(
            f"/tenants/{tenant_a.id}/observability/usage-summary", headers=_auth(token_a)
        )
        assert response.status_code == 200
        summary = response.json()
        assert summary["approvals"]["total"] == 0
        assert summary["tools"]["total_executions"] == 0

    async def test_cross_tenant_llm_usage_excluded(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        # Real usage row in B via a knowledge query (deterministic provider).
        doc = client.post(
            f"/tenants/{tenant_b.id}/knowledge",
            headers=_auth(token_b),
            json={"source": "policy", "provenance": "matrix", "content": "matrix usage probe"},
        )
        assert doc.status_code == 200
        query = client.post(
            f"/tenants/{tenant_b.id}/intelligence/query",
            headers=_auth(token_b),
            json={"query": "matrix usage probe", "limit": 5},
        )
        assert query.status_code == 200

        response = client.get(
            f"/tenants/{tenant_a.id}/observability/llm-usage", headers=_auth(token_a)
        )
        assert response.status_code == 200
        assert response.json()["total_calls"] == 0


class TestMembershipIsolation:
    async def test_non_member_cannot_list_tenant_users(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )

        response = client.get(f"/tenants/{tenant_b.id}/users", headers=_auth(token_a))
        assert response.status_code == 403

    async def test_cannot_change_a_role_in_another_tenant(
        self, client, repositories, make_token, authorization_override
    ):
        tenant_a, token_a, tenant_b, token_b = await _two_tenants(
            client, repositories, make_token, authorization_override
        )
        victim = await _user(repositories, tenant_b.id)

        response = client.put(
            f"/tenants/{tenant_b.id}/memberships/{victim.id}",
            headers=_auth(token_a),
            json={"application_role": "company_administrator"},
        )
        assert response.status_code == 403
        membership = await repositories[2].get_by_user_and_tenant(victim.id, tenant_b.id)
        assert membership.application_role is ApplicationRole.EMPLOYEE
