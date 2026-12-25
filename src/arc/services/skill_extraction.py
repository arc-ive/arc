"""Reads documents, tickets and messages and proposes draft skills a person can review.

The documents and the model are both untrusted. The model only fills in data: the company
comes from the trusted context, tools from the platform catalog, and every rule must quote
words that are really in the stored text. Nothing here publishes.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Optional

from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from arc.db.connection import NotFoundError
from arc.domain.models import (
    LLM_CALL_TYPE_EXTRACT_SKILL,
    KnowledgeDocument,
    KnowledgeSource,
    KnowledgeStatus,
    TenantContext,
)
from arc.domain.skill_definition import SkillDefinition, Source
from arc.services import skill_extraction_prompts as prompts
from arc.services.chunking import KnowledgeChunker
from arc.services.llm import (
    _current_llm_failed_usage,
    _current_llm_usage,
    call_llm,
)
from arc.services.llm_pricing import build_llm_usage_record
from arc.services.skill_compiler import (
    ExtractedRules,
    FoundConflicts,
    FoundProcedure,
    FoundProcedures,
    Rule,
    compile_skill,
)
from arc.services.skill_sources import (
    collapse,
    definitions_of,
    find_quote,
    quote_stands,
    sources_of,
)

MAX_DOCUMENTS = 20
MIN_RECORDS = 3
# Part of a document read in one call, and text shown for one procedure. About 4 characters a token.
PART_CHARS = 6000
TEXT_CHARS = 16000
MAX_PARTS = 40
# shortcut: only the most similar pairs are compared; raise it when the daily allowance is larger.
MAX_PAIRS = 8
_RECORD_SOURCES = {KnowledgeSource.INCIDENT_REPORT, KnowledgeSource.SOLUTION}

_HEADING = re.compile(r"^(?=#{1,6}\s|\d+(?:\.\d+)*[.)]?\s+[A-Z][^.!?\n]{0,80}$)", re.MULTILINE)
_NAME_NOISE = {"a", "an", "the", "of", "for", "to", "policy", "process", "procedure", "handling"}
_COMMON = {
    *("must", "with", "from", "that", "this", "have", "when", "within", "their", "they", "will"),
    *("should", "than", "more", "every", "each", "into", "after", "before", "only", "need"),
}
_NEGATION = re.compile(r"\b(not|no|never|without|cannot|except)\b|n't\b", re.IGNORECASE)


class DocumentGoneError(Exception):
    """A requested document does not exist in this company (any more)."""


class TextTooLongError(Exception):
    """The document has more parts than one extraction may read."""


class ModelMissingError(Exception):
    """The configured provider is the development fake, which cannot extract anything."""


class _UnusableReply(Exception):
    """The model answered twice and neither reply had the asked form."""


@dataclass
class _Unit:
    """Documents read together: one written document, or a set of tickets and messages."""

    documents: list[KnowledgeDocument]
    records: bool

    @property
    def key(self) -> str:
        versions = sorted(f"{d.id}:{d.version}" for d in self.documents)
        return hashlib.sha256("\n".join(versions).encode()).hexdigest()

    @property
    def title(self) -> str:
        return "Tickets and messages" if self.records else self.documents[0].provenance


@dataclass
class _Outcome:
    """What a job reports. ``problems`` names what was found and not saved, with the reason."""

    skills: list[dict] = field(default_factory=list)
    dropped_rules: int = 0
    problems: list[dict] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)

    def problem(self, name: str, reason: str) -> None:
        self.problems.append({"name": name, "reason": reason})

    def add(self, other: dict) -> None:
        self.skills += other["skills"]
        self.dropped_rules += other["dropped_rules"]
        self.problems += other["problems"]


def is_record(document: KnowledgeDocument) -> bool:
    """A ticket, message or past case shows what people did; it does not state a rule."""
    return document.source in _RECORD_SOURCES or document.provenance.startswith("connector:")


def split_text(text: str) -> list[str]:
    """Cut a long text at headings, and a section that is still too long at a space."""
    parts: list[str] = []
    for section in _HEADING.split(text):
        if parts and len(parts[-1]) + len(section) <= PART_CHARS:
            parts[-1] += section
        elif len(section) <= PART_CHARS:
            parts.append(section)
        else:
            # The overlap keeps a sentence at a cut whole in one of the two parts.
            parts += KnowledgeChunker(PART_CHARS, 500).chunk(section)
    return [part for part in parts if part.strip()]


def _name_key(name: str) -> str:
    words = [word.rstrip("s") for word in re.findall(r"\w+", name.lower())]
    return " ".join(word for word in words if word not in _NAME_NOISE) or name.lower()


def _quotes(definition: SkillDefinition) -> set[str]:
    return {collapse(source.quote) for source in sources_of(definition)}


def _may_contradict(first: str, second: str) -> bool:
    """A cheap look before asking the model: same subject, other numbers or an added "not".

    shortcut: numbers written as words are missed; compare them when that shows up in practice.
    """

    def words(text: str) -> set[str]:
        found = {word.rstrip("s") for word in re.findall(r"[^\W\d_]{4,}", text.lower())}
        return found - _COMMON

    def numbers(text: str) -> set[str]:
        return {n.replace(",", "") for n in re.findall(r"\d+(?:[.,]\d+)*", text)}

    if len(words(first) & words(second)) < 2:
        return False
    one, other = numbers(first), numbers(second)
    if one and other and one != other:
        return True
    return bool(_NEGATION.search(first)) != bool(_NEGATION.search(second))


def _sentences(text: str) -> list[str]:
    # A line that only wraps goes on; an empty line, a list item, a heading or a table row does not.
    pieces = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=\s*(?:[-*#|]|\d+[.)]\s))", text)
    return [piece.strip(" \t#*-|") for piece in pieces if len(piece.strip()) >= 12]


def _problem_text(error: Exception) -> str:
    """The error in words a small model can act on, without echoing the whole input."""
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors()[:3]
        )
    return str(error)[:500]


def _read_json(reply: str) -> dict:
    """The JSON object in a reply that may also hold reasoning, prose or a code fence."""
    reply = reply.rsplit("</think>", 1)[-1]
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise ValueError("there is no JSON object in it")
    return json.loads(reply[start : end + 1])


class SkillExtractionService:
    def __init__(
        self,
        repository,
        knowledge_service,
        skill_service,
        retrieval_service,
        tool_registry,
        llm_provider,
        pii_guard,
        observability_service=None,
    ):
        self.repository = repository
        self.knowledge_service = knowledge_service
        self.skill_service = skill_service
        self.retrieval_service = retrieval_service
        self.llm_provider = llm_provider
        self.pii_guard = pii_guard
        self.observability_service = observability_service
        # Risk and permissions are authorization state and never reach a prompt.
        self._tools = [
            {
                "name": tool.name,
                "description": tool.description,
                "fields": list(tool.input_model.model_fields),
            }
            for tool in tool_registry.list()
        ]

    async def extract(self, context: TenantContext, job_id: str, document_ids: list[str]) -> dict:
        """Read the documents and save what they describe as drafts. Safe to run again."""
        if not hasattr(self.llm_provider, "complete_json"):
            raise ModelMissingError()
        documents = []
        for document_id in document_ids:
            try:
                documents.append(await self.knowledge_service.get_document(context, document_id))
            except NotFoundError:
                raise DocumentGoneError()
        units = [_Unit([d], records=False) for d in documents if not is_record(d)]
        records = [d for d in documents if is_record(d)]
        if records:
            units.append(_Unit(records, records=True))

        total = _Outcome()
        for unit in units:
            earlier = await self.repository.get_run(context.tenant_id, unit.key)
            same_job = earlier is not None and earlier[0] == job_id
            partial = earlier is not None and "partial" in earlier[1]
            if same_job and not partial:
                # This job was postponed after it finished these documents.
                total.add(earlier[1])
                continue
            if (
                earlier
                and not partial
                and not earlier[1]["problems"]
                and await self._still_used(context, unit)
            ):
                total.unchanged += [d.id for d in unit.documents]
                continue
            # What an interrupted attempt saved still belongs in this job's result.
            outcome = _Outcome(skills=earlier[1]["skills"] if same_job else [])
            result = vars(outcome)
            try:
                await self._extract_unit(context, job_id, unit, outcome, total)
            except Exception:
                await self.repository.save_run(
                    context.tenant_id, unit.key, job_id, {**result, "partial": True}
                )
                raise
            await self.repository.save_run(context.tenant_id, unit.key, job_id, result)
            total.add(result)
        return vars(total)

    async def _still_used(self, context, unit: _Unit) -> bool:
        """After every draft from it was rejected, a document may be read again."""
        for document in unit.documents:
            if await self.skill_service.skills_citing(context, document.id):
                return True
        return False

    async def _extract_unit(
        self, context, job_id: str, unit: _Unit, outcome: _Outcome, total: _Outcome
    ) -> None:
        if unit.records and len(unit.documents) < MIN_RECORDS:
            outcome.problem(unit.title, f"A pattern needs at least {MIN_RECORDS} records.")
            return
        for procedure, text in await self._find_procedures(context, job_id, unit, outcome):
            try:
                extracted = await self._ask(
                    context,
                    job_id,
                    prompts.extract_rules(procedure.name, text, unit.records, self._tools),
                    ExtractedRules,
                    compile_skill,
                )
            except _UnusableReply:
                outcome.problem(procedure.name, "The AI model gave no usable reply for it.")
                continue
            definition, dropped, reason = self._verified(unit, extracted)
            outcome.dropped_rules += dropped
            if definition is None:
                outcome.problem(procedure.name, reason)
                continue
            taken = {skill["id"] for skill in [*total.skills, *outcome.skills]}
            skill_id, saved, reason = await self._save(context, procedure, definition, taken)
            if reason:
                outcome.problem(procedure.name, reason)
            if saved:
                outcome.skills.append(saved)
            try:
                await self._find_conflicts(context, job_id, unit, procedure, definition, skill_id)
            except _UnusableReply:
                outcome.problem(
                    procedure.name, "Contradictions with other documents could not be checked."
                )

    async def _find_procedures(self, context, job_id, unit: _Unit, outcome: _Outcome) -> list:
        """Each procedure once, with the text it was found in."""
        if unit.records:
            # shortcut: long records are cut to fit one call; split them when that loses evidence.
            share = TEXT_CHARS // len(unit.documents)
            parts = ["\n\n".join(f"[record]\n{d.content[:share]}" for d in unit.documents)]
        else:
            parts = split_text(unit.documents[0].content)
        if len(parts) > MAX_PARTS:
            raise TextTooLongError()
        found: dict[str, tuple[FoundProcedure, str]] = {}
        for part in parts:
            try:
                reply = await self._ask(
                    context, job_id, prompts.find_procedures(part, unit.records), FoundProcedures
                )
            except _UnusableReply:
                outcome.problem(unit.title, "The AI model gave no usable reply for a part of it.")
                continue
            for procedure in reply.procedures:
                key = _name_key(procedure.name)
                first, text = found.get(key, (procedure, ""))
                if part in text:
                    continue
                if text and len(text) + len(part) > TEXT_CHARS:
                    outcome.problem(
                        procedure.name, "It is spread over too much text to read whole."
                    )
                    continue
                found[key] = (first, f"{text}\n\n{part}" if text else part)
        return list(found.values())

    async def _ask(self, context, job_id: str, prompt: str, model: type[BaseModel], check=None):
        """Ask for JSON of one shape. A reply that does not fit gets one more try."""
        asked = prompt
        for _ in range(2):
            reply = await self._call(context, job_id, asked)
            try:
                answer = model.model_validate(_read_json(reply))
                if check is not None:
                    check(answer)
                return answer
            except (ValueError, RecursionError) as exc:
                asked = prompts.repair(prompt, reply, _problem_text(exc))
        raise _UnusableReply()

    async def _call(self, context: TenantContext, job_id: str, prompt: str) -> str:
        succeeded = False
        try:
            reply = await call_llm(self.llm_provider.complete_json, prompt)
            succeeded = True
            return reply
        finally:
            usage = _current_llm_usage.get() or _current_llm_failed_usage.get()
            if self.observability_service is not None and usage is not None:
                await self.observability_service.record_llm_usage(
                    build_llm_usage_record(
                        usage,
                        call_type=LLM_CALL_TYPE_EXTRACT_SKILL,
                        succeeded=succeeded,
                        tenant_id=context.tenant_id,
                        request_id=job_id,
                        principal_id=context.user_id,
                    )
                )

    def _verified(
        self, unit: _Unit, extracted: ExtractedRules
    ) -> tuple[Optional[SkillDefinition], int, str]:
        """Keep the rules whose words are in the stored text, if they still make a whole skill."""
        tools = {tool["name"] for tool in self._tools}
        kept: list[Rule] = []
        sources: list[list[Source]] = []
        dropped: list[Rule] = []
        for rule in extracted.rules:
            found = self._sources(unit, rule)
            if not found or (rule.kind == "tool" and rule.tool not in tools):
                dropped.append(rule)
            else:
                kept.append(rule)
                sources.append(found)
        if not kept:
            return None, len(dropped), "None of its rules could be found word for word in the text."
        if any(rule.kind == "tool" for rule in kept) and any(
            rule.kind in ("check", "approval") for rule in dropped
        ):
            return (
                None,
                len(dropped),
                "A check or approval could not be confirmed, so its actions would be unguarded.",
            )
        prefix = f"Observed in {len(unit.documents)} records, not written: " if unit.records else ""
        try:
            definition = compile_skill(
                extracted.model_copy(update={"rules": kept}), sources, title_prefix=prefix
            )
        except ValueError:
            return (
                None,
                len(dropped),
                "A rule that others depend on could not be found word for word in the text.",
            )
        return definition, len(dropped), ""

    @staticmethod
    def _sources(unit: _Unit, rule: Rule) -> list[Source]:
        """Where each quote stands, or nothing when one of them does not or evidence is thin."""
        sources: dict[tuple[str, str], Source] = {}
        for quote in rule.quotes:
            # A word or two can be found anywhere and proves nothing.
            if len(quote.split()) < 3:
                return []
            holders = [(d, find_quote(quote, d.content)) for d in unit.documents]
            holders = [(d, words) for d, words in holders if words and len(words) <= 2000]
            if not holders:
                return []
            for document, words in holders:
                # One quote per record is enough evidence, and a step holds at most five.
                key = (document.id, "" if unit.records else quote)
                sources.setdefault(key, Source(document_id=document.id, quote=words))
        if unit.records and len(sources) < MIN_RECORDS:
            return []
        return list(sources.values())[:5]

    async def _save(
        self, context, procedure: FoundProcedure, definition: SkillDefinition, taken: set[str]
    ) -> tuple[Optional[str], Optional[dict], str]:
        """Save a draft. Returns the skill it belongs to, what was saved, and why nothing was."""
        # shortcut: two jobs reading one document at the same moment can create it twice;
        # lock per company if that happens.
        skill = self._same_procedure(
            await self.skill_service.list_skills(context), procedure.name, definition
        )
        if skill is None:
            created = await self.skill_service.create_skill(
                context,
                name=procedure.name,
                purpose=procedure.purpose,
                definition=definition,
                origin="extracted",
            )
            return created.id, {"id": created.id, "name": created.name}, ""
        current = skill.draft or skill.published
        if current is not None and (
            current.definition == definition or _quotes(current.definition) == _quotes(definition)
        ):
            return skill.id, None, ""
        if skill.id in taken:
            return skill.id, None, f"The skill {skill.name} already covers it in this request."
        if skill.draft is not None and skill.draft.origin == "person":
            return skill.id, None, f"A person is editing a draft of the skill {skill.name}."
        await self.skill_service.save_draft(context, skill.id, definition, origin="extracted")
        return skill.id, {"id": skill.id, "name": skill.name}, ""

    @staticmethod
    def _same_procedure(skills: list, name: str, definition: SkillDefinition):
        """The skill with the same name, else the one that shares most of its quotes."""
        for skill in skills:
            if _name_key(skill.name) == _name_key(name):
                return skill
        quotes = _quotes(definition)
        best, best_share = None, 0.0
        for skill in skills:
            for existing in map(_quotes, definitions_of(skill)):
                share = len(quotes & existing) / (min(len(quotes), len(existing)) or 1)
                if share >= 0.5 and share > best_share:
                    best, best_share = skill, share
        return best

    async def _find_conflicts(
        self,
        context: TenantContext,
        job_id: str,
        unit: _Unit,
        procedure: FoundProcedure,
        definition: SkillDefinition,
        skill_id: Optional[str],
    ) -> None:
        """Compare the rules with other skills and documents, and store what contradicts."""
        own = {document.id for document in unit.documents}
        others = {
            (source.document_id, collapse(source.quote))
            for skill in await self.skill_service.list_skills(context)
            for existing in definitions_of(skill)
            for source in sources_of(existing)
        }
        related = await self.retrieval_service.approved_search(
            context, f"{procedure.name}. {procedure.purpose}"
        )
        others |= {
            (item.document_id, collapse(sentence))
            for item in related.items
            for sentence in _sentences(item.content)
        }
        rules = {(source.document_id, collapse(source.quote)) for source in sources_of(definition)}
        candidates = {
            hashlib.sha256(json.dumps(sorted([rule, other])).encode()).hexdigest(): (rule, other)
            for rule in sorted(rules)
            for other in sorted(others)
            if other[0] not in own and _may_contradict(rule[1], other[1])
        }
        known = await self.repository.known_conflicts(context.tenant_id, list(candidates))
        titles = {document.id: document.provenance for document in unit.documents}
        texts: dict[str, str] = {}
        pairs = []
        for fingerprint, (rule, other) in candidates.items():
            if fingerprint in known or len(pairs) == MAX_PAIRS:
                continue
            if other[0] not in texts:
                try:
                    document = await self.knowledge_service.get_document(context, other[0])
                    active = document.status is KnowledgeStatus.ACTIVE
                    texts[other[0]] = document.content if active else ""
                    titles[other[0]] = document.provenance
                except NotFoundError:
                    texts[other[0]] = ""
            if quote_stands(other[1], texts[other[0]]):
                pairs.append((fingerprint, rule, other))
        if not pairs:
            return
        answer = await self._ask(
            context,
            job_id,
            prompts.find_conflicts(procedure.name, [(r[1], o[1]) for _, r, o in pairs]),
            FoundConflicts,
        )
        for conflict in answer.conflicts:
            if not 1 <= conflict.pair <= len(pairs):
                continue
            fingerprint, *sides = pairs[conflict.pair - 1]
            await self.repository.add_conflict(
                context.tenant_id,
                collapse(conflict.topic)[:200],
                skill_id,
                [{"document_id": d, "title": titles[d], "quote": quote} for d, quote in sides],
                fingerprint,
            )

    async def list_conflicts(self, context: TenantContext, limit: int, offset: int) -> tuple:
        return await self.repository.list_conflicts(context.tenant_id, limit, offset)

    async def resolve_conflict(
        self, context: TenantContext, conflict_id: str, note: str
    ) -> Optional[dict]:
        """Close a contradiction with a person's note, masked like all stored content."""
        masked = (await run_in_threadpool(self.pii_guard.sanitize, note)).sanitized_text
        return await self.repository.resolve_conflict(
            context.tenant_id, conflict_id, context.user_id, masked
        )
