"""Drafts, review and publishing: what a Skill may become, and who decides."""

import pytest
from skill_support import build_engine, definition, publish_skill, tool_step, unique

from arc.db.connection import DuplicateKeyError, NotFoundError
from arc.domain.models import KnowledgeDocument, KnowledgeSource
from arc.domain.skill_definition import SkillDefinition
from arc.repositories.knowledge import PostgreSQLKnowledgeRepository
from arc.repositories.skills import SkillStateError
from arc.services.pii import PiiGuardConfig, PiiGuardError, PiiGuardService
from arc.services.skills import SkillNotPublishableError


def parsed(*steps, **parts) -> SkillDefinition:
    return SkillDefinition.model_validate(definition(*steps, **parts))


@pytest.fixture
async def env(db, repositories):
    return await build_engine(db, repositories)


class TestVersions:
    async def test_a_published_version_stays_while_a_draft_is_written(self, env):
        skill = await publish_skill(env.skills, env.context, name="Refund")
        assert (skill.published.version, skill.draft) == (1, None)
        assert skill.published.reviewed_by == "user-1"

        await env.skills.save_draft(
            env.context, skill.id, parsed(tool_step("look", input={"order": "A"})), name="Refunds"
        )
        skill = await env.skills.get_skill(env.context, skill.id)
        assert (skill.name, skill.published.version, skill.draft.version) == ("Refund", 1, 2)

        skill = await env.skills.publish(env.context, skill.id, 2, "Checked")
        assert (skill.name, skill.published.version, skill.draft) == ("Refunds", 2, None)
        versions = await env.skills.list_versions(env.context, skill.id)
        assert [(v.version, v.status.value, v.note) for v in versions] == [
            (2, "published", "Checked"),
            (1, "superseded", None),
        ]
        first = await env.skills.get_version(env.context, skill.id, 1)
        assert first.definition == parsed()

    async def test_only_the_draft_that_was_read_can_be_published(self, env):
        skill = await env.skills.create_skill(
            env.context, name=unique("s"), purpose="p", definition=parsed()
        )
        await env.skills.save_draft(env.context, skill.id, parsed(tool_step(id="other")))
        for decide in (env.skills.publish, env.skills.reject):
            with pytest.raises(SkillStateError, match="not the current draft"):
                await decide(env.context, skill.id, 1)
        skill = await env.skills.reject(env.context, skill.id, 2, "Wrong tool")
        assert (skill.draft, skill.published) == (None, None)
        (version,) = await env.skills.list_versions(env.context, skill.id)
        assert (version.status.value, version.note) == ("rejected", "Wrong tool")

    async def test_an_extraction_does_not_overwrite_the_draft_of_a_person(self, env):
        skill = await env.skills.create_skill(
            env.context, name=unique("s"), purpose="p", definition=parsed(), origin="extracted"
        )
        again = await env.skills.save_draft(env.context, skill.id, parsed(), origin="extracted")
        assert (again.version, again.origin) == (2, "extracted")
        await env.skills.save_draft(env.context, skill.id, parsed())
        with pytest.raises(SkillStateError, match="A person is working"):
            await env.skills.save_draft(env.context, skill.id, parsed(), origin="extracted")

    async def test_names_are_unique_in_a_company_only(self, env, db, repositories):
        await publish_skill(env.skills, env.context, name="Refund")
        with pytest.raises(DuplicateKeyError):
            await publish_skill(env.skills, env.context, name="Refund")
        other = await build_engine(db, repositories)
        await publish_skill(other.skills, other.context, name="Refund")


class TestProblems:
    @pytest.mark.parametrize(
        ("content", "problem"),
        [
            (parsed(tool_step("send_money")), "there is no tool named send_money"),
            (parsed(tool_step("look")), "the tool look needs the input order"),
            (
                parsed(tool_step("look", input={"order": "A", "speed": 1})),
                "the tool look has no input speed",
            ),
            (
                parsed(tool_step("look", input={"order": "A"}), outputs={"x": "{steps.act.price}"}),
                "The tool look returns no price, but steps.act.price is used",
            ),
            (
                parsed(
                    tool_step("look", input={"order": "A"}),
                    verify=[{"left": "steps.act.price", "op": "exists"}],
                ),
                "returns no price",
            ),
            (
                parsed(
                    tool_step(when=[{"left": "inputs.age", "op": "gt", "right": "18"}]),
                    inputs=[{"name": "age", "label": "Age", "type": "number"}],
                ),
                "inputs.age is a number and is compared with text",
            ),
            (
                parsed(
                    tool_step(when=[{"left": "inputs.why", "op": "in", "right": ["lost", "late"]}]),
                    inputs=[
                        {"name": "why", "label": "Why", "type": "choice", "choices": ["late", "x"]}
                    ],
                ),
                "inputs.why has no choice lost",
            ),
            (
                parsed(
                    tool_step(when=[{"left": "inputs.vip", "op": "eq", "right": True}]),
                    inputs=[{"name": "vip", "label": "VIP", "type": "boolean"}],
                    outputs={"services": "{steps.act.services}"},
                ),
                "The output services uses Call check_service_health, which can be missing",
            ),
        ],
    )
    async def test_a_draft_that_cannot_run_is_not_published(self, env, content, problem):
        skill = await env.skills.create_skill(
            env.context, name=unique("s"), purpose="p", definition=content
        )
        assert problem in " ".join(env.skills.problems(content))
        with pytest.raises(SkillNotPublishableError, match=problem):
            await env.skills.publish(env.context, skill.id, 1)
        assert (await env.skills.get_skill(env.context, skill.id)).published is None

    async def test_a_sound_draft_has_no_problems(self, env):
        content = parsed(
            tool_step(
                "look",
                when=[{"left": "inputs.on", "op": "within_days", "right": 30}],
                input={"order": "A"},
            ),
            inputs=[{"name": "on", "label": "On", "type": "date"}],
            verify=[{"left": "steps.act.reference", "op": "exists"}],
        )
        assert env.skills.problems(content) == []


