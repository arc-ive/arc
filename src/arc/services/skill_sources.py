"""Whether the words a skill quotes are really in a document."""

import re
from typing import Optional

from arc.domain.skill_definition import SkillDefinition, Source


def collapse(text: str) -> str:
    return " ".join(text.split())


def find_quote(quote: str, text: str) -> Optional[str]:
    """The quote as it stands in the text, with the text's own whitespace.

    Any whitespace matches any other and nothing else may differ. A piece of a longer
    word or number is not a match.
    """
    words = r"\s+".join(re.escape(word) for word in quote.split())
    match = re.search(rf"(?<!\w)(?<!\d[.,]){words}(?!\w)(?![.,]\d)", text) if words else None
    return match[0] if match else None


def quote_stands(quote: str, text: str) -> bool:
    return find_quote(quote, text) is not None


def definitions_of(skill) -> list[SkillDefinition]:
    """The draft first, then the published version."""
    return [version.definition for version in (skill.draft, skill.published) if version]


def sources_of(definition: SkillDefinition) -> list[Source]:
    return [source for step in definition.steps for source in step.sources]
