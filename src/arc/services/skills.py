"""Skill storage rules: guarded text, numbered versions, and what stops a draft going live.

Every text a person or a model wrote passes the PII guard before it is stored; if the guard
fails, nothing is stored. Names that only point at something (ids, step names, tools,
operators) are not content. The tenant comes only from the trusted ``TenantContext``.
"""

import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional

from starlette.concurrency import run_in_threadpool

from arc.db.connection import NotFoundError
from arc.domain.models import (
    Skill,
    SkillStatus,
    SkillVersion,
    SkillVersionStatus,
    TenantContext,
)
from arc.domain.skill_definition import SkillDefinition, references_in
from arc.repositories.skills import SkillStateError
from arc.services.pii import PiiGuardService
from arc.services.skill_evaluation import EvaluationError, fill, holds, kind_of
from arc.services.tools import ToolRegistry

MAX_NAME = 255
MAX_PURPOSE = 2000

#: Fields of a definition that point at something. Inside a tool's input every value is content.
_IDENTIFIERS = {
    "id",
    "kind",
    "name",
    "type",
    "tool",
    "left",
    "op",
    "document_id",
    "allowed_roles",
}
_REFERENCES = re.compile(r"(\{[^{}]*\})")


class SkillNotPublishableError(SkillStateError):
    """The draft cannot run. The message lists every reason in plain words."""


