"""How well a real model extracts five short policies. Skipped without credentials.

CLOUDFLARE_ACCOUNT_ID=... CLOUDFLARE_AI_TOKEN=... [LLM_MODEL=...] \
    pytest tests/evaluation/test_skill_extraction_real_model.py -s

``policies/expected.json`` was written from the policies, before any model output was seen.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from arc.domain.models import (
    KnowledgeDocument,
    KnowledgeSource,
    KnowledgeStatus,
    TenantContext,
    UserRole,
)
from arc.services.llm import LlmSettings, build_llm_provider
from arc.services.skill_extraction import SkillExtractionService
from arc.services.skill_sources import collapse
from arc.services.tools import build_platform_tool_registry
from tests.skill_fakes import FakeSkillService

ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID")
TOKEN = os.getenv("CLOUDFLARE_AI_TOKEN")
POLICIES = Path(__file__).with_name("policies")


def score(expected: list[dict], steps: list) -> tuple[int, list[str], list[str]]:
    """Rules found, missed and invented. A step is invented when no expected rule matches it."""
    matches = [
        {
            number
            for number, step in enumerate(steps)
            if step.kind == rule["kind"]
            and any(rule["source"] in collapse(source.quote) for source in step.sources)
        }
        for rule in expected
    ]
    missed = [rule["source"] for rule, found in zip(expected, matches) if not found]
    used = set().union(*matches)
    invented = [step.title for number, step in enumerate(steps) if number not in used]
    return len(expected) - len(missed), missed, invented


class _Policies:
    """Knowledge, retrieval and extraction storage with nothing but the policy in them."""

    def __init__(self, document):
        self.document = document

    async def get_document(self, context, document_id):
        return self.document

    async def get_run(self, *args):
        return None

    async def save_run(self, *args):
        pass

    async def known_conflicts(self, *args):
        return set()

    async def approved_search(self, *args):
        return SimpleNamespace(items=[])


def test_every_expected_rule_is_in_its_policy_and_scoring_counts():
    for name, rules in json.loads((POLICIES / "expected.json").read_text("utf-8")).items():
        text = collapse((POLICIES / name).read_text("utf-8"))
        assert all(rule["source"] in text for rule in rules), name

    def step(kind, quote):
        return SimpleNamespace(kind=kind, title=quote, sources=[SimpleNamespace(quote=quote)])

    expected = [{"kind": "check", "source": "a b"}, {"kind": "check", "source": "c d"}]
    steps = [step("check", "x a b"), step("tool", "c d")]
    assert score(expected, steps) == (1, ["c d"], ["c d"])


@pytest.mark.skipif(not (ACCOUNT and TOKEN), reason="no Cloudflare credentials")
async def test_five_policies():
    provider = build_llm_provider(
        LlmSettings(
            provider="workers_ai",
            model=os.getenv("LLM_MODEL") or "@cf/zai-org/glm-4.7-flash",
            api_key=TOKEN,
            account_id=ACCOUNT,
        )
    )
    context = TenantContext(tenant_id="t", tenant_name="t", user_id="u", role=UserRole.MEMBER)
    now = datetime.now(timezone.utc)
    rows, details = [], []
    for name, expected in json.loads((POLICIES / "expected.json").read_text("utf-8")).items():
        store = _Policies(
            KnowledgeDocument(
                id=name,
                tenant_id="t",
                source=KnowledgeSource.POLICY,
                provenance=name,
                version=1,
                status=KnowledgeStatus.ACTIVE,
                content=(POLICIES / name).read_text("utf-8"),
                created_at=now,
                updated_at=now,
            )
        )
        skills = FakeSkillService()
        service = SkillExtractionService(
            store, store, skills, store, build_platform_tool_registry(), provider, None
        )
        result = await service.extract(context, "eval", [name])
        steps = [s for skill in skills.skills.values() for s in skill.draft.definition.steps]
        found, missed, invented = score(expected, steps)
        rows.append(
            (len(result["skills"]), len(steps), result["dropped_rules"], found, missed, invented)
        )
        details.append(f"{name}: missed={missed} invented={invented} {result['problems']}")

    print(f"\n{'policy':<24}procedures  quoted  dropped  found  missed  invented")
    for detail, (procedures, quoted, dropped, found, missed, invented) in zip(details, rows):
        print(
            f"{detail.split(':')[0]:<24}{procedures:>10}{quoted:>8}{dropped:>9}{found:>7}"
            f"{len(missed):>8}{len(invented):>10}"
        )
    print("\n".join(details))
    # A floor that says "it works at all"; the table is the result to read.
    assert sum(row[0] >= 1 for row in rows) >= 4
    assert sum(row[3] for row in rows) >= 8
