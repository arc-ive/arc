"""The agent asks instead of guessing, goes on after people act, and hides personal data."""

import json
import logging

import pytest
from conftest import approve
from skill_support import build_engine, definition, publish_skill, tool_step

from arc.db.connection import NotFoundError
from arc.domain.models import ApprovalStatus, TenantContext, UserRole
from arc.domain.skill_definition import SkillInput
from arc.repositories.observability import PostgreSQLObservabilityRepository
from arc.repositories.skills import SkillStateError
from arc.security.encryption import EncryptionService
from arc.services.agent import MAX_QUESTIONS, AgentExecutionService, is_grounded
from arc.services.llm import DeterministicLlmProvider
from arc.services.observability import ObservabilityService
from arc.services.pii import PiiGuardService

ORDER = {"name": "order", "label": "Order number"}
AMOUNT = {"name": "amount", "label": "Amount", "type": "number"}
REASON = {
    "name": "reason",
    "label": "Reason",
    "type": "choice",
    "choices": ["damaged", "changed_mind"],
    "required": False,
}
CALL = {"order": "{inputs.order}", "amount": "{inputs.amount}"}
PAY = definition(tool_step("pay", "pay", input=CALL), inputs=[ORDER, AMOUNT, REASON])
LOOK = definition(
    tool_step("look", "look", input={"order": "{inputs.order}"}),
    inputs=[ORDER],
    outputs={"reference": "{steps.look.reference}"},
)
FINISH = {"action": "finish"}


def run_skill(skill, evidence=None, **inputs):
    decision = {"action": "run", "skill_id": skill.id, "inputs": inputs}
    return {**decision, "evidence": evidence} if evidence else decision


class Agent:
    """The real stack with a scripted model. ``seen`` holds what the model received."""

    def __init__(self, engine, db, pii_guard):
        self.engine, self.replies, self.seen = engine, [], []
        repo = PostgreSQLObservabilityRepository(db)
        self.repo = repo

        def model(goal, catalog, history):
            self.seen.append(json.loads(json.dumps([goal, catalog, history])))
            return self.replies.pop(0)

        self.service = AgentExecutionService(
            engine.skills,
            engine.engine,
            DeterministicLlmProvider(skill_decision_script=model),
            ObservabilityService(repo),
            pii_guard=pii_guard,
            run_repo=repo,
            encryption_service=EncryptionService(),
        )

    async def publish(self, content, name=None):
        return await publish_skill(self.engine.skills, self.engine.context, content, name=name)

    async def run(self, goal, *replies):
        self.replies += replies
        engine = self.engine
        return await self.service.run(engine.context, engine.principal, goal, engine.authorization)

    async def resume(self, run, *replies, answer=None, context=None):
        self.replies += replies
        engine = self.engine
        return await self.service.resume(
            context or engine.context,
            engine.principal,
            run.id,
            engine.authorization,
            answer=answer,
        )

    async def row(self, run):
        async with self.engine.db._connection_pool.acquire() as conn:
            return await conn.fetchrow("SELECT * FROM agent_run_records WHERE id = $1", run.id)


@pytest.fixture
async def agent(db, repositories):
    engine = await build_engine(db, repositories)
    return Agent(engine, db, engine.skills.pii_guard)