class SkillService:
    def __init__(
        self,
        skill_repo,
        pii_guard: PiiGuardService,
        tool_registry: ToolRegistry,
        knowledge_repo,
    ):
        self.skill_repo = skill_repo
        self.pii_guard = pii_guard
        self.tool_registry = tool_registry
        self.knowledge_repo = knowledge_repo

    # ------------------------------------------------------------------
    # Drafts
    # ------------------------------------------------------------------
    async def create_skill(
        self,
        context: TenantContext,
        *,
        name: str,
        purpose: str,
        definition: SkillDefinition,
        origin: str = "person",
    ) -> Skill:
        """Create a Skill whose first version is a draft."""
        draft = await self._draft(context, str(uuid.uuid4()), 1, name, purpose, definition, origin)
        return await self.skill_repo.create(context.tenant_id, draft)

    async def save_draft(
        self,
        context: TenantContext,
        skill_id: str,
        definition: SkillDefinition,
        *,
        name: Optional[str] = None,
        purpose: Optional[str] = None,
        origin: str = "person",
    ) -> SkillVersion:
        """Replace the draft. What runs does not change until somebody publishes it."""
        skill = await self.skill_repo.get_by_id(skill_id, context.tenant_id)
        current = skill.draft or skill
        draft = await self._draft(
            context,
            skill.id,
            0,
            current.name if name is None else name,
            current.purpose if purpose is None else purpose,
            definition,
            origin,
        )
        return await self.skill_repo.replace_draft(context.tenant_id, draft)

    async def _draft(
        self, context, skill_id, version, name, purpose, definition, origin
    ) -> SkillVersion:
        if context is None or not context.is_valid:
            raise ValueError("Invalid tenant context")
        name, purpose = name.strip(), purpose.strip()
        if not name or len(name) > MAX_NAME:
            raise ValueError(f"The name needs 1 to {MAX_NAME} characters")
        if not purpose or len(purpose) > MAX_PURPOSE:
            raise ValueError(f"The purpose needs 1 to {MAX_PURPOSE} characters")
        documents = await self._cited_texts(context, definition)
        name, purpose, definition = await run_in_threadpool(
            self._guard, name, purpose, definition, documents
        )
        return SkillVersion(
            skill_id=skill_id,
            version=version,
            name=name,
            purpose=purpose,
            definition=definition,
            status=SkillVersionStatus.DRAFT,
            origin=origin,
            created_by=context.user_id,
            created_at=datetime.now(timezone.utc),
        )

    async def _cited_texts(self, context, definition: SkillDefinition) -> dict[str, str]:
        texts = {}
        for document_id in {
            source.document_id for step in definition.steps for source in step.sources
        }:
            try:
                document = await self.knowledge_repo.get_by_id(document_id, context.tenant_id)
            except NotFoundError:
                continue
            texts[document_id] = document.content
        return texts

    def _guard(self, name, purpose, definition: SkillDefinition, documents: dict[str, str]):
        def label(text: str) -> str:
            return self.pii_guard.sanitize_label(text).sanitized_text

        def content(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: content(item) for key, item in value.items()}
            if isinstance(value, list):
                return [content(item) for item in value]
            if not isinstance(value, str):
                return value
            # References must survive, and the text around them is guarded piece by piece.
            return "".join(
                piece if piece.startswith("{") or not piece.strip() else label(piece)
                for piece in _REFERENCES.split(value)
            )

        def walk(value: Any) -> Any:
            if isinstance(value, list):
                return [walk(item) for item in value]
            if not isinstance(value, dict):
                return content(value)
            # Stored documents are guarded already, so their exact words stay exact.
            if "quote" in value and value["quote"] in documents.get(value["document_id"], ""):
                return value
            return {
                key: item
                if key in _IDENTIFIERS
                else (content(item) if key in ("input", "outputs") else walk(item))
                for key, item in value.items()
            }

        guarded = walk(definition.model_dump(mode="json"))
        return (
            label(name),
            self.pii_guard.sanitize(purpose).sanitized_text,
            SkillDefinition.model_validate(guarded),
        )

    # ------------------------------------------------------------------
    # Review
    # ------------------------------------------------------------------
    def problems(self, definition: SkillDefinition) -> list[str]:
        """What would make every run fail, in plain words. Empty means it can be published."""
        found = []
        tools = {}
        for step in definition.steps:
            if step.kind != "tool":
                continue
            tool = self.tool_registry.get(step.tool)
            if tool is None:
                found.append(f"Step {step.title}: there is no tool named {step.tool}.")
                continue
            tools[step.id] = tool
            fields = tool.input_model.model_fields
            if tool.input_model.model_config.get("extra") != "allow":
                for name in step.input.keys() - fields.keys():
                    found.append(f"Step {step.title}: the tool {step.tool} has no input {name}.")
            for name, field in fields.items():
                if field.is_required() and name not in step.input:
                    found.append(f"Step {step.title}: the tool {step.tool} needs the input {name}.")

        data = definition.model_dump(mode="json")
        # ``left`` holds a bare reference; everything else holds references in braces.
        conditions = list(_conditions(definition))
        used = {*references_in(data), *(condition.left for _, condition in conditions)}
        for reference in sorted(used):
            root, _, rest = reference.partition(".")
            if root != "steps":
                continue
            step_id, _, name = rest.partition(".")
            tool = tools.get(step_id)
            if tool and name not in tool.output_model.model_fields:
                found.append(f"The tool {tool.name} returns no {name}, but {reference} is used.")

        # Outputs have no condition, so one that can be missing would fail a finished run.
        maybe = {f"steps.{step.id}": step.title for step in definition.steps if step.when}
        maybe |= {f"inputs.{i.name}": i.label for i in definition.inputs if not i.required}
        for name, text in definition.outputs.items():
            for reference in references_in(text):
                if (source := ".".join(reference.split(".")[:2])) in maybe:
                    found.append(f"The output {name} uses {maybe[source]}, which can be missing.")

        samples = _samples(definition)
        choices = {f"inputs.{item.name}": item.choices for item in definition.inputs}
        for where, condition in conditions:
            try:
                holds([condition], samples, date(2026, 1, 1))
            except EvaluationError as exc:
                # A tool's values are only known when it ran.
                if not str(exc).endswith("has no value."):
                    found.append(f"{where}: {exc}")
                continue
            allowed = choices.get(condition.left)
            wanted = condition.right if isinstance(condition.right, list) else [condition.right]
            for value in wanted if allowed else ():
                if value is not None and not list(references_in(value)) and value not in allowed:
                    found.append(f"{where}: {condition.left} has no choice {value}.")
        return found

    async def publish(
        self, context: TenantContext, skill_id: str, version: int, note: Optional[str] = None
    ) -> Skill:
        """Make the draft the version that runs."""
        skill = await self.skill_repo.get_by_id(skill_id, context.tenant_id)
        if skill.draft is not None and skill.draft.version == version:
            problems = self.problems(skill.draft.definition)
            if problems:
                raise SkillNotPublishableError(" ".join(problems))
        return await self._review(context, skill_id, version, SkillVersionStatus.PUBLISHED, note)

    async def reject(
        self, context: TenantContext, skill_id: str, version: int, note: Optional[str] = None
    ) -> Skill:
        return await self._review(context, skill_id, version, SkillVersionStatus.REJECTED, note)

    async def _review(self, context, skill_id, version, status, note) -> Skill:
        return await self.skill_repo.review(
            skill_id,
            context.tenant_id,
            version,
            status,
            context.user_id,
            await self._guarded(note),
        )

    async def _guarded(self, text: Optional[str]) -> Optional[str]:
        if not text or not text.strip():
            return None
        return (await run_in_threadpool(self.pii_guard.sanitize, text.strip())).sanitized_text

    async def set_status(self, context: TenantContext, skill_id: str, status: SkillStatus) -> Skill:
        return await self.skill_repo.set_status(skill_id, context.tenant_id, status)

    async def flag_for_review(
        self, context: TenantContext, skill_id: str, *, reason: str, document_id: str
    ) -> None:
        """Ask a person to look at the Skill again. What is published keeps running."""
        await self.skill_repo.flag(
            skill_id, context.tenant_id, await self._guarded(reason) or "", document_id
        )

    async def dismiss_review(
        self, context: TenantContext, skill_id: str, note: Optional[str] = None
    ) -> Skill:
        return await self.skill_repo.dismiss_flag(
            skill_id, context.tenant_id, context.user_id, await self._guarded(note)
        )

    # ------------------------------------------------------------------
    # Reading and deleting
    # ------------------------------------------------------------------
    async def get_skill(self, context: TenantContext, skill_id: str) -> Skill:
        return await self.skill_repo.get_by_id(skill_id, context.tenant_id)

    async def list_skills(self, context: TenantContext) -> list[Skill]:
        return await self.skill_repo.list_for_tenant(context.tenant_id)

    async def list_skills_paginated(self, context: TenantContext, limit: int, offset: int) -> tuple:
        return await self.skill_repo.list_for_tenant_paginated(context.tenant_id, limit, offset)

    async def skills_citing(self, context: TenantContext, document_id: str) -> list[Skill]:
        return await self.skill_repo.list_citing(context.tenant_id, document_id)

    async def list_versions(self, context: TenantContext, skill_id: str) -> list[SkillVersion]:
        await self.skill_repo.get_by_id(skill_id, context.tenant_id)
        return await self.skill_repo.list_versions(skill_id, context.tenant_id)

    async def get_version(
        self, context: TenantContext, skill_id: str, version: int
    ) -> SkillVersion:
        return await self.skill_repo.get_version(skill_id, context.tenant_id, version)

    async def delete_skill(self, context: TenantContext, skill_id: str) -> None:
        await self.skill_repo.delete(skill_id, context.tenant_id)


def _conditions(definition: SkillDefinition):
    """Yield every condition with the place it stands in."""
    for step in definition.steps:
        groups = [step.when]
        if step.kind == "check":
            groups.append(step.require)
        elif step.kind == "decide":
            groups += [case.when for case in step.cases]
        for condition in (item for group in groups for item in group):
            yield f"Step {step.title}", condition
    for condition in definition.verify:
        yield "Final check", condition


def _samples(definition: SkillDefinition) -> dict[str, Any]:
    """One value of the right kind for every input and decision, to try the comparisons with."""
    kinds = {"text": "text", "number": 1, "boolean": True, "date": "2026-01-01"}
    values: dict[str, Any] = {
        "inputs": {
            item.name: item.choices[0] if item.type == "choice" else kinds[item.type]
            for item in definition.inputs
        },
        "steps": {},
    }
    for step in definition.steps:
        if step.kind != "decide":
            continue
        try:
            options = [
                fill(value, values) for value in [step.default, *(c.value for c in step.cases)]
            ]
        except EvaluationError:
            continue
        # A decision that mixes kinds has no typical value.
        if len({kind_of(value) for value in options}) == 1:
            values["steps"][step.id] = {"value": options[0]}
    return values
