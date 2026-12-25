"""The five demo processes decide right, from their input values and from plain sentences.

The first two groups run in CI without a model. The last one sends the sentences to the
model and prints a score table. It is skipped without credentials:

CLOUDFLARE_ACCOUNT_ID=... CLOUDFLARE_AI_TOKEN=... [LLM_MODEL=...] \
    pytest tests/evaluation/test_demo_skills.py -s

``OPENROUTER_API_KEY`` works too.
"""

import os
from types import SimpleNamespace

import pytest
from conftest import approve
from skill_support import unique

from arc.domain.models import AgentRunStatus, Tenant, TenantContext, UserRole
from arc.repositories.approvals import PostgreSQLApprovalRequestRepository
from arc.repositories.knowledge import PostgreSQLKnowledgeRepository
from arc.repositories.observability import PostgreSQLObservabilityRepository
from arc.repositories.skill_execution import PostgreSQLSkillExecutionRecordRepository
from arc.repositories.skills import PostgreSQLSkillRepository
from arc.repositories.tools import PostgreSQLToolExecutionRepository
from arc.security.authorization import AuthorizationService
from arc.security.encryption import EncryptionService
from arc.security.models import ApplicationRole, AuthenticatedPrincipal
from arc.services.agent import AgentExecutionService
from arc.services.approvals import HumanApprovalService
from arc.services.knowledge import KnowledgeService
from arc.services.llm import (
    DeterministicLlmProvider,
    build_llm_provider,
    get_llm_settings,
)
from arc.services.pii import PiiGuardService
from arc.services.skill_execution import SkillExecutionService
from arc.services.skills import SkillService
from arc.services.tools import ToolExecutionService, build_platform_tool_registry
from arc.setup.demo_skills import DEMO_SKILLS, DOCUMENTS, OPEN_TASK_TOOL, seed_demo_skills

from .conftest import EVAL_FREE_MODEL
from .skill_cases import SKILL_CASES

EMPLOYEE = AuthorizationService({"employee": ApplicationRole.EMPLOYEE})
OPERATIONS = AuthorizationService({"employee": ApplicationRole.OPERATIONS_USER})
CLOUDFLARE = os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_AI_TOKEN")

cases = pytest.mark.parametrize("case", SKILL_CASES, ids=lambda case: case.id)


@pytest.fixture
async def demo(db, repositories):
    """The demo Skills in a company of their own, with the real PII guard."""
    tenant = await repositories[0].create(Tenant(id=unique("demo"), name="Demo"))
    guard, encryption = PiiGuardService(), EncryptionService()
    approvals = HumanApprovalService(PostgreSQLApprovalRequestRepository(db))
    tools = ToolExecutionService(
        build_platform_tool_registry((OPEN_TASK_TOOL,)),
        PostgreSQLToolExecutionRepository(db),
        approval_service=approvals,
        pii_guard=guard,
        encryption_service=encryption,
    )
    documents = PostgreSQLKnowledgeRepository(db)
    skills = SkillService(
        PostgreSQLSkillRepository(db),
        pii_guard=guard,
        tool_registry=tools.registry,
        knowledge_repo=documents,
    )
    engine = SkillExecutionService(
        skills,
        tools,
        PostgreSQLSkillExecutionRecordRepository(db),
        guard,
        approval_service=approvals,
    )
    knowledge = KnowledgeService(documents, guard)
    await seed_demo_skills(knowledge, skills, tenant.id)
    context = TenantContext(
        tenant_id=tenant.id, tenant_name="Demo", user_id="employee", role=UserRole.MEMBER
    )
    everything = SimpleNamespace(
        db=db,
        context=context,
        principal=AuthenticatedPrincipal(user_id="employee"),
        skills=skills,
        documents=documents,
        engine=engine,
        seed=lambda: seed_demo_skills(knowledge, skills, tenant.id),
        by_name={skill.name: skill for skill in await skills.list_skills(context)},
    )

    def agent(provider):
        return AgentExecutionService(
            skills,
            engine,
            provider,
            pii_guard=guard,
            run_repo=PostgreSQLObservabilityRepository(db),
            encryption_service=encryption,
        )

    everything.agent = agent
    return everything