class TestNeverInvents:
    async def test_a_missing_input_becomes_a_question_and_the_answer_continues(self, agent):
        look = await agent.publish(
            definition(
                tool_step("look", "look", input=CALL),
                inputs=[ORDER, AMOUNT],
            )
        )
        run = await agent.run("Refund order A-7", run_skill(look, order="A-7", amount=50))

        assert (run.status.value, run.error_kind) == ("needs_input", "needs_input")
        assert run.question == "Please tell me: Amount (a number)."
        assert [item.name for item in run.missing_inputs] == ["amount"]
        assert run.steps == [] and agent.engine.calls == []
        assert (await agent.row(run))["status"] == "needs_input"

        done = await agent.resume(
            run, run_skill(look, order="A-7", amount=1250), FINISH, answer="It was $1,250"
        )
        assert (done.id, done.status.value) == (run.id, "succeeded")
        assert agent.engine.calls == [("look", {"order": "A-7", "amount": 1250.0})]
        assert agent.seen[1][2] == [{"question": run.question, "answer": "It was $1,250"}]
        row = await agent.row(run)
        assert (row["status"], row["encrypted_state"]) == ("succeeded", None)

    async def test_a_value_may_come_from_an_earlier_result(self, agent):
        look = await agent.publish(LOOK)
        run = await agent.run(
            "Look up A-7 and then what it refers to",
            run_skill(look, order="A-7"),
            run_skill(look, order="R-1"),
            FINISH,
        )
        assert run.status.value == "succeeded"
        assert [step.outputs for step in run.steps] == [{"reference": "R-1"}, {"reference": "R-2"}]
        assert agent.seen[1][2] == [
            {"skill": look.name, "status": "succeeded", "outputs": {"reference": "R-1"}}
        ]

    async def test_an_optional_value_is_asked_for_once_and_then_left_out(self, agent):
        skill = await agent.publish(
            definition(tool_step("look", input={"order": "{inputs.order}"}), inputs=[ORDER, REASON])
        )
        guess = run_skill(skill, order="A-7", reason="damaged")
        run = await agent.run("Return A-7", guess)
        assert run.question == "Please tell me: Reason (one of damaged, changed_mind)."
        done = await agent.resume(run, guess, FINISH, answer="No idea")
        assert done.status.value == "succeeded"

    async def test_the_model_can_ask_which_skill_is_meant(self, agent):
        look = await agent.publish(LOOK)
        run = await agent.run("Do the thing", {"action": "ask", "question": "Which order?"})
        assert (run.question, run.missing_inputs) == ("Which order?", [])
        done = await agent.resume(run, run_skill(look, order="A-7"), FINISH, answer="A-7")
        assert done.status.value == "succeeded"

    async def test_questions_are_bounded(self, agent):
        ask = {"action": "ask", "question": "Which one?"}
        run = await agent.run("Do the thing", ask)
        for _ in range(MAX_QUESTIONS - 1):
            run = await agent.resume(run, ask, answer="That one")
            assert run.status.value == "needs_input"
        run = await agent.resume(run, ask, answer="That one")
        assert (run.status.value, run.error_kind) == ("failed", "too_many_questions")

    async def test_the_same_action_is_never_repeated(self, agent):
        look = await agent.publish(LOOK)
        again = run_skill(look, order="A-7")
        run = await agent.run("Look up A-7", again, again)
        assert run.status.value == "succeeded"
        assert len(run.steps) == len(agent.engine.calls) == 1

    async def test_a_run_that_cannot_be_kept_does_not_ask(self, agent):
        agent.service.encryption_service = None
        look = await agent.publish(LOOK)
        run = await agent.run("Look it up", run_skill(look))
        assert (run.status.value, run.error_kind) == ("failed", "resume_unavailable")


class TestPeopleDecide:
    async def test_the_agent_goes_on_after_the_approval(self, agent):
        pay, look = await agent.publish(PAY), await agent.publish(LOOK)
        run = await agent.run(
            "Pay 50 for A-7, then look it up", run_skill(pay, order="A-7", amount=50)
        )
        assert (run.status.value, len(run.steps)) == ("approval_required", 1)
        with pytest.raises(SkillStateError, match="Nobody has decided"):
            await agent.resume(run)
        with pytest.raises(ValueError, match="not for an answer"):
            await agent.resume(run, answer="yes, go on")

        await approve(agent.engine.db, agent.engine.tenant.id, run.approval_id)
        done = await agent.resume(run, run_skill(look, order="A-7"), FINISH)

        assert done.status.value == "succeeded"
        assert [step.status.value for step in done.steps] == ["succeeded"] * 2
        assert [step.sequence for step in done.steps] == [0, 1]
        assert done.steps[0].run_id == run.steps[0].run_id
        assert [name for name, _ in agent.engine.calls] == ["pay", "look"]
        with pytest.raises(SkillStateError, match="not waiting"):
            await agent.resume(run)

    async def test_a_no_ends_the_agent_run_as_refused(self, agent):
        pay = await agent.publish(PAY)
        run = await agent.run("Pay 50 for A-7", run_skill(pay, order="A-7", amount=50))
        await agent.engine.approvals.decide_request(
            agent.engine.context, "approver-1", run.approval_id, ApprovalStatus.REJECTED
        )
        done = await agent.resume(run)
        assert (done.status.value, done.reason) == ("refused", "The request was rejected.")
        assert (await agent.row(run))["status"] == "refused"
        assert agent.engine.calls == []

    async def test_a_company_rule_ends_the_agent_run_as_refused(self, agent):
        check = {
            "id": "limit",
            "kind": "check",
            "title": "Limit",
            "require": [{"left": "inputs.order", "op": "ne", "right": "A-7"}],
            "otherwise": "{inputs.order} is locked.",
            "sources": [{"document_id": "d", "quote": "q"}],
        }
        skill = await agent.publish(
            definition(check, tool_step("look", input={"order": "x"}), inputs=[ORDER])
        )
        run = await agent.run("Open A-7", run_skill(skill, order="A-7"))
        assert (run.status.value, run.reason) == ("refused", "A-7 is locked.")

    async def test_only_the_person_who_started_it_can_continue(self, agent):
        run = await agent.run("Do it", {"action": "ask", "question": "What?"})
        context = agent.engine.context
        for user, tenant in (("user-2", context.tenant_id), (context.user_id, "other-company")):
            stranger = TenantContext(
                tenant_id=tenant, tenant_name="t", user_id=user, role=UserRole.MEMBER
            )
            with pytest.raises(NotFoundError):
                await agent.resume(run, answer="A-7", context=stranger)
        with pytest.raises(ValueError, match="answer is needed"):
            await agent.resume(run, answer="  ")

    async def test_skills_for_other_roles_are_not_offered(self, agent):
        skill = await agent.publish(definition(allowed_roles=["company_administrator"]))
        run = await agent.run("Do it", run_skill(skill))
        assert agent.seen[0][1] == []
        assert run.error_kind == "skill_not_available"