class TestReviewFlag:
    async def test_a_changed_source_asks_for_a_look_until_somebody_answers(self, env):
        source = {"document_id": "doc-1", "quote": "Use the tool."}
        skill = await publish_skill(
            env.skills, env.context, definition(tool_step(sources=[source]))
        )
        assert [s.id for s in await env.skills.skills_citing(env.context, "doc-1")] == [skill.id]
        assert await env.skills.skills_citing(env.context, "doc-2") == []

        async def flag(reason):
            await env.skills.flag_for_review(
                env.context, skill.id, reason=reason, document_id="doc-1"
            )
            return (await env.skills.get_skill(env.context, skill.id)).needs_review

        first = await flag("The policy changed")
        assert first.keys() == {"reason", "document_id", "since"}
        assert (await flag("It changed again"))["since"] == first["since"]
        # It keeps running meanwhile.
        run = await env.engine.run(env.context, env.principal, skill.id, {}, env.authorization)
        assert run.status.value == "succeeded"

        dismissed = await env.skills.dismiss_review(env.context, skill.id, "Still right")
        assert dismissed.needs_review is None
        assert (await flag("Third change"))["reason"] == "Third change"

        await env.skills.save_draft(env.context, skill.id, parsed())
        published = await env.skills.publish(env.context, skill.id, 2)
        assert published.needs_review is None


class TestPersonalData:
    async def test_texts_are_masked_and_names_and_quotes_survive(self, db, repositories):
        env = await build_engine(db, repositories, pii_guard=PiiGuardService())
        quote = "Write to refunds@acme.example within 30 days."
        document = await PostgreSQLKnowledgeRepository(db).create(
            KnowledgeDocument(
                id=unique("doc"),
                tenant_id=env.tenant.id,
                source=KnowledgeSource.POLICY,
                provenance="test",
                content=f"Refunds. {quote} Thanks.",
            )
        )
        mail = "jane.doe@example.com"
        content = parsed(
            {
                "id": "ask",
                "kind": "approval",
                "title": f"Ask {mail}",
                "message": f"Refund {{inputs.order}}? Ask {mail}",
                "sources": [
                    {"document_id": document.id, "quote": quote},
                    {"document_id": document.id, "quote": f"Not in the text: {mail}"},
                ],
            },
            tool_step(
                "look",
                when=[{"left": "inputs.order", "op": "ne", "right": mail}],
                input={"order": f"{{inputs.order}} {mail}"},
            ),
            inputs=[{"name": "order", "label": f"Order of {mail}"}],
        )
        skill = await env.skills.create_skill(
            env.context, name="Refund", purpose=f"Refunds by {mail}", definition=content
        )
        stored = skill.draft.definition.model_dump_json()
        assert mail not in stored and mail not in skill.purpose
        ask, look = skill.draft.definition.steps
        assert "{inputs.order}" in ask.message and "{inputs.order}" in look.input["order"]
        assert ask.sources[0].quote == quote
        assert (look.tool, look.id, skill.name) == ("look", "act", "Refund")
        # The same text stays the same everywhere, so comparisons still work.
        assert look.when[0].right == "<EMAIL_ADDRESS>"

    async def test_ordinary_rule_values_are_left_alone(self, db, repositories):
        env = await build_engine(db, repositories, pii_guard=PiiGuardService())
        content = parsed(
            tool_step(
                when=[
                    {"left": "inputs.on", "op": "gte", "right": "2026-01-31"},
                    {"left": "inputs.why", "op": "in", "right": ["changed_mind", "damaged"]},
                ]
            ),
            inputs=[
                {"name": "on", "label": "Delivery date", "type": "date"},
                {
                    "name": "why",
                    "label": "Reason",
                    "type": "choice",
                    "choices": ["changed_mind", "damaged"],
                },
            ],
        )
        skill = await env.skills.create_skill(
            env.context, name="Refund", purpose="Pay back an order", definition=content
        )
        assert skill.draft.definition == content

    async def test_nothing_is_stored_when_the_guard_fails(self, db, repositories):
        class Broken(PiiGuardService):
            def sanitize(self, text):
                raise PiiGuardError("down")

        env = await build_engine(db, repositories, pii_guard=Broken(PiiGuardConfig()))
        with pytest.raises(PiiGuardError):
            await publish_skill(env.skills, env.context)
        assert await env.skills.list_skills(env.context) == []


async def test_only_a_skill_that_was_never_published_can_be_deleted(env):
    draft = await env.skills.create_skill(
        env.context, name=unique("s"), purpose="p", definition=parsed()
    )
    await env.skills.reject(env.context, draft.id, 1)
    await env.skills.delete_skill(env.context, draft.id)
    with pytest.raises(NotFoundError):
        await env.skills.get_skill(env.context, draft.id)

    skill = await publish_skill(env.skills, env.context)
    run = await env.engine.run(env.context, env.principal, skill.id, {}, env.authorization)
    await env.skills.save_draft(env.context, skill.id, parsed())
    await env.skills.publish(env.context, skill.id, 2)
    with pytest.raises(SkillStateError, match="Archive it instead"):
        await env.skills.delete_skill(env.context, skill.id)
    assert (await env.engine.get_run(env.context, run.id)).status.value == "succeeded"
