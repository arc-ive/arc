"""Whether the words a skill quotes are really in a document."""

import re
from typing import Optional

from arc.domain.skill_definition import Condition, SkillDefinition, Source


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


def unsupported_numbers(definition: SkillDefinition) -> list[str]:
    """Rules that compare with a number their own quotes do not contain, in plain words.

    A quote proves that the words exist, not that the rule reads them correctly. This finds the
    mistake that costs most: 30 days in the text and 60 in the rule. It is a hint for the
    reviewer, because the text may also say "thirty".
    """
    found = []
    for step in definition.steps:
        conditions: list[Condition] = [*step.when, *getattr(step, "require", [])]
        for case in getattr(step, "cases", []):
            conditions += case.when
        quoted = {
            float(number.replace(",", ""))
            for source in step.sources
            for number in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", source.quote)
        }
        for condition in conditions:
            values = condition.right if isinstance(condition.right, list) else [condition.right]
            for value in values:
                if type(value) in (int, float) and abs(value) not in quoted:
                    message = f"{step.title}: the number {value} is not in the quoted text."
                    if step.sources and message not in found:
                        found.append(message)
    return found
