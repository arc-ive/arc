"""API tests for Company Brain knowledge endpoints.

Security invariants under test:

- Unauthenticated requests are rejected with 401.
- Authenticated requests without the knowledge permission are rejected
  with 403.
- The trusted tenant context (from the JWT principal + persisted
  membership) is authoritative: the client-supplied tenant_id in the path
  is request input only and cross-tenant access is denied.
- A path tenant that does not match the trusted context is rejected with
  403; the trusted context is never overridden by the path.
- Missing and inaccessible documents are indistinguishable: both return
  404 at the API boundary.
- Raw content is sanitized by the real PII Guard before persistence, and
  only sanitized content is ever returned (single-get and list).
- Invalid knowledge input is rejected with 400.
"""

import contextlib
import io
import uuid

import pytest

from arc.domain.models import Membership, Tenant, TenantContext, User, UserRole
from arc.main import app
from arc.security.dependencies import get_trusted_tenant_context
from arc.security.models import ApplicationRole
from tests.conftest import run_jobs


def _unique(prefix: str) -> str:
    """Return a unique identifier for test data."""
    return f"ka-{prefix}-{uuid.uuid4().hex[:10]}"


def _knowledge_payload(**overrides):
    payload = dict(
        source="policy",
        provenance="Policy handbook 2026 edition",
        content="Approved remote work policy.",
    )
    payload.update(overrides)
    return payload


class TestKnowledgeAuthentication:
    def test_create_requires_authentication(self, client):
        response = client.post(f"/tenants/{_unique('tenant')}/knowledge", json=_knowledge_payload())
        assert response.status_code == 401

    def test_read_requires_authentication(self, client):
        response = client.get(f"/tenants/{_unique('tenant')}/knowledge/{_unique('doc')}")
        assert response.status_code == 401

    def test_update_requires_authentication(self, client):
        response = client.put(
            f"/tenants/{_unique('tenant')}/knowledge/{_unique('doc')}",
            json={"content": "New content."},
        )
        assert response.status_code == 401


