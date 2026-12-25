"""The Skill endpoints: who may call them, what they accept and what they return."""

import pytest
from conftest import approve
from skill_support import definition, publish_via_api, tool_step, unique

from arc.domain.models import Membership, User, UserRole
from arc.security.models import ApplicationRole

ADMIN, OPERATIONS, EMPLOYEE = (
    ApplicationRole.COMPANY_ADMINISTRATOR,
    ApplicationRole.OPERATIONS_USER,
    ApplicationRole.EMPLOYEE,
)
GRANT = definition(
    tool_step("grant_temporary_access", input={"justification": "{inputs.why}"}),
    inputs=[{"name": "why", "label": "Reason"}],
    outputs={"granted": "{steps.act.granted}"},
)


@pytest.fixture
async def company(client, repositories, seeded, make_token, authorization_override):
    """The seeded company with one person per role, and a caller for each."""
    tenant, admin, _ = seeded
    people = {ADMIN: admin.id}
    for role in (OPERATIONS, EMPLOYEE):
        user = await repositories[1].create(
            User(id=unique("user"), email=f"{unique('u')}@example.com", username="person")
        )
        await repositories[2].create(
            Membership(id=unique("m"), user_id=user.id, tenant_id=tenant.id, role=UserRole.MEMBER)
        )
        people[role] = user.id
    authorization_override({user_id: role for role, user_id in people.items()})

    def call(method, path, role=ADMIN, **kwargs):
        headers = {"Authorization": f"Bearer {make_token(people[role])}"} if role else {}
        return client.request(method, f"/tenants/{tenant.id}{path}", headers=headers, **kwargs)

    call.tenant = tenant
    call.people = people
    call.publish = lambda content=None, **options: publish_via_api(
        client,
        tenant.id,
        {"Authorization": f"Bearer {make_token(admin.id)}"},
        content,
        **options,
    )
    return call


async def test_a_skill_from_draft_to_history(company):
    created = company(
        "POST", "/skills", json={"name": "Access", "purpose": "Give access", "definition": GRANT}
    )
    assert created.status_code == 200
    body = created.json()
    skill = f"/skills/{body['id']}"
    assert (body["published"], body["published_version"], body["draft_version"]) == (None, None, 1)
    assert body["tools"] == ["grant_temporary_access"]
    assert body["inputs"][0]["name"] == "why"
    assert body["draft"]["problems"] == [] and body["draft"]["origin"] == "person"

    broken = definition(tool_step("send_money"))
    saved = company("PUT", f"{skill}/draft", json={"definition": broken}).json()
    assert saved["draft"]["problems"] == [
        "Step Call send_money: there is no tool named send_money."
    ]
    refused = company("POST", f"{skill}/versions/2/publish", json={})
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "Step Call send_money: there is no tool named send_money.",
    )
    assert company("POST", f"{skill}/versions/2/reject", json={"note": "No"}).status_code == 200
    company("PUT", f"{skill}/draft", json={"definition": GRANT, "name": "Access for a day"})
    published = company("POST", f"{skill}/versions/3/publish", json={}).json()
    assert published["name"] == "Access for a day"
    assert published["published"]["published_by"] == company.people[ADMIN]
    assert published["draft"] is None

    versions = company("GET", f"{skill}/versions").json()
    assert versions["total"] == 2
    assert [(v["version"], v["status"]) for v in versions["items"]] == [
        (3, "published"),
        (2, "rejected"),
    ]
    assert company("GET", f"{skill}/versions/2").json()["definition"]["steps"][0]["tool"] == (
        "send_money"
    )
    assert company("GET", f"{skill}/versions/9").status_code == 404
    listed = company("GET", "/skills").json()
    assert listed["total"] == 1 and listed["items"][0]["published_version"] == 3
    assert "definition" not in str(listed)

    assert company("PUT", f"{skill}/status", json={"status": "archived"}).status_code == 200
    assert company("POST", f"{skill}/runs", json={"inputs": {"why": "x"}}).status_code == 409
    assert company("PUT", f"{skill}/status", json={"status": "gone"}).status_code == 422
    assert company("POST", f"{skill}/review/dismiss", json={}).status_code == 200
    kept = company("DELETE", skill)
    assert (kept.status_code, kept.json()["detail"]) == (
        409,
        "This skill was published. Archive it instead, so its past runs stay readable.",
    )

    body = {"name": "Only a draft", "purpose": "p", "definition": definition()}
    draft = f"/skills/{company('POST', '/skills', json=body).json()['id']}"
    assert company("DELETE", draft).status_code == 204
    assert company("GET", draft).status_code == 404


