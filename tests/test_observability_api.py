"""API-level tests for the Observability foundation slice.

Covers authentication (401), centralized RBAC (403 matrix), trusted
tenant context + path-consistency (403), cross-tenant isolation,
strictly tenant-agnostic platform summaries, sensitive-material
absence, correlation-ID propagation on success AND handled errors,
success-gated tenant attribution, best-effort telemetry under storage
failure, and the protected component-health surface.
"""

import uuid

import pytest

from arc.domain.models import Membership, Tenant, User, UserRole
from arc.repositories.tenancy import (
    PostgreSQLMembershipRepository,
    PostgreSQLTenantRepository,
    PostgreSQLUserRepository,
)
from arc.security.models import ApplicationRole
from arc.services.llm import LlmConfigurationError


async def _fresh_db():
    """Standalone connection for direct SQL assertions.

    Avoids stacking a second async fixture behind the sync ``client``
    fixture (pytest-asyncio event-loop quirk).
    """
    import os

    from arc.db.connection import ArcDatabase

    database = ArcDatabase(
        os.getenv("DATABASE_URL", "postgresql://arc:arc-dev-password@localhost:5432/arc_test")
    )
    await database.connect()
    return database


def _authed_get(http_client, url, token):
    """GET with a bearer Authorization header (keeps assertions one-line)."""
    return http_client.get(url, headers={"Authorization": f"Bearer {token}"})


def _summary_url(tenant_id):
    return f"/tenants/{tenant_id}/observability/usage-summary"


@pytest.fixture
async def two_tenants(db):
    """Two fully provisioned tenants/users for isolation assertions."""
    tenants = PostgreSQLTenantRepository(db)
    users = PostgreSQLUserRepository(db)
    memberships = PostgreSQLMembershipRepository(db)

    created = []
    for label in ("A", "B"):
        tenant = await tenants.create(
            Tenant(id=f"obsapi-{label}-{uuid.uuid4().hex[:8]}", name=label)
        )
        user = await users.create(
            User(
                id=f"obsapi-u-{label}-{uuid.uuid4().hex[:8]}",
                email=f"{uuid.uuid4().hex}@example.com",
                username="obs",
            )
        )
        await memberships.create(
            Membership(
                id=f"obsapi-m-{uuid.uuid4().hex[:10]}",
                user_id=user.id,
                tenant_id=tenant.id,
                role=UserRole.MEMBER,
            )
        )
        created.append((tenant, user))
    yield created
    for tenant, user in created:
        async with db._connection_pool.acquire() as conn:
            await conn.execute("DELETE FROM memberships WHERE tenant_id = $1", tenant.id)
            await conn.execute("DELETE FROM users WHERE id = $1", user.id)
            await conn.execute("DELETE FROM tenants WHERE id = $1", tenant.id)


