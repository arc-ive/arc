"""Evaluate a skill's inputs, conditions and texts. Pure: plain data comparison, never code.

``values`` is ``{"inputs": {name: value}, "steps": {id: {field: value}}}``. A value that is not
there, or is null, is missing. Dates are ISO texts everywhere except inside a comparison.
"""

import json
import math
import re
from datetime import date
from typing import Any, Mapping

from arc.domain.skill_definition import Condition, SkillDefinition, SkillInput

MAX_TEXT = 2000

_REFERENCE = re.compile(r"\{([^{}]+)\}")
_MISSING = object()


class SkillInputError(ValueError):
    """The given inputs do not fit the declaration.

    ``missing`` names required ones not given, ``invalid`` those with an unusable value.
    """

    def __init__(self, problems: list[str], missing: list[str], invalid: list[str]):
        super().__init__(" ".join(problems))
        self.missing, self.invalid = missing, invalid


class EvaluationError(Exception):
    """A step needs a value that is missing or of another kind. The message is safe to show."""


def coerce_inputs(definition: SkillDefinition, given: Mapping[str, Any]) -> dict[str, Any]:
    """Return the inputs in their declared types, or name everything that is wrong."""
    declared = {item.name: item for item in definition.inputs}
    problems = [f"There is no input {name}." for name in given if name not in declared]
    missing, invalid, values = [], [], {}
    for name, item in declared.items():
        value = given.get(name)
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == "":
            if item.required:
                missing.append(name)
                problems.append(f"{item.label} ({name}) is missing.")
            continue
        try:
            values[name] = _coerce(item, value)
        except (ValueError, OverflowError):
            invalid.append(name)
            expected = f"one of {', '.join(item.choices)}" if item.choices else _EXPECTED[item.type]
            problems.append(f"{item.label} ({name}) must be {expected}.")
    if problems:
        raise SkillInputError(problems, missing, invalid)
    return values


_EXPECTED = {
    "text": f"text of at most {MAX_TEXT} characters",
    "number": "a number",
    "boolean": "true or false",
    "date": "a date like 2026-01-31",
}


def _coerce(item: SkillInput, value: Any) -> Any:
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if item.type == "number" and (is_number or isinstance(value, str)):
        number = float(value)
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
    elif item.type == "boolean":
        if isinstance(value, bool):
            return value
        if str(value).lower() in ("true", "false"):
            return str(value).lower() == "true"
    elif item.type == "date" and isinstance(value, str):
        return date.fromisoformat(value).isoformat()
    elif item.type in ("text", "choice"):
        # An order number often arrives as a JSON number.
        text = str(value) if is_number else value
        if isinstance(text, str) and len(text) <= MAX_TEXT:
            if item.type == "text" or text in item.choices:
                return text
    raise ValueError(item.type)


def holds(conditions: list[Condition], values: Mapping[str, Any], today: date) -> bool:
    """Whether every condition is true. Stops at the first that is not."""
    return all(_holds(condition, values, today) for condition in conditions)


def _holds(condition: Condition, values: Mapping[str, Any], today: date) -> bool:
    left = _look_up(condition.left, values)
    if condition.op == "exists":
        return left is not _MISSING
    if left is _MISSING:
        raise EvaluationError(f"{condition.left} has no value.")
    right = fill(condition.right, values)

    if condition.op == "within_days":
        if kind_of(right) != "a number":
            raise EvaluationError(f"{condition.left} needs a number of days.")
        # shortcut: "today" is UTC, so a date one day ahead still counts. Use the company's own
        # time zone when companies have one.
        return -1 <= (today - _date(condition.left, left)).days <= right
    if condition.op == "in":
        return any(_pair(condition.left, left, item)[1] for item in right)
    order, equal = _pair(condition.left, left, right)
    if condition.op == "eq":
        return equal
    if condition.op == "ne":
        return not equal
    if order is None:
        raise EvaluationError(f"{condition.left} is {kind_of(left)}, which has no order.")
    return {"gt": order > 0, "gte": order >= 0, "lt": order < 0, "lte": order <= 0}[condition.op]


def _pair(name: str, left: Any, right: Any) -> tuple[int | None, bool]:
    """Compare two values of one kind: (order or None, equal). Different kinds never compare."""
    if kind_of(left) != kind_of(right):
        raise EvaluationError(f"{name} is {kind_of(left)} and is compared with {kind_of(right)}.")
    equal = left == right
    if isinstance(left, str):
        try:
            left, right = date.fromisoformat(left), date.fromisoformat(right)
        except ValueError:
            return None, equal
    elif kind_of(left) != "a number":
        return None, equal
    return (left > right) - (left < right), equal


def kind_of(value: Any) -> str:
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    return "text" if isinstance(value, str) else "a list"


def _date(name: str, value: Any) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise EvaluationError(f"{name} is not a date.") from None


def _look_up(reference: str, values: Mapping[str, Any]) -> Any:
    found: Any = values
    for part in reference.split("."):
        found = found.get(part, _MISSING) if isinstance(found, Mapping) else _MISSING
    return _MISSING if found is None else found


def fill(template: Any, values: Mapping[str, Any]) -> Any:
    """Replace references in a text, or in a nested mapping or list.

    A text that is exactly one reference keeps the value's type. Inserted values are never
    read as templates themselves.
    """
    if isinstance(template, dict):
        return {key: fill(item, values) for key, item in template.items()}
    if isinstance(template, list):
        return [fill(item, values) for item in template]
    if not isinstance(template, str):
        return template

    def value_of(match: re.Match) -> Any:
        value = _look_up(match[1], values)
        if value is _MISSING:
            raise EvaluationError(f"{match[1]} has no value.")
        return value

    whole = _REFERENCE.fullmatch(template)
    if whole:
        return value_of(whole)
    return _REFERENCE.sub(lambda match: as_text(value_of(match)), template)


def as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