async def test_a_run_from_start_to_the_resume(company, db):
    skill_id = company.publish(GRANT, name="Access")
    started = company("POST", f"/skills/{skill_id}/runs", OPERATIONS, json={"inputs": {"why": "d"}})
    assert started.status_code == 200
    run = started.json()
    assert run["status"] == "approval_required" and run["finished_at"] is None
    assert run["steps"][0]["status"] == "waiting"
    path = f"/skill-runs/{run['id']}"
    assert company("POST", f"{path}/resume", OPERATIONS).status_code == 409

    approval = company("GET", f"/approvals/{run['approval_id']}").json()
    assert (approval["run_id"], approval["skill_id"]) == (run["id"], skill_id)
    assert approval["agent_run_id"] is None
    await approve(db, company.tenant.id, run["approval_id"])

    # Even an administrator cannot continue the run of somebody else.
    assert company("POST", f"{path}/resume", ADMIN).status_code == 404
    done = company("POST", f"{path}/resume", OPERATIONS).json()
    assert (done["status"], done["outputs"]) == ("succeeded", {"granted": True})
    assert company("GET", path, OPERATIONS).json()["steps"][0]["status"] == "done"

    listed = company("GET", "/skill-runs", params={"skill_id": skill_id}).json()
    assert listed["total"] == 1 and "steps" not in listed["items"][0]
    assert company("GET", "/skill-runs", params={"skill_id": "other"}).json()["total"] == 0
    # Without skill:read a person sees their own runs only, and this is not one.
    assert company("GET", "/skill-runs", EMPLOYEE).json()["total"] == 0
    assert company("GET", path, EMPLOYEE).status_code == 404
    usage = company("GET", "/observability/usage-summary").json()["skills"]
    assert (usage["total_executions"], usage["succeeded"], usage["refused"]) == (1, 1, 0)


async def test_inputs_that_do_not_fit_are_named(company):
    skill_id = company.publish(GRANT)
    response = company("POST", f"/skills/{skill_id}/runs", json={"inputs": {"reason": "x"}})
    assert response.status_code == 400
    assert response.json()["detail"] == "There is no input reason. Reason (why) is missing."


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "purpose": "p"},
        {"name": "", "purpose": "p", "definition": definition()},
        {"name": "x", "purpose": "p", "definition": {"steps": []}},
        {"name": "x", "purpose": "p", "definition": {"steps": ["Do it"]}},
        {"name": "x", "purpose": "p", "definition": definition(allowed_tools=["look"])},
        {"name": "x", "purpose": "p", "definition": definition(outputs={"x": "{inputs.nothing}"})},
    ],
)
async def test_a_malformed_skill_is_refused(company, body):
    assert company("POST", "/skills", json=body).status_code == 422


async def test_a_name_is_used_once(company):
    company.publish(name="Refund")
    body = {"name": "Refund", "purpose": "p", "definition": definition()}
    response = company("POST", "/skills", json=body)
    assert response.status_code == 409 and "already has a skill" in response.json()["detail"]


async def test_every_endpoint_asks_for_its_permission(company):
    skill_id = company.publish()
    skill = f"/skills/{skill_id}"
    draft = {"definition": definition()}
    company("PUT", f"{skill}/draft", json=draft)
    # path, body, roles besides the administrator
    calls = [
        ("GET", "/skills", None, {OPERATIONS}),
        ("GET", skill, None, {OPERATIONS}),
        ("GET", f"{skill}/versions", None, {OPERATIONS}),
        ("GET", f"{skill}/versions/1", None, {OPERATIONS}),
        ("POST", f"{skill}/runs", {}, {OPERATIONS}),
        ("POST", "/skill-runs/none/resume", None, {OPERATIONS}),
        ("POST", "/skills", {"name": "n", "purpose": "p", **draft}, set()),
        ("PUT", f"{skill}/draft", draft, set()),
        ("POST", f"{skill}/versions/9/publish", {}, set()),
        ("POST", f"{skill}/versions/9/reject", {}, set()),
        ("PUT", f"{skill}/status", {"status": "active"}, set()),
        ("POST", f"{skill}/review/dismiss", {}, set()),
        ("DELETE", skill, None, set()),
    ]
    for method, path, body, others in calls:
        assert company(method, path, None, json=body).status_code == 401, path
        for role in (OPERATIONS, EMPLOYEE):
            allowed = role in others
            status = company(method, path, role, json=body).status_code
            assert (status != 403) is allowed, (method, path, role, status)
