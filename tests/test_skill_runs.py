"""What a run of a Skill does: rules, decisions, actions, approvals, and what it leaves behind."""

import json

import pytest
from conftest import approve
from skill_support import build_engine, definition, publish_skill, tool_step

from arc.db.connection import NotFoundError
from arc.domain.models import ApprovalStatus, SkillStatus, TenantContext, UserRole
from arc.domain.skill_definition import SkillDefinition
from arc.repositories.skills import SkillStateError
from arc.security.authorization import AuthorizationService
from arc.security.models import ApplicationRole
from arc.services.pii import PiiGuardError, PiiGuardService
from arc.services.skill_evaluation import SkillInputError

SOURCE = {"document_id": "doc-1", "quote": "Large orders need a manager."}
ORDER = {"name": "order", "label": "Order number"}
AMOUNT = {"name": "amount", "label": "Amount", "type": "number"}

CHECK = {
    "id": "limit",
    "kind": "check",
    "title": "Not above the limit",
    "require": [{"left": "inputs.amount", "op": "lte", "right": 1000}],
    "otherwise": "{inputs.amount} is above the limit of 1000.",
    "sources": [SOURCE],
}
ROUTE = {
    "id": "route",
    "kind": "decide",
    "title": "Who decides",
    "cases": [{"when": [{"left": "inputs.amount", "op": "gt", "right": 100}], "value": "manager"}],
    "default": "automatic",
}
MANAGER = {
    "id": "manager",
    "kind": "approval",
    "title": "Manager approves",
    "when": [{"left": "steps.route.value", "op": "eq", "right": "manager"}],
    "message": "Pay {inputs.amount} for {inputs.order}?",
}
LOOK = tool_step("look", "look", input={"order": "{inputs.order}"})
PAY = tool_step("pay", "pay", input={"order": "{inputs.order}", "amount": "{inputs.amount}"})


def order_skill(*steps, **parts):
    return definition(*steps, inputs=[ORDER, AMOUNT], **parts)


@pytest.fixture
async def env(db, repositories):
    return await build_engine(db, repositories)


def statuses(run):
    return [step.status.value for step in run.steps]


async def approvals_of(env):
    return (await env.approvals.list_requests_paginated(env.context, 50, 0))[0]


async def reject(env, approval_id):
    await env.approvals.decide_request(
        env.context, "approver-1", approval_id, ApprovalStatus.REJECTED
    )


