"""One table of comparisons: what holds, what does not, and what stops a run."""

from datetime import date

import pytest

from arc.domain.skill_definition import Condition, SkillDefinition
from arc.services.skill_evaluation import (
    EvaluationError,
    SkillInputError,
    coerce_inputs,
    fill,
    holds,
)

TODAY = date(2026, 3, 31)
VALUES = {
    "inputs": {
        "amount": 1500,
        "city": "Pune",
        "on": "2026-03-01",
        "vip": True,
        "limit": 1500.0,
        "note": "{inputs.amount}",
    },
    "steps": {"look": {"reference": "T-1", "items": [{"name": "a"}], "nothing": None}},
}


@pytest.mark.parametrize(
    ("left", "op", "right", "expected"),
    [
        ("inputs.amount", "eq", 1500.0, True),
        ("inputs.amount", "ne", 1500, False),
        ("inputs.amount", "gt", 1500, False),
        ("inputs.amount", "gte", "{inputs.limit}", True),
        ("inputs.amount", "lt", 1500.01, True),
        ("inputs.amount", "in", [1, 1500], True),
        ("inputs.city", "eq", "Pune", True),
        ("inputs.city", "eq", "pune", False),
        ("inputs.city", "in", ["Delhi", "Goa"], False),
        ("inputs.vip", "eq", True, True),
        ("inputs.on", "gt", "2026-02-28", True),
        ("inputs.on", "within_days", 30, True),
        ("inputs.on", "within_days", 29, False),
        ("steps.look.reference", "exists", None, True),
        ("steps.look.nothing", "exists", None, False),
        ("steps.skipped.value", "exists", None, False),
        ("inputs.absent", "exists", None, False),
        # Never a silent answer: another kind, or a value that is not there, stops the run.
        ("inputs.amount", "eq", "1500", "a number and is compared with text"),
        ("inputs.amount", "ne", "1500", "a number and is compared with text"),
        ("inputs.amount", "in", ["1500"], "a number and is compared with text"),
        ("inputs.vip", "eq", 1, "true or false and is compared with a number"),
        ("inputs.vip", "gt", False, "has no order"),
        ("inputs.city", "gt", "Goa", "has no order"),
        ("inputs.city", "within_days", 30, "is not a date"),
        ("inputs.on", "within_days", "30", "needs a number of days"),
        ("inputs.absent", "eq", 1, "inputs.absent has no value"),
        ("inputs.amount", "eq", "{steps.skipped.value}", "steps.skipped.value has no value"),
    ],
)
def test_conditions(left, op, right, expected):
    condition = Condition(left=left, op=op, right=right)
    if isinstance(expected, bool):
        assert holds([condition], VALUES, TODAY) is expected
    else:
        with pytest.raises(EvaluationError, match=expected):
            holds([condition], VALUES, TODAY)


@pytest.mark.parametrize(
    ("on", "expected"), [("2026-04-01", True), ("2026-04-02", False), ("2026-03-31", True)]
)
def test_a_date_in_the_future_is_not_within_the_last_days(on, expected):
    condition = Condition(left="inputs.on", op="within_days", right=30)
    assert holds([condition], {"inputs": {"on": on}, "steps": {}}, TODAY) is expected


def test_an_exists_guard_protects_the_conditions_after_it():
    guarded = [
        Condition(left="inputs.absent", op="exists"),
        Condition(left="inputs.absent", op="gt", right=1),
    ]
    assert holds(guarded, VALUES, TODAY) is False


def test_texts_only_substitute_references():
    assert fill("{inputs.amount}", VALUES) == 1500
    assert fill("Refund {inputs.amount}, vip {inputs.vip}", VALUES) == "Refund 1500, vip true"
    assert fill({"a": ["{steps.look.items}"], "b": 7}, VALUES) == {"a": [[{"name": "a"}]], "b": 7}
    # A value that looks like a reference is data.
    assert fill("Note: {inputs.note}", VALUES) == "Note: {inputs.amount}"
    with pytest.raises(EvaluationError, match="inputs.absent has no value"):
        fill("For {inputs.absent}", VALUES)


DEFINITION = SkillDefinition.model_validate(
    {
        "inputs": [
            {"name": "order", "label": "Order number"},
            {"name": "amount", "label": "Amount", "type": "number"},
            {"name": "on", "label": "Delivery date", "type": "date"},
            {"name": "vip", "label": "VIP", "type": "boolean", "required": False},
            {
                "name": "why",
                "label": "Reason",
                "type": "choice",
                "choices": ["damaged", "late"],
                "required": False,
            },
        ],
        "steps": [
            {
                "id": "only",
                "kind": "decide",
                "title": "One",
                "cases": [
                    {"when": [{"left": "inputs.amount", "op": "gt", "right": 1}], "value": 1}
                ],
                "default": 0,
            }
        ],
    }
)


def test_inputs_become_their_declared_types():
    given = {"order": 1234, "amount": " 99.50 ", "on": "2026-01-31", "vip": "False", "why": None}
    assert coerce_inputs(DEFINITION, given) == {
        "order": "1234",
        "amount": 99.5,
        "on": "2026-01-31",
        "vip": False,
    }


@pytest.mark.parametrize(
    ("changed", "message", "missing"),
    [
        ({"order": " "}, r"Order number \(order\) is missing", ["order"]),
        ({"total": 5}, "There is no input total", []),
        ({"amount": "12,50"}, r"Amount \(amount\) must be a number", []),
        ({"amount": "nan"}, "must be a number", []),
        ({"amount": True}, "must be a number", []),
        ({"on": "31-01-2026"}, "must be a date like", []),
        ({"vip": 1}, "must be true or false", []),
        ({"why": "Damaged"}, "must be one of damaged, late", []),
        ({"order": ["1"]}, "must be text", []),
    ],
)
def test_wrong_inputs_are_refused_by_name(changed, message, missing):
    given = {"order": "A-1", "amount": 5, "on": "2026-01-31", **changed}
    with pytest.raises(SkillInputError, match=message) as refused:
        coerce_inputs(DEFINITION, given)
    assert refused.value.missing == missing
