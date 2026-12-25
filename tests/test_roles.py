"""Application roles stored per company, and the first platform administrator."""

import uuid

from fastapi.testclient import TestClient
from skill_support import definition

from arc.main import app
from arc.security.models import ApplicationRole
from arc.setup.reference_data import seed_reference_data

ADMIN = ApplicationRole.COMPANY_ADMINISTRATOR
EMPLOYEE = ApplicationRole.EMPLOYEE


def _id(prefix: str) -> str:
    return f"roles-{prefix}-{uuid.uuid4().hex[:10]}"


async def _tenant(repositories):
    from arc.domain.models import Tenant

    return (await repositories[0].create(Tenant(id=_id("tenant"), name="Roles"))).id


async def _user(db, repositories, memberships=(), platform=False) -> str:
    from arc.domain.models import Membership, User

    email = f"{uuid.uuid4().hex}@example.com"
    if platform:
        await db.ensure_platform_admin(email)
        user_id = (await repositories[1].get_by_email(email)).id
    else:
        user_id = (await repositories[1].create(User(id=_id("user"), email=email))).id
    for tenant_id, role in memberships:
        await repositories[2].create(
            Membership(id=_id("m"), user_id=user_id, tenant_id=tenant_id, application_role=role)
        )
    return user_id


def _auth(make_token, user_id):
    return {"Authorization": f"Bearer {make_token(user_id)}"}


def _create_skill(client, tenant_id, headers):
    return client.post(
        f"/tenants/{tenant_id}/skills",
        headers=headers,
        json={"name": _id("skill"), "purpose": "p", "definition": definition()},
    )


def _set_role(client, tenant_id, user_id, role, headers):
    return client.put(
        f"/tenants/{tenant_id}/memberships/{user_id}",
        headers=headers,
        json={"application_role": role},
    )


async def test_role_is_per_company(client, db, repositories, make_token):
    a, b = await _tenant(repositories), await _tenant(repositories)
    person = _auth(make_token, await _user(db, repositories, [(a, ADMIN), (b, EMPLOYEE)]))

    assert _create_skill(client, a, person).status_code == 200
    assert _create_skill(client, b, person).status_code == 403
    # tenant:update is the caller's own company only.
    assert client.put(f"/tenants/{a}", headers=person, json={"name": "A"}).status_code == 200
    assert client.put(f"/tenants/{b}", headers=person, json={"name": "B"}).status_code == 403
    # A global permission is for platform administrators.
    assert client.get("/platform/tenants", headers=person).status_code == 403

    me = client.get("/auth/me", headers=person).json()
    assert me["role"] is None and me["permissions"] == []
    by_tenant = {m["tenant_id"]: m for m in me["memberships"]}
    assert by_tenant[a]["application_role"] == "company_administrator"
    assert "skill:create" in by_tenant[a]["permissions"]
    assert "skill:create" not in by_tenant[b]["permissions"]


async def test_role_change_applies_on_the_next_request(client, db, repositories, make_token):
    a = await _tenant(repositories)
    admin = _auth(make_token, await _user(db, repositories, [(a, ADMIN)]))
    member_id = await _user(db, repositories, [(a, EMPLOYEE)])
    member = _auth(make_token, member_id)
    assert _create_skill(client, a, member).status_code == 403

    assert _set_role(client, a, member_id, "company_administrator", admin).status_code == 200

    assert _create_skill(client, a, member).status_code == 200
    people = client.get(f"/tenants/{a}/users", headers=admin).json()["items"]
    assert {p["id"]: p["application_role"] for p in people}[member_id] == "company_administrator"


async def test_role_change_refusals(client, db, repositories, make_token):
    a, b = await _tenant(repositories), await _tenant(repositories)
    admin_id = await _user(db, repositories, [(a, ADMIN)])
    admin = _auth(make_token, admin_id)
    member_id = await _user(db, repositories, [(a, EMPLOYEE)])
    other_id = await _user(db, repositories, [(b, EMPLOYEE)])
    platform = _auth(make_token, await _user(db, repositories, platform=True))

    own = _set_role(client, a, admin_id, "employee", admin)
    assert (own.status_code, own.json()["detail"]) == (409, "You cannot change your own role.")

    # The only company administrator stays, whoever asks and however.
    last = _set_role(client, a, admin_id, "employee", platform)
    assert last.status_code == 409 and "only company administrator" in last.json()["detail"]
    removal = client.delete(f"/tenants/{a}/memberships/{admin_id}", headers=platform)
    assert removal.status_code == 409 and "only company administrator" in removal.json()["detail"]

    assert _set_role(client, a, member_id, "platform_administrator", admin).status_code == 422
    assert (
        client.post(
            f"/tenants/{a}/memberships",
            headers=admin,
            json={"user_id": other_id, "application_role": "platform_administrator"},
        ).status_code
        == 422
    )

    # Another company's members.
    assert _set_role(client, b, other_id, "company_administrator", admin).status_code == 403
    assert _set_role(client, a, other_id, "company_administrator", admin).status_code == 404

    # An employee administers nobody.
    member = _auth(make_token, member_id)
    assert _set_role(client, a, admin_id, "employee", member).status_code == 403

    added = client.post(
        f"/tenants/{a}/memberships",
        headers=admin,
        json={"user_id": other_id, "application_role": "operations_user"},
    )
    assert added.json()["application_role"] == "operations_user"


async def test_platform_administrator_has_no_automatic_customer_access(
    client, db, repositories, make_token
):
    a = await _tenant(repositories)
    platform = _auth(make_token, await _user(db, repositories, platform=True))
    member_id = await _user(db, repositories, [(a, EMPLOYEE)])

    assert client.get("/platform/tenants", headers=platform).status_code == 200
    assert client.get(f"/tenants/{a}/skills", headers=platform).status_code == 403
    assert _set_role(client, a, member_id, "company_administrator", platform).status_code == 200


async def test_platform_admin_email_is_provisioned_once(db, monkeypatch):
    email = f"{_id('first')}@example.com"
    for spelling in (email, email.upper()):
        monkeypatch.setenv("PLATFORM_ADMIN_EMAIL", spelling)
        with TestClient(app):
            pass

    async with db.transaction() as conn:
        rows = await conn.fetch(
            "SELECT is_platform_admin FROM users WHERE LOWER(email) = $1", email
        )
    assert [row["is_platform_admin"] for row in rows] == [True]


async def test_demo_people_are_seeded_with_their_roles(db):
    async with db.transaction() as conn:
        await seed_reference_data(conn)
        rows = await conn.fetch(
            "SELECT id, application_role FROM memberships WHERE id LIKE 'ref-acme-%'"
        )
        platform = await conn.fetchval(
            "SELECT is_platform_admin FROM users WHERE id = 'ref-platform-admin'"
        )
    assert platform is True
    assert {row["id"].removeprefix("ref-acme-technologies-"): row[1] for row in rows} == {
        "company-admin": "company_administrator",
        "ops-user": "operations_user",
        "employee-1": "employee",
        "employee-2": "employee",
    }