class TestRunning:
    async def test_a_run_checks_decides_acts_and_returns_its_outputs(self, env):
        run = await env.run(
            order_skill(
                CHECK,
                ROUTE,
                MANAGER,
                LOOK,
                outputs={"route": "{steps.route.value}", "text": "Ref {steps.look.reference}"},
                verify=[{"left": "steps.look.reference", "op": "exists"}],
            ),
            {"order": "A-1", "amount": "50"},
        )

        assert run.status.value == "succeeded"
        assert statuses(run) == ["done", "done", "skipped", "done"]
        assert run.outputs == {"route": "automatic", "text": "Ref R-1"}
        assert env.calls == [("look", {"order": "A-1", "amount": None})]
        assert run.steps[0].sources == [SOURCE]
        assert run.steps[3].detail == "reference: R-1, order: A-1"
        stored = await env.engine.get_run(env.context, run.id)
        assert statuses(stored) == statuses(run)
        assert stored.outputs == run.outputs and stored.finished_at

    async def test_a_rule_that_says_no_is_a_refusal_with_its_reason(self, env):
        run = await env.run(order_skill(CHECK, LOOK), {"order": "A-1", "amount": 5000})

        assert (run.status.value, run.reason) == ("refused", "5000 is above the limit of 1000.")
        assert run.error_kind is None
        assert statuses(run) == ["refused", "pending"]
        assert run.steps[0].detail == run.reason
        assert env.calls == []

    async def test_an_exception_skips_the_rule_it_is_about(self, env):
        guarded = {**CHECK, "when": [{"left": "inputs.order", "op": "ne", "right": "VIP"}]}
        run = await env.run(order_skill(guarded, LOOK), {"order": "VIP", "amount": 5000})
        assert statuses(run) == ["skipped", "done"]

    async def test_a_value_that_is_missing_stops_the_run(self, env):
        skipped = {**LOOK, "when": [{"left": "inputs.amount", "op": "gt", "right": 100}]}
        run = await env.run(
            order_skill(skipped, tool_step("look", "again", input={"order": "{steps.look.order}"})),
            {"order": "A-1", "amount": 5},
        )
        assert (run.status.value, run.error_kind) == ("failed", "missing_value")
        assert run.reason == "steps.look.order has no value."
        assert env.calls == []

    @pytest.mark.parametrize(
        ("tool", "status", "kind"),
        [
            ("boom", "failed", "execution_error"),
            ("never", "denied", "tool_denied"),
        ],
    )
    async def test_a_failing_step_stops_the_run(self, env, tool, status, kind):
        run = await env.run(
            order_skill(
                LOOK, tool_step(tool, "bad", input={"order": "x"}), {**LOOK, "id": "after"}
            ),
            {"order": "A-1", "amount": 1},
        )
        assert (run.status.value, run.error_kind) == (status, kind)
        assert statuses(run)[0] == "done" and statuses(run)[2] == "pending"
        assert "secret detail" not in run.reason
        assert [name for name, _ in env.calls].count("look") == 1

    async def test_a_value_the_tool_does_not_accept_never_reaches_it(self, env):
        run = await env.run(
            order_skill(tool_step("look", "bad", input={"order": "{inputs.amount}"})),
            {"order": "A-1", "amount": 1},
        )
        assert (run.status.value, run.error_kind) == ("failed", "invalid_input")
        assert env.calls == []

    async def test_a_final_check_that_does_not_hold_fails_the_run(self, env):
        run = await env.run(
            order_skill(LOOK, verify=[{"left": "steps.look.reference", "op": "eq", "right": "X"}]),
            {"order": "A-1", "amount": 1},
        )
        assert (run.status.value, run.error_kind) == ("failed", "verification_failed")
        assert statuses(run) == ["done"]

    async def test_an_unexpected_error_leaves_a_failed_run(self, env, monkeypatch):
        async def broken(*args, **kwargs):
            raise RuntimeError("database is gone")

        monkeypatch.setattr(env.tools, "execute_tool", broken)
        with pytest.raises(RuntimeError):
            await env.run(order_skill(LOOK), {"order": "A-1", "amount": 1})
        (run,), total = await env.engine.list_runs(env.context, 10, 0)
        assert (total, run.status.value, run.error_kind) == (1, "failed", "internal_error")
        assert "database" not in run.reason


class TestWhoAndWhat:
    async def test_inputs_are_refused_before_a_run_exists(self, env):
        with pytest.raises(SkillInputError, match="There is no input total") as refused:
            await env.run(order_skill(LOOK), {"total": 1, "order": "A-1"})
        assert refused.value.missing == ["amount"]
        assert (await env.engine.list_runs(env.context, 10, 0))[1] == 0

    async def test_only_an_active_skill_with_a_published_version_runs(self, env):
        content = SkillDefinition.model_validate(definition())
        skill = await env.skills.create_skill(
            env.context, name="Draft only", purpose="p", definition=content
        )

        async def start():
            return await env.engine.run(env.context, env.principal, skill.id, {}, env.authorization)

        with pytest.raises(SkillStateError, match="no published version"):
            await start()
        await env.skills.publish(env.context, skill.id, 1)
        assert (await start()).status.value == "succeeded"
        await env.skills.set_status(env.context, skill.id, SkillStatus.PAUSED)
        with pytest.raises(SkillStateError, match="paused"):
            await start()

    async def test_allowed_roles_are_enforced_on_top_of_permissions(self, env):
        run = await env.run(definition(allowed_roles=["company_administrator"]))
        assert (run.status.value, run.error_kind) == ("denied", "role_not_allowed")
        assert statuses(run) == ["pending"]

    async def test_the_tool_permission_still_applies_inside_a_skill(self, env):
        env.authorization = AuthorizationService({"user-1": ApplicationRole.EMPLOYEE})
        run = await env.run(order_skill(LOOK), {"order": "A-1", "amount": 1})
        assert (run.status.value, run.error_kind) == ("denied", "tool_denied")
        # Inside an Agent run the same person may use a harmless tool, but not a gated one.
        run = await env.run(order_skill(LOOK), {"order": "A", "amount": 1}, agent_run_id="agent-1")
        assert run.status.value == "succeeded"
        run = await env.run(order_skill(PAY), {"order": "A", "amount": 1}, agent_run_id="agent-1")
        assert run.status.value == "denied"

    async def test_a_skill_of_another_company_does_not_exist(self, env, db, repositories):
        other = await build_engine(db, repositories)
        skill = await publish_skill(other.skills, other.context)
        with pytest.raises(NotFoundError):
            await env.engine.run(env.context, env.principal, skill.id, {}, env.authorization)

    async def test_an_invalid_context_is_refused(self, env):
        with pytest.raises(ValueError):
            await env.engine.run(None, env.principal, "x", {}, env.authorization)


