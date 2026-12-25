"""The skill format refuses what the engine could not run."""

import copy

import pytest
from pydantic import ValidationError

from arc.domain.skill_definition import SkillDefinition

QUOTE = {
    "document_id": "doc-refunds",
    "quote": "Orders can be refunded within 30 days of delivery.",
}

REFUND = {
    "inputs": [
        {"name": "order_id", "label": "Order number"},
        {"name": "amount", "label": "Amount in rupees", "type": "number"},
        {"name": "delivered_on", "label": "Delivery date", "type": "date"},
        {
            "name": "reason",
            "label": "Reason",
            "type": "choice",
            "choices": ["changed_mind", "damaged"],
        },
    ],
    "steps": [
        {
            "id": "window",
            "kind": "check",
            "title": "Within the refund window, unless the item arrived damaged",
            "when": [{"left": "inputs.reason", "op": "ne", "right": "damaged"}],
            "require": [{"left": "inputs.delivered_on", "op": "within_days", "right": 30}],
            "otherwise": "Order {inputs.order_id} was delivered more than 30 days ago.",
            "sources": [QUOTE],
        },
        {
            "id": "route",
            "kind": "decide",
            "title": "Large refunds need a manager",
            "cases": [
                {
                    "when": [{"left": "inputs.amount", "op": "gt", "right": 10000}],
                    "value": "manager",
                }
            ],
            "default": "automatic",
            "sources": [QUOTE],
        },
        {
            "id": "manager",
            "kind": "approval",
            "title": "Manager approves",
            "when": [{"left": "steps.route.value", "op": "eq", "right": "manager"}],
            "message": "Refund {inputs.amount} for order {inputs.order_id}?",
        },
        {
            "id": "announce",
            "kind": "tool",
            "title": "Tell the finance team",
            "tool": "post_channel_message",
            "input": {"channel": "finance", "message": "Refund {inputs.amount} approved."},
        },
    ],
    "outputs": {"route": "{steps.route.value}", "message": "{steps.announce.reference}"},
    "verify": [{"left": "steps.announce.reference", "op": "exists"}],
    "allowed_roles": ["operations_user"],
}


def _changed(change):
    definition = copy.deepcopy(REFUND)
    change(definition)
    return definition


def test_a_complete_skill_survives_storage():
    skill = SkillDefinition.model_validate(REFUND)

    assert skill.tools == {"post_channel_message"}
    assert SkillDefinition.model_validate_json(skill.model_dump_json()) == skill


@pytest.mark.parametrize(
    ("problem", "change"),
    [
        ("no input total", lambda d: d["steps"][3]["input"].update(message="{inputs.total}")),
        ("no input total", lambda d: d["steps"][0]["require"][0].update(left="inputs.total")),
        (
            "no earlier step announce",
            lambda d: d["steps"][2].update(message="{steps.announce.reference}"),
        ),
        ("has no field reason", lambda d: d["outputs"].update(route="{steps.route.reason}")),
        ("has no field value", lambda d: d["outputs"].update(route="{steps.window.value}")),
        ("not a reference", lambda d: d["steps"][2].update(message="{inputs.order_id.__class__}")),
        ("same name", lambda d: d["steps"][1].update(id="window")),
        ("does not fit", lambda d: d["steps"][0]["require"][0].update(right=[30])),
        ("choices are required", lambda d: d["inputs"][3].update(choices=[])),
        (
            "at most 10 tool steps",
            lambda d: d["steps"].extend({**d["steps"][3], "id": f"again_{n}"} for n in range(10)),
        ),
        ("Extra inputs", lambda d: d["steps"][0].update(code="import os")),
        ("does not match any of the expected tags", lambda d: d["steps"][0].update(kind="python")),
    ],
)
def test_a_skill_that_cannot_run_is_refused(problem, change):
    with pytest.raises(ValidationError, match=problem):
        SkillDefinition.model_validate(_changed(change))
