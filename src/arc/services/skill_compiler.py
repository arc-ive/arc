"""Turns the simple JSON a small model can write into a ``SkillDefinition``.

The model names things and writes conditions as short strings. References, step ids and
sources are added here, so a model never has to get the final format right.
"""

import re
from typing import Any, Literal, Union

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
)

from arc.domain.skill_definition import SkillDefinition, Source

Value = Union[StrictBool, StrictInt, StrictFloat, str]

_CONDITION = re.compile(
    r"^\s*([A-Za-z_][\w .]*?)\s*(>=|<=|!=|==|=|>|<|\bin\b|\bwithin_days\b|\bexists\b)\s*(.*?)\s*$",
    re.DOTALL,
)
_OPERATORS = {">=": "gte", "<=": "lte", "!=": "ne", "==": "eq", "=": "eq", ">": "gt", "<": "lt"}
_NUMBER = re.compile(r"-?\d+(\.\d+)?")


class FoundProcedure(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    purpose: str = Field(min_length=1, max_length=1000)

    @field_validator("name", "purpose")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return " ".join(value.split())


class FoundProcedures(BaseModel):
    procedures: list[FoundProcedure] = Field(max_length=10)


class _Input(BaseModel):
    name: str
    label: str = ""
    type: Literal["text", "number", "boolean", "date", "choice"] = "text"
    required: bool = True
    choices: list[str] = []


class _Case(BaseModel):
    when: list[str] = Field(min_length=1)
    value: Value


class Rule(BaseModel):
    """One rule as the model wrote it. Which fields matter depends on ``kind``."""

    kind: Literal["check", "decide", "approval", "tool"]
    title: str = Field(min_length=1)
    quotes: list[str] = Field(
        min_length=1, max_length=5, validation_alias=AliasChoices("quotes", "quote")
    )
    when: list[str] = []
    must: list[str] = []
    otherwise: str = ""
    name: str = ""
    cases: list[_Case] = []
    default: Value = "not covered"
    message: str = ""
    tool: str = ""
    input: dict[str, Any] = {}

    @field_validator("quotes", "when", "must", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


class ExtractedRules(BaseModel):
    inputs: list[_Input] = []
    rules: list[Rule] = Field(min_length=1)


class FoundConflict(BaseModel):
    pair: int
    topic: str = Field(min_length=1)


class FoundConflicts(BaseModel):
    conflicts: list[FoundConflict]


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return (slug if slug[:1].isalpha() else f"x_{slug}")[:40].rstrip("_")


class _Names:
    """What a rule may refer to: the inputs, and the decisions by name."""

    def __init__(self, extracted: ExtractedRules):
        self.inputs = {_slug(item.name): item for item in extracted.inputs}
        self.references = {name: f"inputs.{name}" for name in self.inputs}
        for rule in extracted.rules:
            if rule.kind == "decide":
                name = _slug(rule.name or rule.title)
                if name in self.inputs:
                    raise ValueError(f"the decision {name} has the same name as an input")
                self.references[name] = f"steps.{name}.value"

    def text(self, value: Any) -> Any:
        """Turn ``{amount}`` into a real reference. An unknown name is left and refused later."""
        if isinstance(value, str):
            return re.sub(
                r"\{([^{}]*)\}",
                lambda m: "{" + self.references.get(_slug(m[1]), m[1]) + "}",
                value,
            )
        if isinstance(value, dict):
            return {key: self.text(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.text(item) for item in value]
        return value

    def conditions(self, texts: list[str]) -> list[dict]:
        return [self.condition(text) for text in texts]

    def condition(self, text: str) -> dict:
        match = _CONDITION.match(text)
        if match is None:
            raise ValueError(f'"{text}" is not a condition: write a name, an operator and a value')
        name, operator, right = _slug(match[1]), match[2], match[3]
        if name not in self.references:
            raise ValueError(f'"{text}": there is no input or decision called {name}')
        condition = {"left": self.references[name], "op": _OPERATORS.get(operator, operator)}
        if operator == "exists":
            if right:
                raise ValueError(f'"{text}": nothing may follow exists')
            return condition
        if not right:
            raise ValueError(f'"{text}": the value is missing')
        kind = self.inputs[name].type if name in self.inputs else None
        if operator == "within_days":
            kind = "number"
        if operator == "in":
            parts = [part for part in re.split(r"\s*[,|]\s*", right.strip("[]()")) if part]
            return {**condition, "right": [self._value(text, name, kind, part) for part in parts]}
        return {**condition, "right": self._value(text, name, kind, right)}

    def _value(self, text: str, name: str, kind: str | None, raw: str) -> Any:
        raw = raw.strip().strip("\"'")
        choices = self.inputs[name].choices if kind == "choice" else []
        if raw in choices:
            return raw
        if raw in self.references and raw != name:
            return "{" + self.references[raw] + "}"
        if choices:
            raise ValueError(f'"{text}": {raw} is not one of the choices of {name}')
        plain = raw.replace(",", "")
        if kind != "text" and _NUMBER.fullmatch(plain):
            return float(plain) if "." in plain else int(plain)
        if kind == "number":
            raise ValueError(f'"{text}": {raw} is not a number')
        if raw.lower() in ("true", "false") and kind != "text":
            return raw.lower() == "true"
        if kind == "boolean":
            raise ValueError(f'"{text}": use true or false')
        return raw


def compile_skill(
    extracted: ExtractedRules, sources: list[list[Source]] | None = None, title_prefix: str = ""
) -> SkillDefinition:
    """Build the definition. Raises ``ValueError`` with a message the model can act on.

    ``sources`` holds the checked sources of each rule. Without it the result only shows
    whether the rules fit together.
    """
    names = _Names(extracted)
    steps = []
    outputs = {}
    for number, rule in enumerate(extracted.rules, 1):
        step: dict[str, Any] = {
            "id": f"{rule.kind}_{number}",
            "kind": rule.kind,
            "title": f"{title_prefix}{rule.title}"[:200],
            "when": names.conditions(rule.when),
            "sources": sources[number - 1] if sources else [],
        }
        if rule.kind == "check":
            step["require"] = names.conditions(rule.must)
            step["otherwise"] = names.text(rule.otherwise or rule.title)
        elif rule.kind == "decide":
            step["id"] = _slug(rule.name or rule.title)
            step["cases"] = [
                {"when": names.conditions(case.when), "value": names.text(case.value)}
                for case in rule.cases
            ]
            step["default"] = names.text(rule.default)
            # A skipped step has no value, and an output that needs one would stop the run.
            if not rule.when:
                outputs[step["id"]] = f"{{steps.{step['id']}.value}}"
        elif rule.kind == "approval":
            step["message"] = names.text(rule.message or rule.title)
        else:
            step["tool"] = rule.tool
            step["input"] = names.text(rule.input)
        steps.append(step)
    return SkillDefinition.model_validate(
        {
            "inputs": [
                {
                    "name": _slug(item.name),
                    "label": item.label or item.name,
                    "type": item.type,
                    "required": item.required,
                    "choices": item.choices if item.type == "choice" else [],
                }
                for item in extracted.inputs
            ],
            "steps": steps,
            "outputs": outputs,
        }
    )