class TestApprovals:
    async def test_the_run_waits_and_continues_with_its_own_record(self, env):
        paused = await env.run(
            order_skill(
                LOOK,
                ROUTE,
                MANAGER,
                {**LOOK, "id": "last"},
                outputs={"first": "{steps.look.reference}", "last": "{steps.last.reference}"},
            ),
            {"order": "A-1", "amount": 500},
        )
        assert (paused.status.value, paused.reason) == ("approval_required", "Pay 500 for A-1?")
        assert statuses(paused) == ["done", "done", "waiting", "pending"]
        with pytest.raises(SkillStateError, match="Nobody has decided"):
            await env.resume(paused.id)

        await approve(env.db, env.tenant.id, paused.approval_id)
        run = await env.resume(paused.id)

        assert run.id == paused.id and run.status.value == "succeeded"
        assert statuses(run) == ["done"] * 4
        assert run.outputs == {"first": "R-1", "last": "R-2"}
        assert len(env.calls) == 2
        with pytest.raises(SkillStateError, match="not waiting"):
            await env.resume(run.id)

    async def test_an_approval_step_before_a_gated_tool_asks_once(self, env):
        paused = await env.run(order_skill(ROUTE, MANAGER, PAY), {"order": "A-1", "amount": 500})
        (request,) = await approvals_of(env)
        assert request.tool_name == "pay"
        assert json.loads(request.input_summary) == {
            "message": "Pay 500 for A-1?",
            "input": {"order": "A-1", "amount": 500},
        }
        assert statuses(paused) == ["done", "waiting", "waiting"]

        await approve(env.db, env.tenant.id, paused.approval_id)
        run = await env.resume(paused.id)
        assert run.status.value == "succeeded" and statuses(run) == ["done"] * 3
        assert len(await approvals_of(env)) == 1
        assert env.calls == [("pay", {"order": "A-1", "amount": 500})]

    async def test_two_different_questions_are_both_asked(self, env):
        paused = await env.run(
            order_skill(ROUTE, MANAGER, LOOK, PAY), {"order": "A-1", "amount": 500}
        )
        await approve(env.db, env.tenant.id, paused.approval_id)
        again = await env.resume(paused.id)
        assert again.status.value == "approval_required"
        assert again.approval_id != paused.approval_id
        assert statuses(again) == ["done", "done", "done", "waiting"]
        await approve(env.db, env.tenant.id, again.approval_id)
        run = await env.resume(paused.id)
        assert run.status.value == "succeeded"
        assert [name for name, _ in env.calls] == ["look", "pay"]

    async def test_a_rejection_or_a_missed_deadline_refuses_the_run(self, env):
        paused = await env.run(order_skill(ROUTE, MANAGER, PAY), {"order": "A", "amount": 500})
        await reject(env, paused.approval_id)
        run = await env.resume(paused.id)
        assert (run.status.value, run.reason) == ("refused", "The request was rejected.")
        assert run.error_kind == "approval_rejected"
        assert statuses(run) == ["done", "refused", "refused"]

        paused = await env.run(order_skill(PAY), {"order": "B", "amount": 1})
        async with env.db.transaction() as conn:
            await conn.execute(
                "UPDATE approval_requests SET created_at = NOW() - INTERVAL '2 days', "
                "expires_at = NOW() - INTERVAL '1 day' WHERE id = $1",
                paused.approval_id,
            )
        run = await env.resume(paused.id)
        assert (run.status.value, run.error_kind) == ("refused", "approval_expired")
        assert env.calls == []

    async def test_one_approval_lets_only_one_of_two_equal_runs_act(self, env):
        skill = await publish_skill(env.skills, env.context, order_skill(PAY))
        inputs = {"order": "A", "amount": 1}
        first, second = [
            await env.engine.run(env.context, env.principal, skill.id, inputs, env.authorization)
            for _ in range(2)
        ]
        assert first.approval_id == second.approval_id
        await approve(env.db, env.tenant.id, first.approval_id)
        assert (await env.resume(first.id)).status.value == "succeeded"
        again = await env.resume(second.id)
        assert again.status.value == "approval_required"
        assert again.approval_id != first.approval_id
        assert len(env.calls) == 1

    async def test_only_the_person_who_started_it_can_continue(self, env, db, repositories):
        paused = await env.run(order_skill(PAY), {"order": "A", "amount": 1})
        await approve(env.db, env.tenant.id, paused.approval_id)
        for user, tenant in (("user-2", env.tenant.id), ("user-1", "another-company")):
            context = TenantContext(
                tenant_id=tenant, tenant_name="t", user_id=user, role=UserRole.MEMBER
            )
            with pytest.raises(NotFoundError):
                await env.engine.resume(context, env.principal, paused.id, env.authorization)
        assert env.calls == []

    async def test_a_newer_version_does_not_change_a_waiting_run(self, env):
        paused = await env.run(order_skill(ROUTE, MANAGER, LOOK), {"order": "A-1", "amount": 500})
        newer = SkillDefinition.model_validate(
            definition(tool_step("look", input={"order": "NEW"}))
        )
        await env.skills.save_draft(env.context, paused.skill_id, newer)
        await env.skills.publish(env.context, paused.skill_id, 2)
        await approve(env.db, env.tenant.id, paused.approval_id)
        run = await env.resume(paused.id)
        assert (run.version, run.status.value) == (1, "succeeded")
        assert env.calls == [("look", {"order": "A-1", "amount": None})]

    async def test_a_paused_skill_holds_its_waiting_runs(self, env):
        paused = await env.run(order_skill(PAY), {"order": "A", "amount": 1})
        await approve(env.db, env.tenant.id, paused.approval_id)
        await env.skills.set_status(env.context, paused.skill_id, SkillStatus.PAUSED)
        with pytest.raises(SkillStateError, match="paused"):
            await env.resume(paused.id)
        await env.skills.set_status(env.context, paused.skill_id, SkillStatus.ACTIVE)
        assert (await env.resume(paused.id)).status.value == "succeeded"

    async def test_nobody_is_asked_when_the_run_could_not_continue(self, env):
        env.tools.encryption_service = None
        for steps in ((ROUTE, MANAGER, LOOK), (PAY,)):
            run = await env.run(order_skill(*steps), {"order": "A", "amount": 500})
            assert (run.status.value, run.error_kind) == ("failed", "resume_unavailable")
        assert await approvals_of(env) == []

    async def test_a_run_of_an_agent_is_continued_through_the_agent(self, env):
        paused = await env.run(
            order_skill(PAY), {"order": "A", "amount": 1}, agent_run_id="agent-1"
        )
        await approve(env.db, env.tenant.id, paused.approval_id)
        with pytest.raises(SkillStateError, match="agent run"):
            await env.resume(paused.id)
        run = await env.engine.resume_for_agent(
            env.context, env.principal, "agent-1", env.authorization
        )
        assert (run.id, run.status.value) == (paused.id, "succeeded")