class TestAuthenticationAndRbac:
    async def test_tenant_summary_requires_authentication(self, client, two_tenants):
        tenant, _ = two_tenants[0]
        response = client.get(_summary_url(tenant.id))
        assert response.status_code == 401

    async def test_platform_surfaces_require_authentication(self, client):
        assert client.get("/platform/observability/summary").status_code == 401
        assert client.get("/observability/health").status_code == 401

    async def test_employee_denied_tenant_and_platform(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)
        assert _authed_get(client, _summary_url(tenant.id), token).status_code == 403
        assert _authed_get(client, "/platform/observability/summary", token).status_code == 403
        assert _authed_get(client, "/observability/health", token).status_code == 403

    async def test_unassigned_user_denied_everywhere(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({})
        token = make_token(user.id)
        assert _authed_get(client, _summary_url(tenant.id), token).status_code == 403
        assert _authed_get(client, "/platform/observability/summary", token).status_code == 403

    async def test_operations_user_allowed_tenant_summary_but_not_platform(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)
        assert _authed_get(client, _summary_url(tenant.id), token).status_code == 200
        assert _authed_get(client, "/platform/observability/summary", token).status_code == 403

    async def test_company_administrator_allowed_tenant_summary_but_not_platform(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)
        assert _authed_get(client, _summary_url(tenant.id), token).status_code == 200
        assert _authed_get(client, "/platform/observability/summary", token).status_code == 403

    async def test_platform_administrator_allowed_everywhere(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)
        assert _authed_get(client, _summary_url(tenant.id), token).status_code == 200
        assert _authed_get(client, "/platform/observability/summary", token).status_code == 200
        assert _authed_get(client, "/observability/health", token).status_code == 200


class TestTenantBoundary:
    async def test_path_tenant_mismatch_denied_403(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant_a, user_a = two_tenants[0]
        tenant_b, _ = two_tenants[1]
        authorization_override({user_a.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user_a.id)
        assert _authed_get(client, _summary_url(tenant_b.id), token).status_code == 403

    async def test_cross_tenant_aggregates_never_leak(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant_a, user_a = two_tenants[0]
        tenant_b, _ = two_tenants[1]
        # Give ONLY tenant B distinctive HTTP telemetry.
        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO api_request_records
                        (id, tenant_id, request_id, method, route_template,
                         status_code, duration_ms)
                    VALUES ($1, $2, $3, 'GET', '/tenants/{tenant_id}/tools', 200, 777)
                    """,
                    f"leak-{uuid.uuid4().hex[:10]}",
                    tenant_b.id,
                    str(uuid.uuid4()),
                )
        finally:
            await database.disconnect()
        authorization_override({user_a.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user_a.id)
        body = _authed_get(client, _summary_url(tenant_a.id), token).json()
        assert body["http"]["total_requests"] == 0
        assert tenant_b.id not in str(body)

    async def test_hours_out_of_bounds_rejected(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)
        assert (
            client.get(
                _summary_url(tenant.id) + "?hours=0", headers={"Authorization": f"Bearer {token}"}
            ).status_code
            == 422
        )
        assert (
            client.get(
                _summary_url(tenant.id) + "?hours=721", headers={"Authorization": f"Bearer {token}"}
            ).status_code
            == 422
        )
        # The UI offers 30 days.
        assert (
            client.get(
                _summary_url(tenant.id) + "?hours=720", headers={"Authorization": f"Bearer {token}"}
            ).status_code
            == 200
        )

    async def test_cross_tenant_approval_counts_never_leak(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant_a, user_a = two_tenants[0]
        tenant_b, _ = two_tenants[1]
        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                await conn.execute(
                    """INSERT INTO approval_requests
                       (id, tenant_id, requester_user_id,
                        tool_name, tool_version, risk_level,
                        input_summary, arguments_digest,
                        status, expires_at)
                       VALUES ($1,$2,$3,
                               'check_service_health','1','low','s',
                               repeat('a', 64), 'pending',
                               CURRENT_TIMESTAMP
                               + INTERVAL '24 hours')""",
                    f"leak-apr-{uuid.uuid4().hex[:10]}",
                    tenant_b.id,
                    f"u-{uuid.uuid4().hex[:6]}",
                )
        finally:
            await database.disconnect()
        authorization_override({user_a.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user_a.id)
        body = _authed_get(client, _summary_url(tenant_a.id), token).json()
        assert body["approvals"]["total"] == 0
        assert tenant_b.id not in str(body)


class TestResponseContentSafety:
    async def test_tenant_summary_shape_is_aggregates_only(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)
        body = _authed_get(client, _summary_url(tenant.id), token).json()
        assert set(body) == {
            "window_hours",
            "http",
            "tools",
            "skills",
            "connectors",
            "webhooks",
            "approvals",
            "escalation_count",
            "agent_runs",
            "llm",
        }
        assert set(body["http"]) == {
            "total_requests",
            "error_count",
            "error_rate",
            "avg_duration_ms",
            "p95_duration_ms",
        }
        assert set(body["tools"]) == {"total_executions", "successful", "failed", "denied"}
        assert set(body["skills"]) == {
            "total_executions",
            "succeeded",
            "failed",
            "approval_required",
            "denied",
        }
        assert set(body["connectors"]) == {"total_syncs", "successful", "failed", "items_fetched"}
        assert set(body["webhooks"]) == {
            "available",
            "total_events",
            "distinct_event_types",
            "total_payload_bytes",
        }
        assert set(body["approvals"]) == {
            "total",
            "pending",
            "approved",
            "rejected",
            "expired",
            "consumed",
        }

    async def test_platform_summary_contains_no_tenant_identifiers_or_breakdowns(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant_a, user_a = two_tenants[0]
        authorization_override({user_a.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user_a.id)
        body = _authed_get(client, "/platform/observability/summary", token).json()
        serialized = str(body)
        assert tenant_a.id not in serialized
        # No per-tenant structures exist anywhere in the payload.
        for value in body.values():
            assert not isinstance(value, list)

    async def test_component_health_exposes_labels_only(
        self, client, two_tenants, make_token, authorization_override
    ):
        _, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)
        body = _authed_get(client, "/observability/health", token).json()
        assert body["overall"] in {"healthy", "degraded"}
        for component in ("database", "llm_provider", "embeddings"):
            assert set(body["components"][component]) == {"status"}
            assert body["components"][component]["status"] in {"healthy", "unhealthy"}

    async def test_component_health_failure_details_never_leak(
        self, client, two_tenants, make_token, authorization_override, monkeypatch
    ):
        from arc.services import observability as obs_module

        def boom(settings):
            raise LlmConfigurationError("jwt-secret-like-value-must-not-appear")

        monkeypatch.setattr(obs_module, "get_llm_settings", lambda: object())
        monkeypatch.setattr(obs_module, "build_llm_provider", boom)
        _, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)
        body = _authed_get(client, "/observability/health", token).json()
        assert "jwt-secret-like-value" not in str(body)


class TestCorrelationAndTelemetry:
    async def test_x_request_id_present_and_unique_on_public_route(self, client):
        first = client.get("/health")
        second = client.get("/health")
        assert first.status_code == 200 and second.status_code == 200
        id1 = first.headers.get("x-request-id")
        id2 = second.headers.get("x-request-id")
        assert id1 and id2 and id1 != id2

    async def test_health_body_remains_exactly_ok(self, client):
        assert client.get("/health").json() == {"status": "ok"}

    async def test_correlation_id_present_on_handled_error_responses(self, client, two_tenants):
        tenant, _ = two_tenants[0]
        unauthenticated = client.get(_summary_url(tenant.id))
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers.get("x-request-id")
        not_found = client.get("/definitely-not-a-route")
        assert not_found.status_code == 404
        assert not_found.headers.get("x-request-id")

    async def test_successful_tenant_request_is_attributed(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)
        response = client.get(_summary_url(tenant.id), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        request_id = response.headers["x-request-id"]
        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                row = await conn.fetchrow(
                    """SELECT tenant_id, route_template, status_code, error_kind
                       FROM api_request_records WHERE request_id = $1""",
                    request_id,
                )
        finally:
            await database.disconnect()
        assert row is not None
        assert row["tenant_id"] == tenant.id
        assert row["route_template"] == "/tenants/{tenant_id}/observability/usage-summary"
        assert row["status_code"] == 200
        assert row["error_kind"] is None

    async def test_a_members_failed_request_is_attributed_to_their_tenant(
        self, client, two_tenants, make_token, authorization_override
    ):
        """A member's failure is that tenant's error (ADR-010).

        This test previously asserted the OPPOSITE -- that the record
        stayed unattributed -- because attribution was gated on
        ``status < 400``. That gate made per-tenant error counts
        structurally always zero, so an error spike pooled entirely into
        "Unattributed" and could not be traced to a customer. Review of
        PR #316 identified it; the expectation is changed deliberately,
        not incidentally.

        The scenario is an EMPLOYEE who genuinely belongs to the tenant
        and lacks ``observability:read``. The trusted context IS
        established -- membership was verified -- and the 403 comes from
        the permission check afterwards. That is this tenant's traffic
        and this tenant's error.

        The property the old test was protecting is preserved and is
        asserted directly below: a caller who is NOT a member cannot
        attribute anything to a tenant, because context establishment
        fails first.
        """
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)
        response = client.get(_summary_url(tenant.id), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 403
        request_id = response.headers["x-request-id"]
        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT tenant_id, error_kind FROM api_request_records WHERE request_id = $1",
                    request_id,
                )
        finally:
            await database.disconnect()
        assert row is not None
        assert row["tenant_id"] == tenant.id
        assert row["error_kind"] == "client_error"

    async def test_a_non_members_probe_is_never_attributed(
        self, client, two_tenants, make_token, authorization_override
    ):
        """The security property, asserted directly.

        A caller probing a tenant they do not belong to must never poison
        that tenant's telemetry. This holds structurally rather than by
        convention: context establishment verifies membership, fails
        first, and the resolved-tenant state key is never written -- so
        there is nothing for the middleware to attribute.

        Without this, relaxing the status gate above would be a way to
        write into another customer's error counts by probing them.
        """
        tenant_a, _ = two_tenants[0]
        _, outsider = two_tenants[1]
        authorization_override({outsider.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(outsider.id)

        response = client.get(
            _summary_url(tenant_a.id), headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 403
        request_id = response.headers["x-request-id"]

        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT tenant_id FROM api_request_records WHERE request_id = $1",
                    request_id,
                )
        finally:
            await database.disconnect()
        assert row is not None
        assert row["tenant_id"] is None, "a non-member probe attributed traffic to another tenant"

    async def test_query_strings_are_never_persisted(self, client):
        marker = f"supersecret{uuid.uuid4().hex}"
        client.get(f"/health?token={marker}")
        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                leaked = await conn.fetchval(
                    "SELECT COUNT(*) FROM api_request_records "
                    "WHERE route_template LIKE '%supersecret%'"
                )
        finally:
            await database.disconnect()
        assert leaked == 0

    async def test_telemetry_storage_failure_does_not_break_business_response(
        self, client, two_tenants, make_token, authorization_override
    ):
        from arc.app import app as arc_application

        class ExplodingService:
            async def record_api_request(self, record):
                raise RuntimeError("telemetry backend down")

        original = arc_application.services.get("observability_service")
        arc_application.services["observability_service"] = ExplodingService()
        try:
            _, user = two_tenants[0]
            authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
            token = make_token(user.id)
            response = _authed_get(client, "/platform/observability/summary", token)
            assert response.status_code == 200
            assert response.headers.get("x-request-id")
        finally:
            arc_application.services["observability_service"] = original


class TestQueryTenantAttributionIntegrity:
    """Issue #240: attribution follows resolved context, never raw query input."""

    async def _telemetry_row(self, request_id):
        database = await _fresh_db()
        try:
            async with database._connection_pool.acquire() as conn:
                return await conn.fetchrow(
                    """SELECT tenant_id, route_template, status_code
                       FROM api_request_records WHERE request_id = $1""",
                    request_id,
                )
        finally:
            await database.disconnect()

    async def test_bogus_query_tenant_still_records_unattributed_row(self, client):
        """GET /health?tenant_id=bogus: the row must exist with NULL tenant."""
        response = client.get("/health?tenant_id=bogus-not-a-real-tenant")
        assert response.status_code == 200
        row = await self._telemetry_row(response.headers["x-request-id"])
        assert row is not None
        assert row["tenant_id"] is None
        assert row["status_code"] == 200

    async def test_valid_query_tenant_on_unrelated_endpoint_is_not_attributed(
        self, client, two_tenants
    ):
        """A valid tenant on /health must NOT attribute: no context resolved it."""
        tenant, _ = two_tenants[0]
        response = client.get(f"/health?tenant_id={tenant.id}")
        assert response.status_code == 200
        row = await self._telemetry_row(response.headers["x-request-id"])
        assert row is not None
        assert row["tenant_id"] is None

    async def test_authorized_tenant_scoped_route_is_attributed(
        self, client, two_tenants, make_token, authorization_override
    ):
        """GET /tenants/{id}/skills resolves the tenant: telemetry attributes it."""
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)
        response = _authed_get(client, f"/tenants/{tenant.id}/skills", token)
        assert response.status_code == 200
        row = await self._telemetry_row(response.headers["x-request-id"])
        assert row is not None
        assert row["tenant_id"] == tenant.id
        assert row["route_template"] == "/tenants/{tenant_id}/skills"


# ------------------------------------------------------------------
# Agent execution trace endpoints (PRD 17 O-6)
# ------------------------------------------------------------------


class TestAgentRunTraceEndpoints:
    async def test_list_agent_runs_requires_authentication(self, client, two_tenants):
        tenant, _ = two_tenants[0]
        response = client.get(f"/tenants/{tenant.id}/observability/agent-runs")
        assert response.status_code == 401

    async def test_get_agent_run_trace_requires_authentication(self, client, two_tenants):
        tenant, _ = two_tenants[0]
        response = client.get(f"/tenants/{tenant.id}/observability/agent-runs/run-1")
        assert response.status_code == 401

    async def test_employee_denied_agent_run_endpoints(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)
        list_url = f"/tenants/{tenant.id}/observability/agent-runs"
        get_url = f"/tenants/{tenant.id}/observability/agent-runs/run-1"
        assert _authed_get(client, list_url, token).status_code == 403
        assert _authed_get(client, get_url, token).status_code == 403

    async def test_cross_tenant_agent_run_list_isolated(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant_a, user_a = two_tenants[0]
        tenant_b, _ = two_tenants[1]
        authorization_override({user_a.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user_a.id)
        url = f"/tenants/{tenant_b.id}/observability/agent-runs"
        response = _authed_get(client, url, token)
        assert response.status_code == 403

    async def test_list_agent_runs_returns_empty_for_fresh_db(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)
        url = f"/tenants/{tenant.id}/observability/agent-runs"
        response = _authed_get(client, url, token)
        assert response.status_code == 200
        assert response.json()["items"] == []

    async def test_get_nonexistent_agent_run_returns_404(
        self, client, two_tenants, make_token, authorization_override
    ):
        tenant, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)
        url = f"/tenants/{tenant.id}/observability/agent-runs/nonexistent-id"
        response = _authed_get(client, url, token)
        assert response.status_code == 404


class TestTenantAttribution:
    """GET /platform/observability/tenants (ADR-010).

    Before this, an operator could see the platform error rate rise and
    could not see which customer was affected -- the first question an
    incident asks. Attribution covers COUNTS only; tenant content stays
    unreachable from the platform plane.
    """

    URL = "/platform/observability/tenants"

    @staticmethod
    async def _record(db, tenant_id, status_code, count=1):
        from arc.domain.models import ApiRequestRecord
        from arc.repositories.observability import PostgreSQLObservabilityRepository

        repo = PostgreSQLObservabilityRepository(db)
        for index in range(count):
            await repo.create_api_request_record(
                ApiRequestRecord(
                    id=f"obsattr-{uuid.uuid4().hex[:12]}-{index}",
                    tenant_id=tenant_id,
                    request_id=uuid.uuid4().hex[:16],
                    method="GET",
                    route_template="/tenants/{tenant_id}/knowledge",
                    status_code=status_code,
                    duration_ms=12,
                )
            )

    async def test_requires_authentication(self, client):
        assert client.get(self.URL).status_code == 401

    async def test_requires_the_platform_observability_permission(
        self, client, two_tenants, make_token, authorization_override
    ):
        """Widens what the permission shows, never who holds it."""
        _, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        assert _authed_get(client, self.URL, make_token(user.id)).status_code == 403

    async def test_operations_user_is_refused(
        self, client, two_tenants, make_token, authorization_override
    ):
        _, user = two_tenants[0]
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        assert _authed_get(client, self.URL, make_token(user.id)).status_code == 403

    async def test_counts_attribute_to_the_right_tenant(
        self, client, db, two_tenants, make_token, authorization_override
    ):
        (tenant_a, user_a), (tenant_b, _) = two_tenants
        await self._record(db, tenant_a.id, 200, count=3)
        await self._record(db, tenant_a.id, 500, count=2)
        await self._record(db, tenant_b.id, 200, count=1)
        authorization_override({user_a.id: ApplicationRole.PLATFORM_ADMINISTRATOR})

        response = _authed_get(client, self.URL, make_token(user_a.id))
        assert response.status_code == 200
        rows = {r["tenant_id"]: r for r in response.json()["tenants"]}

        assert rows[tenant_a.id]["total_requests"] == 5
        assert rows[tenant_a.id]["error_count"] == 2
        assert rows[tenant_a.id]["error_rate"] == 0.4
        assert rows[tenant_a.id]["tenant_name"] == tenant_a.name

        assert rows[tenant_b.id]["error_count"] == 0

    async def test_unattributed_traffic_is_reported_not_dropped(
        self, client, db, two_tenants, make_token, authorization_override
    ):
        """Public and unauthenticated requests have no tenant.

        Dropping them would make the per-tenant figures fail to sum to
        the platform total, and a reader would have no way to know why.
        """
        _, user = two_tenants[0]
        await self._record(db, None, 200, count=2)
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})

        response = _authed_get(client, self.URL, make_token(user.id))
        rows = response.json()["tenants"]
        unattributed = [r for r in rows if r["tenant_id"] is None]

        assert unattributed, "unattributed traffic must appear as its own row"
        assert unattributed[0]["tenant_name"] == "Unattributed"

    async def test_carries_no_tenant_content(
        self, client, db, two_tenants, make_token, authorization_override
    ):
        """ADR-010 draws the boundary at attribution.

        Knowing WHICH customer is affected must not become knowing WHAT
        they were doing.
        """
        tenant_a, user_a = two_tenants[0]
        await self._record(db, tenant_a.id, 500)
        authorization_override({user_a.id: ApplicationRole.PLATFORM_ADMINISTRATOR})

        row = _authed_get(client, self.URL, make_token(user_a.id)).json()["tenants"][0]

        assert set(row.keys()) == {
            "tenant_id",
            "tenant_name",
            "total_requests",
            "error_count",
            "error_rate",
        }

    async def test_the_platform_summary_stays_tenant_agnostic(
        self, client, db, two_tenants, make_token, authorization_override
    ):
        """ADR-010 adds a surface; it does not widen the existing one."""
        tenant_a, user_a = two_tenants[0]
        await self._record(db, tenant_a.id, 200)
        authorization_override({user_a.id: ApplicationRole.PLATFORM_ADMINISTRATOR})

        body = _authed_get(client, "/platform/observability/summary", make_token(user_a.id)).json()

        assert "tenants" not in body
        assert tenant_a.id not in str(body)

    async def test_a_real_failing_request_attributes_its_error_to_the_tenant(
        self, client, db, two_tenants, make_token, authorization_override
    ):
        """End to end through the middleware, not by seeding records.

        Every other test in this class writes ApiRequestRecords directly,
        which proves the QUERY and says nothing about the PIPELINE. That
        masked a real defect: the telemetry middleware attributed a
        tenant only when status < 400, so every error recorded NULL and
        per-tenant error counts were structurally always zero. Review of
        PR #316 caught it.

        This drives a genuine failing tenant request -- a member without
        the required permission, so the trusted context IS established
        and the 403 comes from the permission check afterwards -- and
        asserts the error lands against that tenant.
        """
        tenant, user = two_tenants[0]
        # EMPLOYEE is a member of the tenant but lacks skill:read.
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)

        before = _authed_get(client, self.URL, token)
        assert before.status_code == 403, "employee must not read the platform view"

        failing = _authed_get(client, f"/tenants/{tenant.id}/skills", token)
        assert failing.status_code == 403, "expected a permission failure"

        # Now read the attribution as a platform administrator.
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        response = _authed_get(client, self.URL, make_token(user.id))
        assert response.status_code == 200

        rows = {r["tenant_id"]: r for r in response.json()["tenants"]}
        assert tenant.id in rows, (
            f"the failing request was not attributed to its tenant -- rows: {list(rows)}"
        )
        assert rows[tenant.id]["error_count"] >= 1, (
            f"error not counted for {tenant.id}: {rows[tenant.id]}"
        )