async def test_the_model_never_sees_personal_data_and_the_tool_does(db, repositories, caplog):
    guard = PiiGuardService()
    agent = Agent(await build_engine(db, repositories, pii_guard=guard), db, guard)
    skill = await agent.publish(
        definition(
            tool_step("pay", "pay", input=CALL),
            inputs=[ORDER, AMOUNT],
            outputs={"order": "{steps.pay.order}"},
        )
    )
    first, second = "jane.doe@example.com", "+1 415-555-0132"
    caplog.set_level(logging.DEBUG, logger="arc")

    run = await agent.run(f"Pay {first} back", run_skill(skill, order="<EMAIL_ADDRESS_1>"), FINISH)
    assert run.goal == f"Pay {first} back"
    agent.replies.clear()
    paused = await agent.resume(
        run,
        run_skill(skill, order="<EMAIL_ADDRESS_1>", amount=50),
        answer=f"50, and call {second} or {first}",
    )
    assert paused.status.value == "approval_required"
    waiting = await agent.row(run)
    await approve(db, agent.engine.tenant.id, paused.approval_id)
    done = await agent.resume(run, FINISH)

    # The tool and the person get the real value.
    assert agent.engine.calls == [("pay", {"order": first, "amount": 50.0})]
    assert done.steps[0].outputs == {"order": first}
    assert done.steps[0].inputs == {"order": first, "amount": 50.0}
    # The model, the stored run and the logs do not.
    sent = json.dumps(agent.seen)
    assert agent.seen[0][0] == "Pay <EMAIL_ADDRESS_1> back"
    assert agent.seen[2][2][-1]["outputs"] == {"order": "<EMAIL_ADDRESS_1>"}
    for text in (sent, str(waiting), str(await agent.row(run)), caplog.text):
        assert first not in text and "555-0132" not in text


ITEMS = {
    "text": SkillInput(name="x", label="X"),
    "number": SkillInput(name="x", label="X", type="number"),
    "date": SkillInput(name="x", label="X", type="date"),
    "boolean": SkillInput(name="x", label="X", type="boolean"),
    "choice": SkillInput(name="x", label="X", type="choice", choices=["changed_mind", "late"]),
}


@pytest.mark.parametrize(
    ("kind", "value", "evidence", "text", "grounded"),
    [
        ("text", "A-1", None, "order a-1, please", True),
        ("text", "A-1", None, "order A-12", False),
        ("text", "A-1", "order A-12", "order A-12", False),
        ("text", 1234, None, "order 1234", True),
        ("text", "very   late", None, "it was very\nlate", True),
        ("number", 1250, None, "costs $1,250.00.", True),
        ("number", 1000000, None, "costs 10,00,000", True),
        ("number", 1250, None, "costs 12,50", False),
        ("number", 12, None, "order A-12", False),
        ("number", 5, "a few", "a few", False),
        ("number", "50", None, "50EUR", True),
        ("date", "2026-12-24", None, "on 2026-12-24", True),
        ("date", "2026-12-24", "yesterday", "it came yesterday", True),
        ("date", "2026-12-24", "last week", "it came yesterday", False),
        ("choice", "changed_mind", None, "they changed mind", True),
        ("choice", "late", "took ages", "it took ages", True),
        ("choice", "late", None, "it took ages", False),
        ("boolean", True, None, "yes", False),
        ("boolean", True, "is a member", "Kim is a member", True),
        ("boolean", True, " ", "Kim is a member", False),
    ],
)
def test_where_a_value_may_come_from(kind, value, evidence, text, grounded):
    assert is_grounded(ITEMS[kind], value, evidence, [text], asked=False) is grounded


def test_a_plain_yes_answers_only_a_question():
    assert is_grounded(ITEMS["boolean"], True, None, ["yes"], asked=True)
    assert not is_grounded(ITEMS["boolean"], False, None, ["yes"], asked=True)