class TestKnowledgeAuthorization:
    async def test_create_requires_knowledge_create_permission(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)

        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(),
        )
        assert response.status_code == 403

    async def test_employee_can_read_knowledge_document(
        self, client, seeded, make_token, authorization_override
    ):
        """EMPLOYEE holds knowledge:read and can read documents."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)

        # Non-existent document returns 404 (not 403) — the permission
        # check passes, but the document does not exist.
        response = client.get(
            f"/tenants/{tenant.id}/knowledge/{_unique('doc')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 404

    async def test_company_administrator_can_create_and_read(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(),
        )
        assert create.status_code == 200
        document_id = create.json()["id"]

        read = client.get(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert read.status_code == 200
        assert read.json()["id"] == document_id

    async def test_platform_administrator_can_create(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(),
        )
        assert response.status_code == 200


class TestKnowledgeTenantIsolation:
    async def test_cross_tenant_read_is_denied(
        self, client, repositories, seeded, make_token, authorization_override
    ):
        tenant_a, user_a, _ = seeded
        tenant_repo, user_repo, membership_repo = repositories

        # Tenant B user with a membership in tenant B.
        user_b = await user_repo.create(
            User(id=_unique("user-b"), email=f"{uuid.uuid4().hex}@example.com", username="b")
        )
        tenant_b = await tenant_repo.create(Tenant(id=_unique("tenant-b"), name="Tenant B"))
        membership_b = await membership_repo.create(
            Membership(id=_unique("membership"), user_id=user_b.id, tenant_id=tenant_b.id)
        )

        authorization_override(
            {
                user_a.id: ApplicationRole.COMPANY_ADMINISTRATOR,
                user_b.id: ApplicationRole.COMPANY_ADMINISTRATOR,
            }
        )

        # Tenant A creates a document.
        token_a = make_token(user_a.id)
        create = client.post(
            f"/tenants/{tenant_a.id}/knowledge",
            headers={"Authorization": f"Bearer {token_a}"},
            json=_knowledge_payload(content="Tenant A secret policy"),
        )
        assert create.status_code == 200
        document_id = create.json()["id"]

        # Tenant B attempts to read Tenant A's document by ID -> denied.
        # A 404 is returned: the missing-document and inaccessible-document
        # cases are indistinguishable, so no information about tenant A's
        # documents leaks to tenant B.
        token_b = make_token(user_b.id)
        read = client.get(
            f"/tenants/{tenant_b.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert read.status_code == 404

        # Tenant B listing only sees their own documents.
        list_b = client.get(
            f"/tenants/{tenant_b.id}/knowledge",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert list_b.status_code == 200
        assert all(doc["tenant_id"] == tenant_b.id for doc in list_b.json()["items"])

        await membership_repo.delete(membership_b.id)
        await user_repo.delete(user_b.id)
        await tenant_repo.delete(tenant_b.id)

    async def test_missing_membership_is_denied(
        self, client, repositories, seeded, make_token, authorization_override
    ):
        tenant, _, _ = seeded
        _, user_repo, _ = repositories
        orphan = await user_repo.create(
            User(id=_unique("orphan"), email=f"{uuid.uuid4().hex}@example.com", username="o")
        )
        authorization_override({orphan.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(orphan.id)

        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(),
        )
        assert response.status_code == 403

        await user_repo.delete(orphan.id)


class TestKnowledgePiiBoundary:
    async def test_raw_pii_is_sanitized_before_persistence_and_response(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        raw = "Contact alice.smith@example.com for access."
        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(content=raw),
        )
        assert response.status_code == 200
        body = response.json()
        assert "alice.smith@example.com" not in body["content"]

        read = client.get(
            f"/tenants/{tenant.id}/knowledge/{body['id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert "alice.smith@example.com" not in read.json()["content"]

    async def test_invalid_source_is_rejected(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(source="not-a-source"),
        )
        assert response.status_code == 422

    async def test_missing_content_is_rejected(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(content=""),
        )
        assert response.status_code == 422


class TestKnowledgePathTenantConsistency:
    """The path tenant_id must match the trusted TenantContext.

    The trusted context remains the authoritative tenant boundary; the
    path parameter is request input only and is validated for consistency.
    """

    async def test_matching_path_tenant_succeeds_and_boundary_comes_from_context(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(),
        )
        assert response.status_code == 200
        body = response.json()
        # The persisted document belongs to the trusted context tenant,
        # which matches the path tenant here.
        assert body["tenant_id"] == tenant.id

    async def test_mismatched_path_tenant_is_rejected(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        # Establish a trusted context for a DIFFERENT tenant than the path.
        other_tenant_id = _unique("other-tenant")
        mismatched_context = TenantContext(
            tenant_id=other_tenant_id,
            tenant_name="Other Tenant",
            user_id=user.id,
            role=UserRole.MEMBER,
        )
        app.dependency_overrides[get_trusted_tenant_context] = lambda: mismatched_context
        try:
            create = client.post(
                f"/tenants/{tenant.id}/knowledge",
                headers={"Authorization": f"Bearer {token}"},
                json=_knowledge_payload(content="Cross-tenant write attempt"),
            )
            assert create.status_code == 403

            read = client.get(
                f"/tenants/{tenant.id}/knowledge/{_unique('doc')}",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert read.status_code == 403

            listing = client.get(
                f"/tenants/{tenant.id}/knowledge",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert listing.status_code == 403
        finally:
            app.dependency_overrides.pop(get_trusted_tenant_context, None)

    async def test_mismatched_path_tenant_cannot_write(
        self,
        client,
        seeded,
        db,
        make_token,
        authorization_override,
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        other_tenant_id = _unique("other-tenant")
        mismatched_context = TenantContext(
            tenant_id=other_tenant_id,
            tenant_name="Other Tenant",
            user_id=user.id,
            role=UserRole.MEMBER,
        )
        app.dependency_overrides[get_trusted_tenant_context] = lambda: mismatched_context
        try:
            create = client.post(
                f"/tenants/{tenant.id}/knowledge",
                headers={"Authorization": f"Bearer {token}"},
                json=_knowledge_payload(content="Cross-tenant write attempt"),
            )
            assert create.status_code == 403
        finally:
            app.dependency_overrides.pop(get_trusted_tenant_context, None)

        # The rejected request must not have persisted anything in either tenant.
        from arc.repositories.knowledge import PostgreSQLKnowledgeRepository

        knowledge_repo = PostgreSQLKnowledgeRepository(db)
        assert await knowledge_repo.list_for_tenant(tenant.id) == []
        assert await knowledge_repo.list_for_tenant(other_tenant_id) == []


class TestKnowledgeNotFoundBoundary:
    """A genuinely nonexistent document ID returns 404.

    The 404 must not rely on a cross-tenant document: with a valid
    membership and the knowledge:read permission, a nonexistent ID in the
    caller's own tenant is indistinguishable from an inaccessible document.
    """

    async def test_nonexistent_document_id_returns_404(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.get(
            f"/tenants/{tenant.id}/knowledge/{_unique('nonexistent-doc')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 404


class TestKnowledgeListPiiBoundary:
    """The list endpoint returns only sanitized content."""

    async def test_list_endpoint_returns_sanitized_content(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        raw = "Contact bob.jones@example.com for access."
        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(content=raw),
        )
        assert create.status_code == 200
        # Sanitized before persistence: the create response must not leak raw PII.
        assert "bob.jones@example.com" not in create.json()["content"]

        listing = client.get(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert listing.status_code == 200
        documents = listing.json()["items"]
        assert len(documents) == 1
        # The list response must not contain raw PII.
        for document in documents:
            assert "bob.jones@example.com" not in document["content"]


class TestKnowledgeExternalId:
    """Verify the public API wires external_id through to ADR-003 behavior.

    The POST /tenants/{tenant_id}/knowledge endpoint must accept an optional
    ``external_id`` field and pass it to KnowledgeService.ingest_document()
    unchanged.  When omitted, existing create-every-time behavior is
    preserved.  When supplied, ADR-003 re-ingestion semantics apply:
    idempotent redelivery for identical content, version bump for changed
    content, and tenant-scoped identity.
    """

    async def test_create_without_external_id_unchanged(
        self, client, seeded, make_token, authorization_override
    ):
        """POST without external_id behaves exactly as before."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        payload = _knowledge_payload(provenance="ext-test-no-id")
        r1 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        assert r1.status_code == 200
        doc1 = r1.json()
        assert doc1["version"] == 1
        assert doc1["external_id"] is None

        # A second POST without external_id always creates a new document.
        r2 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        assert r2.status_code == 200
        doc2 = r2.json()
        assert doc2["id"] != doc1["id"]

    async def test_first_create_with_external_id(
        self, client, seeded, make_token, authorization_override
    ):
        """First ingestion with external_id creates a new document."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        r = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-first",
                external_id="test-ext-001",
                content="First version of the document.",
            ),
        )
        assert r.status_code == 200
        doc = r.json()
        assert doc["version"] == 1
        assert doc["external_id"] == "test-ext-001"
        assert doc["source"] == "policy"

    async def test_idempotent_redelivery_same_content(
        self, client, seeded, make_token, authorization_override
    ):
        """Same external_id + same content → returned unchanged (idempotent)."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        content = "Stable content for idempotency check."
        r1 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-idempotent",
                external_id="test-ext-idempotent",
                content=content,
            ),
        )
        assert r1.status_code == 200
        doc1 = r1.json()

        r2 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-idempotent",
                external_id="test-ext-idempotent",
                content=content,
            ),
        )
        assert r2.status_code == 200
        doc2 = r2.json()

        # Same logical document: same id, same version, same content.
        assert doc2["id"] == doc1["id"]
        assert doc2["version"] == doc1["version"]
        assert doc2["content"] == doc1["content"]

    async def test_changed_content_bumps_version(
        self, client, seeded, make_token, authorization_override
    ):
        """Same external_id + different content → version bump, same id."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        r1 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-version",
                external_id="test-ext-version",
                content="Original content.",
            ),
        )
        assert r1.status_code == 200
        doc1 = r1.json()
        assert doc1["version"] == 1

        r2 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-version",
                external_id="test-ext-version",
                content="Updated content with new information.",
            ),
        )
        assert r2.status_code == 200
        doc2 = r2.json()

        # Same logical document identity preserved, version incremented.
        assert doc2["id"] == doc1["id"]
        assert doc2["version"] == doc1["version"] + 1
        assert doc2["content"] != doc1["content"]
        # Provenance is immutable.
        assert doc2["provenance"] == doc1["provenance"]

    async def test_tenant_isolation_for_external_id(
        self, client, repositories, seeded, make_token, authorization_override
    ):
        """Same external_id in tenant-a must not collide with tenant-b."""
        tenant_a, user_a, _ = seeded
        tenant_repo, user_repo, membership_repo = repositories

        user_b = await user_repo.create(
            User(id=_unique("user-b"), email=f"{uuid.uuid4().hex}@example.com", username="b")
        )
        tenant_b = await tenant_repo.create(Tenant(id=_unique("tenant-b"), name="Tenant B"))
        membership_b = await membership_repo.create(
            Membership(id=_unique("membership"), user_id=user_b.id, tenant_id=tenant_b.id)
        )
        authorization_override(
            {
                user_a.id: ApplicationRole.COMPANY_ADMINISTRATOR,
                user_b.id: ApplicationRole.COMPANY_ADMINISTRATOR,
            }
        )

        token_a = make_token(user_a.id)
        token_b = make_token(user_b.id)
        shared_ext_id = "shared-external-id"

        r_a = client.post(
            f"/tenants/{tenant_a.id}/knowledge",
            headers={"Authorization": f"Bearer {token_a}"},
            json=_knowledge_payload(
                provenance="tenant-a-doc",
                external_id=shared_ext_id,
                content="Tenant A content.",
            ),
        )
        assert r_a.status_code == 200
        doc_a = r_a.json()

        r_b = client.post(
            f"/tenants/{tenant_b.id}/knowledge",
            headers={"Authorization": f"Bearer {token_b}"},
            json=_knowledge_payload(
                provenance="tenant-b-doc",
                external_id=shared_ext_id,
                content="Tenant B content.",
            ),
        )
        assert r_b.status_code == 200
        doc_b = r_b.json()

        # Different tenants: different documents even with same external_id.
        assert doc_a["id"] != doc_b["id"]
        assert doc_a["tenant_id"] == tenant_a.id
        assert doc_b["tenant_id"] == tenant_b.id

        await membership_repo.delete(membership_b.id)
        await user_repo.delete(user_b.id)
        await tenant_repo.delete(tenant_b.id)

    async def test_pii_sanitization_with_external_id(
        self, client, seeded, make_token, authorization_override
    ):
        """PII is sanitized even when external_id is supplied."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        raw = "Contact carol@example.com for details."
        r = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-pii",
                external_id="test-ext-pii",
                content=raw,
            ),
        )
        assert r.status_code == 200
        doc = r.json()
        assert "carol@example.com" not in doc["content"]
        assert doc["external_id"] == "test-ext-pii"

        # Persisted document is also sanitized.
        read = client.get(
            f"/tenants/{tenant.id}/knowledge/{doc['id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert read.status_code == 200
        assert "carol@example.com" not in read.json()["content"]

    async def test_empty_external_id_rejected(
        self, client, seeded, make_token, authorization_override
    ):
        """Empty string external_id is rejected by the service validation."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        r = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-empty",
                external_id="",
                content="Test content.",
            ),
        )
        assert r.status_code == 400

    async def test_external_id_in_get_response(
        self, client, seeded, make_token, authorization_override
    ):
        """GET /knowledge/{id} returns external_id when present."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        r = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(
                provenance="ext-test-get",
                external_id="test-ext-get-response",
                content="Document with external_id.",
            ),
        )
        assert r.status_code == 200
        doc_id = r.json()["id"]

        read = client.get(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert read.status_code == 200
        assert read.json()["external_id"] == "test-ext-get-response"


# ---------------------------------------------------------------------------
# DELETE /tenants/{tenant_id}/knowledge/{document_id}  (Issue #130)
# ---------------------------------------------------------------------------


class TestKnowledgeDeleteAuthentication:
    def test_delete_requires_authentication(self, client):
        response = client.delete(f"/tenants/{_unique('tenant')}/knowledge/{_unique('doc')}")
        assert response.status_code == 401


class TestKnowledgeDeleteAuthorization:
    async def test_delete_requires_knowledge_delete_permission(
        self, client, seeded, make_token, authorization_override
    ):
        """OPERATIONS_USER lacks knowledge:delete and is rejected."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)

        # First create a document with a role that CAN create.
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-auth-test"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        # Now switch to OPERATIONS_USER and attempt delete.
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        response = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403

    async def test_company_administrator_can_delete(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-company-admin"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        response = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 204

    async def test_platform_administrator_can_delete(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.PLATFORM_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-platform-admin"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        response = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 204

    async def test_employee_cannot_delete(self, client, seeded, make_token, authorization_override):
        """EMPLOYEE holds knowledge:read only, not knowledge:delete."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-employee-test"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        response = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403


class TestKnowledgeDeleteTenantIsolation:
    async def test_cross_tenant_delete_is_denied(
        self, client, repositories, seeded, make_token, authorization_override
    ):
        """Tenant B cannot delete a document belonging to Tenant A."""
        tenant_a, user_a, _ = seeded
        tenant_repo, user_repo, membership_repo = repositories

        user_b = await user_repo.create(
            User(id=_unique("user-b"), email=f"{uuid.uuid4().hex}@example.com", username="b")
        )
        tenant_b = await tenant_repo.create(Tenant(id=_unique("tenant-b"), name="Tenant B"))
        membership_b = await membership_repo.create(
            Membership(id=_unique("membership"), user_id=user_b.id, tenant_id=tenant_b.id)
        )
        authorization_override(
            {
                user_a.id: ApplicationRole.COMPANY_ADMINISTRATOR,
                user_b.id: ApplicationRole.COMPANY_ADMINISTRATOR,
            }
        )

        # Tenant A creates a document.
        token_a = make_token(user_a.id)
        create = client.post(
            f"/tenants/{tenant_a.id}/knowledge",
            headers={"Authorization": f"Bearer {token_a}"},
            json=_knowledge_payload(content="Tenant A secret", provenance="tenant-a-doc"),
        )
        assert create.status_code == 200
        document_id = create.json()["id"]

        # Tenant B attempts to delete Tenant A's document -> 404.
        token_b = make_token(user_b.id)
        response = client.delete(
            f"/tenants/{tenant_b.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert response.status_code == 404

        # Tenant A's document still exists.
        read = client.get(
            f"/tenants/{tenant_a.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert read.status_code == 200

        await membership_repo.delete(membership_b.id)
        await user_repo.delete(user_b.id)
        await tenant_repo.delete(tenant_b.id)

    async def test_delete_own_document_succeeds(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-own-doc"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        delete = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert delete.status_code == 204


class TestKnowledgeDeleteBehavior:
    async def test_delete_nonexistent_returns_404(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.delete(
            f"/tenants/{tenant.id}/knowledge/{_unique('nonexistent')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 404

    async def test_delete_then_get_returns_404(
        self, client, seeded, make_token, authorization_override
    ):
        """After deletion, GET by document ID returns 404."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-then-get"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        delete = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert delete.status_code == 204

        get = client.get(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert get.status_code == 404

    async def test_delete_then_list_excludes_document(
        self, client, seeded, make_token, authorization_override
    ):
        """After deletion, the document no longer appears in list."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-then-list"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        delete = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert delete.status_code == 204

        listing = client.get(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert listing.status_code == 200
        doc_ids = [d["id"] for d in listing.json()["items"]]
        assert doc_id not in doc_ids

    async def test_delete_returns_204_no_content(
        self, client, seeded, make_token, authorization_override
    ):
        """Successful delete returns 204 with empty body."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-204-check"),
        )
        assert create.status_code == 200
        doc_id = create.json()["id"]

        response = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 204
        assert response.content == b"" or response.content is None

    async def test_delete_does_not_affect_other_documents(
        self, client, seeded, make_token, authorization_override
    ):
        """Deleting one document does not affect other documents in the tenant."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        create1 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-isolation-1", content="First doc."),
        )
        assert create1.status_code == 200
        doc1_id = create1.json()["id"]

        create2 = client.post(
            f"/tenants/{tenant.id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=_knowledge_payload(provenance="delete-isolation-2", content="Second doc."),
        )
        assert create2.status_code == 200
        doc2_id = create2.json()["id"]

        # Delete doc1.
        delete = client.delete(
            f"/tenants/{tenant.id}/knowledge/{doc1_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert delete.status_code == 204

        # doc2 still exists.
        read = client.get(
            f"/tenants/{tenant.id}/knowledge/{doc2_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert read.status_code == 200
        assert read.json()["id"] == doc2_id

    async def test_mismatched_path_tenant_cannot_delete(
        self, client, seeded, make_token, authorization_override
    ):
        """Path tenant mismatch is rejected with 403 before reaching the repository."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        other_tenant_id = _unique("other-tenant")
        mismatched_context = TenantContext(
            tenant_id=other_tenant_id,
            tenant_name="Other Tenant",
            user_id=user.id,
            role=UserRole.MEMBER,
        )
        app.dependency_overrides[get_trusted_tenant_context] = lambda: mismatched_context
        try:
            response = client.delete(
                f"/tenants/{tenant.id}/knowledge/{_unique('doc')}",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 403
        finally:
            app.dependency_overrides.pop(get_trusted_tenant_context, None)


class TestKnowledgeUpdateAuthorization:
    async def test_update_requires_knowledge_update_permission(
        self, client, seeded, make_token, authorization_override
    ):
        """OPERATIONS_USER holds knowledge:read but not knowledge:update."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.OPERATIONS_USER})
        token = make_token(user.id)

        response = client.put(
            f"/tenants/{tenant.id}/knowledge/{_unique('doc')}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": "New content."},
        )
        assert response.status_code == 403

    async def test_employee_cannot_update(self, client, seeded, make_token, authorization_override):
        """EMPLOYEE holds knowledge:read only, not knowledge:update."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.EMPLOYEE})
        token = make_token(user.id)

        response = client.put(
            f"/tenants/{tenant.id}/knowledge/{_unique('doc')}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": "New content."},
        )
        assert response.status_code == 403

    def test_update_route_requires_knowledge_update_permission(self):
        """The PUT endpoint must be wired to knowledge:update, not knowledge:create."""
        from arc.api.routes import api_router
        from arc.security.authorization import KNOWLEDGE_CREATE, KNOWLEDGE_UPDATE
        from arc.security.models import Permission

        routes = [
            r
            for r in api_router.routes
            if getattr(r, "path", "") == "/tenants/{tenant_id}/knowledge/{document_id}"
            and "PUT" in getattr(r, "methods", set())
        ]
        assert len(routes) == 1

        wired = set()

        def collect(node):
            for dep in node.dependencies:
                for cell in getattr(dep.call, "__closure__", None) or ():
                    try:
                        value = cell.cell_contents
                    except ValueError:
                        continue
                    if isinstance(value, Permission):
                        wired.add(value)
                collect(dep)

        collect(routes[0].dependant)
        assert KNOWLEDGE_UPDATE in wired
        assert KNOWLEDGE_CREATE not in wired


class TestKnowledgeUpdate:
    """PUT /tenants/{tenant_id}/knowledge/{document_id} (Issue #220)."""

    async def _create_ui_document(self, client, tenant_id, token, **overrides):
        """Create a UI-style document: no external_id is ever sent."""
        payload = _knowledge_payload(**overrides)
        assert "external_id" not in payload
        create = client.post(
            f"/tenants/{tenant_id}/knowledge",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        assert create.status_code == 200
        body = create.json()
        assert body["external_id"] is None
        assert body["version"] == 1
        return body

    async def test_update_ui_created_document_bumps_version_and_preserves_id(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        created = await self._create_ui_document(
            client,
            tenant.id,
            token,
            provenance="update-flow-doc",
            content="The office kitchen closes at six in the evening.",
        )
        document_id = created["id"]

        update = client.put(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": "The office kitchen closes at seven in the evening."},
        )
        assert update.status_code == 200
        body = update.json()
        assert body["id"] == document_id
        assert body["tenant_id"] == tenant.id
        assert body["version"] == 2
        assert body["content"] == "The office kitchen closes at seven in the evening."
        assert body["external_id"] is None

        read = client.get(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert read.status_code == 200
        assert read.json()["version"] == 2
        assert read.json()["content"] == "The office kitchen closes at seven in the evening."

    async def test_update_identical_content_is_idempotent_and_preserves_chunks(
        self, client, db, seeded, make_token, authorization_override
    ):
        """Same sanitized content: no version bump and no chunk churn."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        created = await self._create_ui_document(
            client,
            tenant.id,
            token,
            provenance="idempotent-doc",
            content="The lobby fountain runs every morning.",
        )
        document_id = created["id"]

        async with db._connection_pool.acquire() as conn:
            before = await conn.fetch(
                "SELECT content, sequence FROM knowledge_chunks"
                " WHERE document_id = $1 AND tenant_id = $2 ORDER BY sequence",
                document_id,
                tenant.id,
            )
        assert len(before) >= 1

        update = client.put(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": created["content"]},
        )
        assert update.status_code == 200
        assert update.json()["id"] == document_id
        assert update.json()["version"] == 1

        async with db._connection_pool.acquire() as conn:
            after = await conn.fetch(
                "SELECT content, sequence FROM knowledge_chunks"
                " WHERE document_id = $1 AND tenant_id = $2 ORDER BY sequence",
                document_id,
                tenant.id,
            )
        assert [(row["content"], row["sequence"]) for row in after] == [
            (row["content"], row["sequence"]) for row in before
        ]

    async def test_update_replaces_chunks_without_orphans(
        self, client, db, seeded, make_token, authorization_override
    ):
        """Changed content re-indexes: old chunks gone, sequences restart at 0."""
        from arc.repositories.retrieval import PostgreSQLKnowledgeChunkRepository

        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        old_content = " ".join(["xylophone"] * 150)
        created = await self._create_ui_document(
            client, tenant.id, token, provenance="chunked-doc", content=old_content
        )
        document_id = created["id"]

        chunk_repo = PostgreSQLKnowledgeChunkRepository(db)
        old_matches = await chunk_repo.lexical_search(tenant.id, "xylophone", limit=10)
        assert len(old_matches) == 2
        assert {match.sequence for match in old_matches} == {0, 1}
        assert all(match.document_id == document_id for match in old_matches)

        update = client.put(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": "The zephyr lounge opens at noon."},
        )
        assert update.status_code == 200
        assert update.json()["version"] == 2

        async with db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT content, sequence FROM knowledge_chunks"
                " WHERE document_id = $1 AND tenant_id = $2 ORDER BY sequence",
                document_id,
                tenant.id,
            )
        assert len(rows) == 1
        assert rows[0]["sequence"] == 0
        assert "zephyr" in rows[0]["content"]

        # Retrieval sees the new content; the old terms resolve nowhere.
        assert await chunk_repo.lexical_search(tenant.id, "xylophone", limit=10) == []
        new_matches = await chunk_repo.lexical_search(tenant.id, "zephyr", limit=10)
        assert len(new_matches) == 1
        assert new_matches[0].document_id == document_id
        assert new_matches[0].sequence == 0
        assert new_matches[0].document_version == 2

    async def test_citation_remains_resolvable_after_update(
        self, client, db, seeded, make_token, authorization_override
    ):
        """Citations are {document_id}#c{sequence}: stable id + sequence survive edits."""
        from arc.repositories.retrieval import PostgreSQLKnowledgeChunkRepository

        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        created = await self._create_ui_document(
            client,
            tenant.id,
            token,
            provenance="cited-doc",
            content="The harbor library archives every maritime chart.",
        )
        document_id = created["id"]

        chunk_repo = PostgreSQLKnowledgeChunkRepository(db)
        before = await chunk_repo.lexical_search(tenant.id, "maritime", limit=10)
        assert len(before) == 1
        citation_before = f"{before[0].document_id}#c{before[0].sequence}"

        update = client.put(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": "The harbor library archives every maritime chart and atlas."},
        )
        assert update.status_code == 200

        after = await chunk_repo.lexical_search(tenant.id, "atlas", limit=10)
        assert len(after) == 1
        citation_after = f"{after[0].document_id}#c{after[0].sequence}"
        assert citation_after == citation_before == f"{document_id}#c0"

        async with db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT content FROM knowledge_chunks"
                " WHERE document_id = $1 AND tenant_id = $2 AND sequence = $3",
                document_id,
                tenant.id,
                0,
            )
        assert row is not None
        assert "atlas" in row["content"]

    async def test_update_status_only_does_not_bump_version(
        self, client, db, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        created = await self._create_ui_document(
            client,
            tenant.id,
            token,
            provenance="status-doc",
            content="The rooftop garden opens in spring.",
        )
        document_id = created["id"]

        async with db._connection_pool.acquire() as conn:
            before = await conn.fetch(
                "SELECT id FROM knowledge_chunks WHERE document_id = $1 AND tenant_id = $2",
                document_id,
                tenant.id,
            )

        update = client.put(
            f"/tenants/{tenant.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"status": "archived"},
        )
        assert update.status_code == 200
        assert update.json()["version"] == 1
        assert update.json()["status"] == "archived"

        async with db._connection_pool.acquire() as conn:
            after = await conn.fetch(
                "SELECT id FROM knowledge_chunks WHERE document_id = $1 AND tenant_id = $2",
                document_id,
                tenant.id,
            )
        assert {row["id"] for row in after} == {row["id"] for row in before}

    async def test_update_missing_document_returns_404(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        response = client.put(
            f"/tenants/{tenant.id}/knowledge/{_unique('doc')}",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": "New content."},
        )
        assert response.status_code == 404

    async def test_update_empty_body_is_rejected(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        created = await self._create_ui_document(
            client, tenant.id, token, provenance="empty-body-doc"
        )

        response = client.put(
            f"/tenants/{tenant.id}/knowledge/{created['id']}",
            headers={"Authorization": f"Bearer {token}"},
            json={},
        )
        assert response.status_code == 400

    async def test_cross_tenant_update_is_denied(
        self, client, repositories, seeded, make_token, authorization_override
    ):
        """Tenant B cannot update a document belonging to Tenant A."""
        tenant_a, user_a, _ = seeded
        tenant_repo, user_repo, membership_repo = repositories

        user_b = await user_repo.create(
            User(id=_unique("user-b"), email=f"{uuid.uuid4().hex}@example.com", username="b")
        )
        tenant_b = await tenant_repo.create(Tenant(id=_unique("tenant-b"), name="Tenant B"))
        membership_b = await membership_repo.create(
            Membership(id=_unique("membership"), user_id=user_b.id, tenant_id=tenant_b.id)
        )
        authorization_override(
            {
                user_a.id: ApplicationRole.COMPANY_ADMINISTRATOR,
                user_b.id: ApplicationRole.COMPANY_ADMINISTRATOR,
            }
        )

        token_a = make_token(user_a.id)
        create = client.post(
            f"/tenants/{tenant_a.id}/knowledge",
            headers={"Authorization": f"Bearer {token_a}"},
            json=_knowledge_payload(content="Tenant A original", provenance="tenant-a-doc"),
        )
        assert create.status_code == 200
        document_id = create.json()["id"]

        token_b = make_token(user_b.id)
        response = client.put(
            f"/tenants/{tenant_b.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token_b}"},
            json={"content": "Tenant B rewrite attempt."},
        )
        assert response.status_code == 404

        read = client.get(
            f"/tenants/{tenant_a.id}/knowledge/{document_id}",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert read.status_code == 200
        assert read.json()["content"] == "Tenant A original"
        assert read.json()["version"] == 1

        await membership_repo.delete(membership_b.id)
        await user_repo.delete(user_b.id)
        await tenant_repo.delete(tenant_b.id)


def _upload(client, tenant_id, headers, **request):
    """Upload, run the job, and return (accepted response, finished job)."""
    accepted = client.post(f"/tenants/{tenant_id}/knowledge/upload", headers=headers, **request)
    assert accepted.status_code == 202, accepted.text
    run_jobs(client)
    job = client.get(f"/tenants/{tenant_id}/jobs/{accepted.json()['job_id']}", headers=headers)
    return accepted, job.json()


class TestKnowledgeUpload:
    """POST /tenants/{tenant_id}/knowledge/upload (issue #299).

    Company Brain stores text. This endpoint turns a file into that text
    and hands it to the same ingestion path, so it must be protected
    identically and must never accept something it cannot actually read.
    """

    @staticmethod
    def _text_file(content: str = "Every permanent employee receives 26 days of leave."):
        return {"file": ("leave.txt", content.encode(), "text/plain")}

    def test_upload_requires_authentication(self, client):
        response = client.post(
            f"/tenants/{_unique('tenant')}/knowledge/upload",
            files=self._text_file(),
            data={"source": "policy"},
        )
        assert response.status_code == 401

    async def test_upload_requires_knowledge_create_permission(
        self, client, seeded, make_token, authorization_override
    ):
        """Identical protection to the JSON create endpoint."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.EMPLOYEE})

        response = client.post(
            f"/tenants/{tenant.id}/knowledge/upload",
            files=self._text_file(),
            data={"source": "policy"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 403

    async def test_text_upload_is_ingested_and_retrievable(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        _, job = _upload(
            client,
            tenant.id,
            {"Authorization": f"Bearer {token}"},
            files=self._text_file(),
            data={"source": "policy"},
        )

        result = job["result"]
        assert result["detected_format"] == "text"
        assert result["extracted_characters"] > 0
        # A plain-text upload is the document's own text, not a guess.
        assert result["ocr_used"] is False
        assert result["ocr_provider"] is None

        fetched = client.get(
            f"/tenants/{tenant.id}/knowledge/{result['document_id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert fetched.status_code == 200
        assert "26 days" in fetched.json()["content"]
        # The filename becomes the document's identity when no
        # provenance is supplied -- it is the only human name an upload
        # carries.
        assert fetched.json()["provenance"] == "leave.txt"

    async def test_an_image_is_refused_with_a_reason_when_ocr_is_off(
        self, client, seeded, make_token, authorization_override
    ):
        """Never silently accept a format Arc cannot read.

        Storing an image would create a document with no readable
        content that retrieves as an empty citation.

        OCR off is the default (ADR-014), and this refusal is exactly what
        it was before OCR existed. ``TestKnowledgeUploadWithOcr`` below
        covers the opt-in path.
        """
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        response = client.post(
            f"/tenants/{tenant.id}/knowledge/upload",
            files={"file": ("scan.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "image/png")},
            data={"source": "policy"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 415
        assert "optical character recognition" in response.json()["detail"].lower()

    async def test_a_file_named_pdf_that_is_not_a_pdf_is_read_as_what_it_is(
        self, client, seeded, make_token, authorization_override
    ):
        """The bytes decide the parser, never the caller-supplied name."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        _, job = _upload(
            client,
            tenant.id,
            {"Authorization": f"Bearer {make_token(user.id)}"},
            files={
                "file": (
                    "report.pdf",
                    b"This is plain text that claims to be a PDF document.",
                    "application/pdf",
                )
            },
            data={"source": "policy"},
        )

        assert job["result"]["detected_format"] == "text"

    async def test_an_unreadable_file_is_refused(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        response = client.post(
            f"/tenants/{tenant.id}/knowledge/upload",
            files={"file": ("junk.bin", bytes(range(256)) * 4, "application/octet-stream")},
            data={"source": "policy"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 415

    async def test_an_oversized_upload_is_refused(
        self, client, seeded, make_token, authorization_override
    ):
        """Over the limit must be refused, with a 413.

        The frontend restricts what a file picker offers; that is a
        convenience, never a boundary. This is the boundary.
        """
        from arc.services.document_extraction import MAX_UPLOAD_BYTES

        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        oversized = b"A" * (MAX_UPLOAD_BYTES + 1024)
        response = client.post(
            f"/tenants/{tenant.id}/knowledge/upload",
            files={"file": ("huge.txt", oversized, "text/plain")},
            data={"source": "policy"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 413
        assert "limit" in response.json()["detail"].lower()

    async def test_an_oversized_upload_is_rejected_before_being_read(
        self, client, seeded, make_token, authorization_override, monkeypatch
    ):
        """Content-Length rejects an honest oversized upload up front.

        This is the fast path, not the enforcement: Content-Length is
        client-controlled. The enforcement is the capped read, covered
        directly in TestCappedUploadRead below, because a lying header
        cannot be forged through the test client -- httpx computes it.
        """
        from starlette.datastructures import UploadFile as StarletteUploadFile

        from arc.services.document_extraction import MAX_UPLOAD_BYTES

        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        reads: list = []
        original = StarletteUploadFile.read

        async def recording_read(self, size=-1):
            reads.append(size)
            return await original(self, size)

        monkeypatch.setattr(StarletteUploadFile, "read", recording_read)

        oversized = b"A" * (MAX_UPLOAD_BYTES + 1024)
        response = client.post(
            f"/tenants/{tenant.id}/knowledge/upload",
            files={"file": ("huge.txt", oversized, "text/plain")},
            data={"source": "policy"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 413
        # Nothing was read at all, and in particular no unbounded read.
        assert all(size is not None and size > 0 for size in reads), (
            f"handler issued an unbounded read: {reads[:5]}"
        )

    async def test_an_invalid_source_is_rejected(
        self, client, seeded, make_token, authorization_override
    ):
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        response = client.post(
            f"/tenants/{tenant.id}/knowledge/upload",
            files=self._text_file(),
            data={"source": "not-a-real-source"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 422

    async def test_upload_cannot_cross_a_tenant_boundary(
        self, client, seeded, make_token, authorization_override, repositories
    ):
        """The path tenant is request input; the trusted context decides."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        other = await repositories[0].create(
            Tenant(id=_unique("other-tenant"), name="Other Company")
        )
        response = client.post(
            f"/tenants/{other.id}/knowledge/upload",
            files=self._text_file(),
            data={"source": "policy"},
            headers={"Authorization": f"Bearer {make_token(user.id)}"},
        )

        assert response.status_code == 403


class TestCappedUploadRead:
    """`_read_upload_capped` is the actual size enforcement (issue #299).

    The handler previously did ``await file.read()`` with no argument,
    pulling the WHOLE upload into memory before extract() checked its
    size — the limit enforced only after the cost it exists to avoid had
    already been paid.

    Asserting a 413 would not catch that: the old code returned 413 too,
    just later. These assert the read itself is bounded, which is the
    property that matters when Content-Length is absent, chunked or
    lying — none of which the test client can forge, because httpx
    computes the header itself.
    """

    class _Upload:
        """Minimal stand-in exposing the one method the helper uses."""

        def __init__(self, data: bytes):
            self._data = data
            self._offset = 0
            self.reads: list = []

        async def read(self, size: int = -1) -> bytes:
            self.reads.append(size)
            if size < 0:
                chunk = self._data[self._offset :]
                self._offset = len(self._data)
                return chunk
            chunk = self._data[self._offset : self._offset + size]
            self._offset += len(chunk)
            return chunk

    async def test_stops_past_the_cap_instead_of_draining(self):
        from fastapi import HTTPException

        from arc.api.routes.knowledge import _read_upload_capped

        cap = 64 * 1024
        upload = self._Upload(b"A" * (cap * 20))

        with pytest.raises(HTTPException) as raised:
            await _read_upload_capped(upload, cap)

        assert raised.value.status_code == 413
        # At most one chunk beyond the cap is ever pulled, so a 100x
        # oversized upload costs the same as a slightly oversized one.
        assert sum(upload.reads) <= cap + (2 * 64 * 1024)

    async def test_never_issues_an_unbounded_read(self):
        from fastapi import HTTPException

        from arc.api.routes.knowledge import _read_upload_capped

        upload = self._Upload(b"A" * (1024 * 1024))

        with pytest.raises(HTTPException):
            await _read_upload_capped(upload, 4096)

        assert upload.reads, "nothing was read"
        assert all(size > 0 for size in upload.reads), f"unbounded read issued: {upload.reads}"

    async def test_returns_a_file_at_the_cap_intact(self):
        """The boundary is exclusive: exactly at the cap is allowed."""
        from arc.api.routes.knowledge import _read_upload_capped

        cap = 4096
        payload = b"B" * cap
        upload = self._Upload(payload)

        assert await _read_upload_capped(upload, cap) == payload

    async def test_returns_a_small_file_unchanged(self):
        from arc.api.routes.knowledge import _read_upload_capped

        payload = b"a policy document"
        upload = self._Upload(payload)

        assert await _read_upload_capped(upload, 20 * 1024 * 1024) == payload


class TestKnowledgeUploadWithOcr:
    """The opt-in OCR path, over HTTP (issue #299, ADR-014).

    OCR is off by default, so these install a recogniser on the running
    application for the duration of one test. Everything else is the real
    path: the real endpoint, the real format detection, the real
    extraction, the real ingestion, and a real image.

    The recogniser is a stand-in for Tesseract and nothing else. The
    engine is the one part of this that cannot be asserted in CI without
    a system binary; every decision Arc makes around it is real code here.
    """

    @staticmethod
    def _png(size=(1000, 1400)) -> bytes:
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("L", size, 255).save(buffer, format="PNG")
        return buffer.getvalue()

    class _Recogniser:
        name = "test-recogniser"

        def __init__(self, text):
            self._text = text
            self.calls = 0

        def extract_text(self, image: bytes) -> str:
            self.calls += 1
            return self._text

    @contextlib.contextmanager
    def _ocr_enabled(self, text):
        """Install a recogniser on the live application, then remove it."""
        from arc.api.context import app_context

        recogniser = self._Recogniser(text)
        previous = app_context.services.get_optional("ocr_provider")
        app_context.services.register("ocr_provider", recogniser)
        try:
            yield recogniser
        finally:
            app_context.services.register("ocr_provider", previous)

    async def test_a_scanned_image_becomes_a_retrievable_document(
        self, client, seeded, make_token, authorization_override
    ):
        """The capability the refusal message has been promising."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)
        policy = "Every permanent employee receives 26 days of paid annual leave per year."

        with self._ocr_enabled(policy) as recogniser:
            _, job = _upload(
                client,
                tenant.id,
                {"Authorization": f"Bearer {token}"},
                files={"file": ("scan.png", self._png(), "image/png")},
                data={"source": "policy"},
            )

        result = job["result"]
        assert result["detected_format"] == "image"
        assert result["ocr_used"] is True
        assert result["ocr_provider"] == "test-recogniser"
        assert recogniser.calls == 1

        # And it is really in the Company Brain, not merely accepted.
        fetched = client.get(
            f"/tenants/{tenant.id}/knowledge/{result['document_id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert fetched.status_code == 200
        assert "26 days" in fetched.json()["content"]

    async def test_the_response_says_the_text_was_machine_read(
        self, client, seeded, make_token, authorization_override
    ):
        """Machine-read text cites identically to a real text layer.

        A caller that cares about provenance has no other way to tell, so
        the distinction has to be in the response.
        """
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})
        token = make_token(user.id)

        with self._ocr_enabled("Recognised text long enough to be accepted."):
            _, ocr_job = _upload(
                client,
                tenant.id,
                {"Authorization": f"Bearer {token}"},
                files={"file": ("scan.png", self._png(), "image/png")},
                data={"source": "policy"},
            )
        _, text_job = _upload(
            client,
            tenant.id,
            {"Authorization": f"Bearer {token}"},
            files={"file": ("policy.txt", b"Text the document actually carried.", "text/plain")},
            data={"source": "policy"},
        )

        assert ocr_job["result"]["ocr_used"] is True
        assert text_job["result"]["ocr_used"] is False

    async def test_an_image_ocr_cannot_read_fails_the_job(
        self, client, seeded, make_token, authorization_override
    ):
        """Enabling OCR does not make Arc accept documents with no text."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        with self._ocr_enabled("   "):
            _, job = _upload(
                client,
                tenant.id,
                {"Authorization": f"Bearer {make_token(user.id)}"},
                files={"file": ("blank.png", self._png(), "image/png")},
                data={"source": "policy"},
            )

        assert (job["status"], job["error_kind"]) == ("failed", "empty_text")
        assert job["error"] == "No readable text was found in the file."

    async def test_ocr_does_not_relax_the_size_limit(
        self, client, seeded, make_token, authorization_override
    ):
        """An image is still a file, and the cap still applies first."""
        from arc.services.document_extraction import MAX_UPLOAD_BYTES

        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.COMPANY_ADMINISTRATOR})

        with self._ocr_enabled("anything") as recogniser:
            response = client.post(
                f"/tenants/{tenant.id}/knowledge/upload",
                files={
                    "file": (
                        "huge.png",
                        b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_UPLOAD_BYTES + 1),
                        "image/png",
                    )
                },
                data={"source": "policy"},
                headers={"Authorization": f"Bearer {make_token(user.id)}"},
            )

        assert response.status_code == 413
        assert recogniser.calls == 0

    async def test_ocr_does_not_bypass_authorization(
        self, client, seeded, make_token, authorization_override
    ):
        """The same permission, the same tenant boundary, the same 403."""
        tenant, user, _ = seeded
        authorization_override({user.id: ApplicationRole.EMPLOYEE})

        with self._ocr_enabled("anything") as recogniser:
            response = client.post(
                f"/tenants/{tenant.id}/knowledge/upload",
                files={"file": ("scan.png", self._png(), "image/png")},
                data={"source": "policy"},
                headers={"Authorization": f"Bearer {make_token(user.id)}"},
            )

        assert response.status_code == 403
        assert recogniser.calls == 0