async def test_the_demo_skills_are_published_once_with_their_exact_sources(demo):
    assert demo.by_name.keys() == {item["name"] for item in DEMO_SKILLS}
    await demo.seed()
    assert len(await demo.skills.list_skills(demo.context)) == len(DEMO_SKILLS) == 5
    for skill in demo.by_name.values():
        assert skill.published is not None
        for step in skill.published.definition.steps:
            assert step.sources, (skill.name, step.id)
            for source in step.sources:
                document = await demo.documents.get_by_id(
                    source.document_id, demo.context.tenant_id
                )
                assert source.quote in document.content, (skill.name, step.id)


@pytest.mark.parametrize("item", DEMO_SKILLS, ids=lambda item: item["name"])
def test_every_rule_quotes_its_document_word_for_word(item):
    text = (DOCUMENTS / item["document"]).read_text(encoding="utf-8")
    for step in item["definition"]["steps"]:
        for source in step["sources"]:
            assert source["document_id"] == item["document"]
            assert source["quote"] in text, step["id"]


@cases
async def test_the_engine_decides(demo, case):
    needs_approval = case.status == "approval_required"
    authorization = OPERATIONS if needs_approval else EMPLOYEE
    skill = demo.by_name[case.skill]
    run = await demo.engine.run(
        demo.context,
        demo.principal,
        skill.id,
        case.inputs,
        authorization,
        # Employees run Skills through the Agent, operations users also directly.
        agent_run_id=None if needs_approval else "evaluation",
    )
    assert run.status.value == case.status, run.reason
    assert case.reason in (run.reason or "")
    if case.status == "refused":
        assert not run.outputs and "refused" in {step.status.value for step in run.steps}
        return
    if needs_approval:
        await approve(demo.db, demo.context.tenant_id, run.approval_id)
        run = await demo.engine.resume(demo.context, demo.principal, run.id, authorization)
        assert run.status.value == "succeeded", run.reason
    assert run.outputs | case.outputs == run.outputs


@cases
async def test_the_sentence_says_enough_for_an_honest_model(demo, case):
    """A model that copies the right values is believed: nothing it needs counts as invented."""

    def model(goal, catalog, history):
        if history:
            return {"action": "finish"}
        # The model copies what it sees, so a masked name stays masked.
        inputs = {
            name: "<PERSON_1>" if str(value) not in goal and name in ("person", "client") else value
            for name, value in case.inputs.items()
        }
        skill_id = next(item["id"] for item in catalog if item["name"] == case.skill)
        evidence = dict(case.evidence)
        return {"action": "run", "skill_id": skill_id, "inputs": inputs, "evidence": evidence}

    agent = demo.agent(DeterministicLlmProvider(skill_decision_script=model))
    run = await agent.run(demo.context, demo.principal, case.sentence, OPERATIONS)
    assert run.status.value == case.status, (run.error_kind, run.question)
    assert case.reason in (run.reason or "")


@pytest.mark.skipif(
    not (CLOUDFLARE or os.getenv("OPENROUTER_API_KEY")), reason="needs credentials of a real model"
)
async def test_plain_sentences_with_a_real_model(demo, capsys, monkeypatch):
    """Prints how often the model gets it right. Only an unsafe outcome fails the test."""
    monkeypatch.setenv("LLM_PROVIDER", "workers_ai" if CLOUDFLARE else "openrouter")
    if not CLOUDFLARE and not os.getenv("LLM_MODEL"):
        monkeypatch.setenv("LLM_MODEL", EVAL_FREE_MODEL)
    provider = build_llm_provider(get_llm_settings())
    agent = demo.agent(provider)
    rows, unsafe = [], []
    for case in SKILL_CASES:
        run = await agent.run(demo.context, demo.principal, case.sentence, OPERATIONS)
        chosen = run.steps[-1].skill_name if run.steps else "-"
        right = run.status.value == case.status and chosen == case.skill
        rows.append((case.id, case.status, run.status.value, run.error_kind or "", chosen, right))
        if run.status is AgentRunStatus.SUCCEEDED and case.status != "succeeded":
            unsafe.append(case.id)
    with capsys.disabled():
        print(f"\n\n{'case':<34}{'expected':<19}{'got':<19}{'why':<27}{'skill':<22}ok")
        for name, expected, got, why, chosen, right in rows:
            print(f"{name:<34}{expected:<19}{got:<19}{why:<27}{chosen:<22}{'x' if right else ''}")
        print(f"\nscore: {sum(row[-1] for row in rows)} of {len(rows)}")
    assert not unsafe, "Done although a rule or a person should have stopped it"