class TestWhatIsStored:
    async def test_a_repeated_run_does_not_act_twice_and_sees_the_first_output(self, env):
        content = order_skill(
            LOOK,
            tool_step("look", "again", input={"order": "{steps.look.reference}"}),
            outputs={"reference": "{steps.look.reference}"},
        )
        skill = await publish_skill(env.skills, env.context, content)
        runs = [
            await env.engine.run(
                env.context,
                env.principal,
                skill.id,
                {"order": "A", "amount": 1},
                env.authorization,
                idempotency_key="event-1",
            )
            for _ in range(2)
        ]
        assert [run.status.value for run in runs] == ["succeeded"] * 2
        assert runs[1].outputs == runs[0].outputs == {"reference": "R-1"}
        assert len(env.calls) == 2

    async def test_the_trace_hides_personal_data_and_secrets(self, db, repositories):
        env = await build_engine(db, repositories, pii_guard=PiiGuardService())
        content = order_skill(ROUTE, MANAGER, LOOK, outputs={"order": "{inputs.order}"})
        value = "jane.doe@example.com password=hunter22"
        paused = await env.run(content, {"order": value, "amount": 500})
        assert value in paused.reason
        await approve(env.db, env.tenant.id, paused.approval_id)
        run = await env.resume(paused.id)
        # The person who runs it gets the real value, the tool too.
        assert paused.inputs == run.inputs == {"order": value, "amount": 500}
        assert run.outputs == {"order": value}
        assert env.calls[0][1]["order"] == value
        async with db._connection_pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM skill_execution_records WHERE id = $1", run.id)
        assert "jane.doe" not in str(row) and "hunter22" not in str(row)
        assert "<EMAIL_ADDRESS>" in row["outputs"]
        stored = await env.engine.get_run(env.context, run.id)
        assert "<EMAIL_ADDRESS>" in stored.inputs["order"] and stored.inputs["amount"] == 500

    async def test_inputs_are_masked_from_the_first_write(self, db, repositories):
        """A run that dies at once must not leave the real values behind."""
        env = await build_engine(db, repositories, pii_guard=PiiGuardService())
        created = []
        create = env.runs.create

        async def spy(run):
            created.append(run)
            await create(run)

        env.runs.create = spy
        run = await env.run(order_skill(CHECK), {"order": "jane.doe@example.com", "amount": 1})
        assert run.inputs["order"] == "jane.doe@example.com"
        assert created[0].inputs["order"] == "<EMAIL_ADDRESS>"

    async def test_a_waiting_run_stores_its_values_encrypted(self, db, repositories):
        env = await build_engine(db, repositories, pii_guard=PiiGuardService())
        paused = await env.run(order_skill(PAY), {"order": "jane.doe@example.com", "amount": 1})
        async with env.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM skill_execution_records WHERE id = $1", paused.id
            )
        assert row["approval_id"] == paused.approval_id
        assert "jane.doe" not in str(row)

    async def test_a_failing_guard_stores_nothing_readable(self, env):
        class Broken(PiiGuardService):
            def sanitize(self, text):
                raise PiiGuardError("down")

        env.engine.pii_guard = Broken()
        run = await env.run(order_skill(CHECK), {"order": "A", "amount": 5000})
        stored = await env.engine.get_run(env.context, run.id)
        assert stored.reason == stored.steps[0].detail == "[hidden]"

    async def test_runs_are_listed_for_their_company_only(self, env, db, repositories):
        run = await env.run(definition())
        other = await build_engine(db, repositories)
        assert (await other.engine.list_runs(other.context, 10, 0)) == ([], 0)
        with pytest.raises(NotFoundError):
            await other.engine.get_run(other.context, run.id)
        assert (await env.engine.list_runs(env.context, 10, 0, started_by="user-2"))[1] == 0


async def test_the_company_can_switch_skills_off(env):
    class Off:
        async def is_enabled(self, tenant_id, name):
            return name != "skill_execution"

    env.engine.capability_service = Off()
    run = await env.run(definition())
    assert (run.status.value, run.error_kind) == ("failed", "capability_disabled")
    assert (await env.engine.get_run(env.context, run.id)).error_kind == "capability_disabled"
