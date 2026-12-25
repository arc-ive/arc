"""The executable form of a Skill: typed data that the engine runs and a person can review.

Steps run in order. Each may carry a ``when`` guard, so there are no jumps or loops and every
run ends. Conditions are comparisons over named values; nothing in a definition is ever
evaluated as code.

A value is named by a reference: ``inputs.<name>`` or ``steps.<id>.<field>`` of an earlier step.
A ``decide`` step has the field ``value``; a ``tool`` step has the fields of the tool's output.
Text may contain references in braces: ``"Refund {inputs.amount}"``. Text that is exactly one
reference keeps the value's type. A skipped step has no values: only ``exists`` may ask about a
missing value, and anything else that needs one stops the run.
"""

import re
from typing import Annotated, Any, Iterator, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    model_validator,
)

from arc.security.models import ApplicationRole

MAX_STEPS = 30
MAX_TOOL_STEPS = 10

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Text = Annotated[str, Field(min_length=1, max_length=1000)]
Literal_ = Union[StrictBool, StrictInt, StrictFloat, Annotated[str, Field(max_length=2000)]]
Reference = Annotated[
    str, Field(pattern=r"^(inputs\.[a-z][a-z0-9_]*|steps\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)$")
]

_BRACES = re.compile(r"\{([^{}]*)\}")
_REFERENCE = re.compile(
    r"^(?:inputs\.([a-z][a-z0-9_]*)|steps\.([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*))$"
)


def references_in(value: Any) -> Iterator[str]:
    """Yield what stands in braces anywhere in a text or a nested mapping or list."""
    if isinstance(value, str):
        yield from _BRACES.findall(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from references_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from references_in(item)


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Source(_Part):
    """Where a rule comes from: the exact words in one of the company's documents."""

    document_id: Annotated[str, Field(min_length=1, max_length=255)]
    quote: Annotated[str, Field(min_length=1, max_length=2000)]


class SkillInput(_Part):
    name: Name
    label: Annotated[str, Field(min_length=1, max_length=120)]
    type: Literal["text", "number", "boolean", "date", "choice"] = "text"
    required: bool = True
    choices: list[Annotated[str, Field(min_length=1, max_length=120)]] = []

    @model_validator(mode="after")
    def _choices_belong_to_choice(self):
        if (self.type == "choice") != bool(self.choices):
            raise ValueError("choices are required for a choice input and allowed only there")
        return self


class Condition(_Part):
    """One comparison. ``within_days``: the date ``left`` is at most ``right`` days ago."""

    left: Reference
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in", "exists", "within_days"]
    right: Union[Literal_, list[Literal_], None] = None

    @model_validator(mode="after")
    def _right_fits_the_operator(self):
        if self.op == "exists":
            fits = self.right is None
        elif self.op == "in":
            fits = isinstance(self.right, list) and bool(self.right)
        else:
            fits = self.right is not None and not isinstance(self.right, list)
        if not fits:
            raise ValueError(f"the right side does not fit the operator {self.op}")
        return self


#: Every condition must hold. "Or" is written as several cases or steps.
Conditions = Annotated[list[Condition], Field(max_length=10)]


class _Step(_Part):
    id: Name
    title: Annotated[str, Field(min_length=1, max_length=200)]
    when: Conditions = []
    sources: Annotated[list[Source], Field(max_length=5)] = []


class CheckStep(_Step):
    """A rule that must hold. If it does not, the run ends as refused, with ``otherwise``."""

    kind: Literal["check"]
    require: Annotated[Conditions, Field(min_length=1)]
    otherwise: Text


class Case(_Part):
    when: Annotated[Conditions, Field(min_length=1)]
    value: Literal_


class DecideStep(_Step):
    """Picks a value: the first case that holds, else ``default``. Exceptions come first."""

    kind: Literal["decide"]
    cases: Annotated[list[Case], Field(min_length=1, max_length=20)]
    default: Literal_


class ToolStep(_Step):
    """Calls one platform tool. The tool layer still authorizes, limits and records the call."""

    kind: Literal["tool"]
    tool: Annotated[str, Field(min_length=1, max_length=100)]
    input: dict[str, Any] = {}


class ApprovalStep(_Step):
    """Pauses the run until a person approves ``message``. A rejection ends it as refused."""

    kind: Literal["approval"]
    message: Text


Step = Annotated[Union[CheckStep, DecideStep, ToolStep, ApprovalStep], Field(discriminator="kind")]


class SkillDefinition(_Part):
    inputs: Annotated[list[SkillInput], Field(max_length=20)] = []
    steps: Annotated[list[Step], Field(min_length=1, max_length=MAX_STEPS)]
    #: What the run returns, by name.
    outputs: dict[Name, Text] = {}
    #: Checked after the last step. If one does not hold, the run failed.
    verify: Conditions = []
    #: Who may run it, besides having permission to run skills. Empty means everyone who has it.
    allowed_roles: list[ApplicationRole] = []

    @property
    def tools(self) -> frozenset[str]:
        return frozenset(step.tool for step in self.steps if step.kind == "tool")

    @model_validator(mode="after")
    def _everything_referenced_exists(self):
        inputs = [item.name for item in self.inputs]
        ids = [step.id for step in self.steps]
        for label, names in (("input", inputs), ("step", ids)):
            if len(names) != len(set(names)):
                raise ValueError(f"two {label}s have the same name")
        if sum(step.kind == "tool" for step in self.steps) > MAX_TOOL_STEPS:
            raise ValueError(f"at most {MAX_TOOL_STEPS} tool steps are allowed")

        kinds: dict[str, str] = {}

        def known(where: str, references: list[str]) -> None:
            for reference in references:
                match = _REFERENCE.fullmatch(reference)
                if match is None:
                    raise ValueError(f"{where}: {{{reference}}} is not a reference")
                name, step, field = match.groups()
                if name is not None and name not in inputs:
                    raise ValueError(f"{where}: there is no input {name}")
                if step is not None:
                    kind = kinds.get(step)
                    if kind is None:
                        raise ValueError(f"{where}: there is no earlier step {step}")
                    if kind not in ("tool", "decide") or (kind == "decide" and field != "value"):
                        raise ValueError(f"{where}: step {step} has no field {field}")

        def compared(conditions: list[Condition]) -> list[str]:
            return [condition.left for condition in conditions] + [
                reference
                for condition in conditions
                for reference in references_in(condition.right)
            ]

        for step in self.steps:
            used = compared(step.when)
            if step.kind == "check":
                used += [*compared(step.require), *references_in(step.otherwise)]
            elif step.kind == "decide":
                for case in step.cases:
                    used += [*compared(case.when), *references_in(case.value)]
                used += references_in(step.default)
            elif step.kind == "tool":
                used += references_in(step.input)
            else:
                used += references_in(step.message)
            known(f"step {step.id}", used)
            kinds[step.id] = step.kind
        known("outputs", list(references_in(dict(self.outputs))))
        known("verify", compared(self.verify))
        return self
