"""PII Guard service for Arc.

An in-process text sanitization service built on Microsoft Presidio
(Analyzer + Anonymizer). It detects configured PII categories in input
text and applies configured anonymization operations so that PII is
removed before text reaches downstream AI processing.

Presidio is not a complete security boundary: tenant
isolation, access control, data minimization, and secure logging remain
application responsibilities. This service performs no authorization
checks and is not an authorization mechanism.

Behavior notes (implementation decisions, not product requirements):

- The service is stateless: no persistence, no caches, no logs of input
  or detected values.
- Sanitization fails closed: any analysis or anonymization error raises
  PiiGuardError instead of returning unsanitized text.
- Error messages never contain the input text or detected values.
- The default category set and operator behavior are explicit and
  testable via PiiGuardConfig.
- The default categories are globally applicable (PERSON, EMAIL_ADDRESS,
  PHONE_NUMBER, CREDIT_CARD, IBAN_CODE, IP_ADDRESS, US_SSN, CREDENTIAL).
  Additional regional identifiers remain configurable through PiiGuardConfig.enabled_categories.
- Mask sizing is derived from the detected spans: the mask operator is
  configured to cover the longest merged span per entity type, so the
  complete detected entity is masked regardless of its length.
"""

import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple

SUPPORTED_OPERATORS = frozenset({"replace", "mask", "redact"})

DEFAULT_ENABLED_CATEGORIES = frozenset(
    {
        "PERSON",
        "EMAIL_ADDRESS",
        "PHONE_NUMBER",
        "CREDIT_CARD",
        "IBAN_CODE",
        "IP_ADDRESS",
        "US_SSN",
        "CREDENTIAL",
    }
)

_CREDENTIAL_PATTERNS = [
    ("github_pat", r"ghp_[A-Za-z0-9]{20,}"),
    ("github_oauth", r"gho_[A-Za-z0-9]{20,}"),
    ("github_fine_grained", r"github_pat_[A-Za-z0-9_]{20,}"),
    ("openai_project_key", r"sk-proj-[A-Za-z0-9_-]{20,}"),
    ("openai_legacy_key", r"sk-[A-Za-z0-9]{20,}"),
    ("aws_access_key", r"AKIA[0-9A-Z]{16}"),
    ("private_key_header", r"-----BEGIN\s+(?:RSA|EC|DSA|OPENSSH)?\s*PRIVATE KEY-----"),
    ("jwt_token", r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
]

_CREDENTIAL_CONTEXT = [
    "Authorization",
    "Bearer",
    "token",
    "key",
    "secret",
    "credential",
]

# ---------------------------------------------------------------------------
# SSN coverage gap
# ---------------------------------------------------------------------------
# Presidio's built-in UsSsnRecognizer deliberately rejects canonical
# sample/placeholder SSNs (123-45-6789, 987-65-4320, 078-05-1120 and
# their bare-digit equivalents).  This is correct for general-purpose
# PII detection but Arc's acceptance criteria (#215, from closed #167)
# require detecting every value that *looks* like an SSN, including
# samples.
#
# ArcSsnRecognizer uses the same patterns and context words as the
# built-in recognizer but overrides invalidate_result to preserve the
# structural checks (area/group/serial cannot be all zeros, all-same-
# digit rejection, mismatched delimiters) while removing the canonical-
# sample check.  Presidio's analyzer takes the max score when multiple
# recognizers fire, so there is no conflict with the built-in.
#
# Bare 9-digit matches are context-gated (#215 AC2/AC4): the bare
# pattern scores 0.05, which Presidio's context enhancer raises to
# ~0.40 only when SSN context words appear nearby.  The US_SSN minimum
# score below drops unboosted bare matches (order references, ticket
# numbers) while keeping dashed SSNs (0.50 base) and context-supported
# bare SSNs.  No other entity type is affected.
# ---------------------------------------------------------------------------

_SSN_CONTEXT = [
    "social",
    "security",
    "ssn",
    "ssns",
    "ssid",
]

# Minimum score for a US_SSN detection to be applied.  Bare 9-digit
# matches score 0.05 without SSN context and ~0.40 with it; dashed
# matches score 0.50 before any boost.  0.20 sits between with margin
# on both sides.  Entity-specific: no other PII category is affected.
_US_SSN_MIN_SCORE = 0.20


# The spaCy model Presidio's NLP engine loads. Only PERSON detection uses it:
# EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD, IBAN_CODE, IP_ADDRESS, US_SSN and
# CREDENTIAL are pattern or checksum recognizers that never consult the model.
# Nothing here reads word vectors or similarity — the capability en_core_web_lg
# adds over en_core_web_sm — so on paper the small model looks sufficient.
#
# It is not, and the default stays large. Measured PERSON recall over 10 names
# x 8 sentence contexts (80 cases):
#
#     en_core_web_lg   79/80  98.8%   445 MB
#     en_core_web_sm   77/80  96.2%    15 MB
#
# The three regressions are the same name in three different contexts, all
# caught by lg. The whole PII suite (94 tests) passes on both models, which is
# why the suite alone cannot settle this: only 8 of those tests mention PERSON
# and they use simple Anglo names. A miss here is not a cosmetic degradation —
# it is personal data flowing unredacted into embeddings, stored chunks and LLM
# prompts, which is exactly what this service exists to prevent. ~430 MB does
# not buy that.
#
# Configurable rather than hardcoded so the choice is explicit and testable,
# and so a deployment that has measured recall on its OWN corpus can opt into
# the small model deliberately. See docs/evaluation/PII_SPACY_MODEL.md.
_DEFAULT_SPACY_MODEL = "en_core_web_lg"


@lru_cache(maxsize=1)
def _load_nlp_engine(model_name: str):
    """Load the spaCy model once per process: it costs hundreds of MB per copy."""
    from presidio_analyzer.nlp_engine import NlpEngineProvider

    return NlpEngineProvider(
        nlp_configuration={
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": model_name}],
        }
    ).create_engine()


def _build_nlp_engine():
    """Build Presidio's NLP engine against the configured spaCy model.

    Presidio's default provider hardcodes en_core_web_lg. Passing an explicit
    engine is what makes PII_SPACY_MODEL take effect; without it the env var
    would be silently ignored, which is worse than not offering the knob.
    """
    model_name = os.getenv("PII_SPACY_MODEL", _DEFAULT_SPACY_MODEL).strip()
    if not model_name:
        raise PiiGuardError("PII_SPACY_MODEL must not be empty")
    return _load_nlp_engine(model_name)


def _build_arc_ssn_recognizer():
    """Create the Arc SSN recognizer, importing Presidio lazily.

    The class is defined here (rather than at module scope) so that
    importing this module never pulls in presidio/spaCy: those imports
    happen only when an analyzer is actually built.  Keeps module
    import ~10ms instead of ~1s on the app-startup path.
    """
    from presidio_analyzer import Pattern, PatternRecognizer

    class _ArcSsnRecognizer(PatternRecognizer):
        """SSN recognizer that does not reject canonical sample SSNs.

        Uses the same patterns as Presidio's built-in UsSsnRecognizer
        but overrides the validation that rejects well-known placeholder
        SSNs like 123-45-6789.  Structural checks (area/group/serial
        zeros, all-same-digit, mismatched delimiters) are preserved.
        """

        def __init__(
            self,
            supported_language: str = "en",
            supported_entity: str = "US_SSN",
            name: str = "arc_us_ssn_detector",
        ) -> None:
            patterns = [
                Pattern(
                    "arc_ssn_dash",
                    r"\b([0-9]{3})[- .]([0-9]{2})[- .]([0-9]{4})\b",
                    0.5,
                ),
                Pattern(
                    "arc_ssn_bare",
                    r"\b[0-9]{9}\b",
                    0.05,
                ),
            ]
            super().__init__(
                supported_entity=supported_entity,
                patterns=patterns,
                context=_SSN_CONTEXT,
                supported_language=supported_language,
                name=name,
            )

        def invalidate_result(self, pattern_text: str) -> bool:
            # -- structural checks (keep) --
            delimiter_counts: dict[str, int] = defaultdict(int)
            for c in pattern_text:
                if c in (".", "-", " "):
                    delimiter_counts[c] += 1
            if len(delimiter_counts) > 1:
                return True

            only_digits = "".join(c for c in pattern_text if c.isdigit())
            if len(only_digits) == 9:
                if all(only_digits[0] == c for c in only_digits):
                    return True
                if only_digits[3:5] == "00" or only_digits[5:] == "0000":
                    return True
                if only_digits[:3] in ("000", "666"):
                    return True

            return False

    return _ArcSsnRecognizer()


# A title is where the name model guesses worst ("E2E Smoke Skill" read as a person), so
# there a name counts only if the model still sees it inside a sentence.
_LABEL_FRAME = ("We follow the ", " process.")


class PiiGuardError(Exception):
    """Raised when PII analysis or anonymization fails.

    Messages never contain the input text or detected values, so the
    error can be logged safely.
    """


@dataclass
class PiiDetection:
    """A single detected PII entity in the input text."""

    entity_type: str
    start: int
    end: int
    score: float


@dataclass
class PiiResult:
    """Result of a PII sanitization operation."""

    sanitized_text: str
    detections: List[PiiDetection] = field(default_factory=list)

    @property
    def detected_count(self) -> int:
        """Number of PII entities detected in the input."""
        return len(self.detections)

    @property
    def unchanged(self) -> bool:
        """True when no PII was detected and the text was left as is."""
        return not self.detections


@dataclass
class PiiGuardConfig:
    """Configuration for the PII Guard service.

    Defaults are implementation decisions, not ADR requirements:

    - enabled_categories: None uses DEFAULT_ENABLED_CATEGORIES; an empty
      set disables all detection; otherwise only the given categories
      are detected.
    - operators: maps entity type to an anonymization operator among
      "replace", "mask", and "redact". Entity types without an operator
      entry use the Presidio default (replace with the entity label).
      None applies the Presidio default to every detected entity.
    """

    enabled_categories: Optional[Set[str]] = None
    operators: Optional[Dict[str, str]] = None
    mask_char: str = "*"
    analyzer_language: str = "en"

    def __post_init__(self) -> None:
        if self.enabled_categories is not None and (
            not isinstance(self.enabled_categories, set)
            or not all(isinstance(category, str) for category in self.enabled_categories)
        ):
            raise ValueError("enabled_categories must be a set of strings or None")

        if self.operators is not None:
            if not isinstance(self.operators, dict):
                raise ValueError("operators must be a dictionary or None")
            if not all(isinstance(entity_type, str) for entity_type in self.operators):
                raise ValueError("operator entity types must be strings")
            unknown = set(self.operators.values()) - SUPPORTED_OPERATORS
            if unknown:
                raise ValueError(
                    f"Unsupported anonymization operators: {sorted(unknown)}; "
                    f"supported operators are {sorted(SUPPORTED_OPERATORS)}"
                )

        if not isinstance(self.mask_char, str) or len(self.mask_char) != 1:
            raise ValueError("mask_char must be a single character")

        if not isinstance(self.analyzer_language, str) or not self.analyzer_language:
            raise ValueError("analyzer_language must be a non-empty string")


class PiiGuardService:
    """Sanitizes text by detecting and anonymizing configured PII.

    Stateless content transformation: no persistence, no tenant or
    identity awareness, and no authorization decisions. Instances are
    cheap and reusable.

    The Presidio engines are created lazily on first use and can be
    injected for testing.
    """

    def __init__(
        self,
        config: Optional[PiiGuardConfig] = None,
        analyzer_engine: Any = None,
        anonymizer_engine: Any = None,
    ):
        self.config = config if config is not None else PiiGuardConfig()
        self._analyzer_engine = analyzer_engine
        self._anonymizer_engine = anonymizer_engine

    def sanitize_label(self, label: str) -> PiiResult:
        """Sanitize a short name such as a Skill title.

        Pattern detections (e-mail, phone, ids, credentials) are the same as in
        ``sanitize``. Only for a title (no lower-case word) is the name model held
        to a second look; a label written as a sentence is treated like any text.
        """
        result = self.sanitize(label)
        if any(word[0].islower() for word in label.split()) or not any(
            detection.entity_type == "PERSON" for detection in result.detections
        ):
            return result
        found = self._analyze(label)
        kept = self._confirmed_in_a_sentence(label, found)
        if len(kept) == len(found):
            return result
        return PiiResult(
            sanitized_text=self._anonymize(label, kept) if kept else label,
            detections=[PiiDetection(r.entity_type, r.start, r.end, r.score) for r in kept],
        )

    def sanitize(self, text: str) -> PiiResult:
        """Sanitize input text and return the result.

        Args:
            text: The text to sanitize. Must be a string.

        Returns:
            PiiResult with the sanitized text and the detections that
            were found and handled.

        Raises:
            TypeError: If text is not a string.
            PiiGuardError: If analysis or anonymization fails. The
                service never returns unsanitized text as a successful
                result.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")

        if not text:
            return PiiResult(sanitized_text=text)

        if self.config.enabled_categories is not None and not self.config.enabled_categories:
            return PiiResult(sanitized_text=text)

        analyzer_results = self._analyze(text)
        if not analyzer_results:
            return PiiResult(sanitized_text=text)

        anonymized_text = self._anonymize(text, analyzer_results)

        detections = [
            PiiDetection(
                entity_type=result.entity_type,
                start=result.start,
                end=result.end,
                score=result.score,
            )
            for result in analyzer_results
        ]
        return PiiResult(sanitized_text=anonymized_text, detections=detections)

    def pseudonymize(self, text: str, known: Dict[str, str]) -> str:
        """Replace each detection with a numbered placeholder such as ``<PERSON_1>``.

        ``known`` maps placeholders to real values and grows with every call, so the same
        value keeps its placeholder. It holds the personal data: never log it or send it on.
        Fails closed like ``sanitize``.
        """
        if not text or self.config.enabled_categories == set():
            return text
        spans: List[List[Any]] = []
        for found in sorted(self._analyze(text), key=lambda item: (item.start, -item.end)):
            if spans and found.start < spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], found.end)
            else:
                spans.append([found.start, found.end, found.entity_type])
        by_value = {value: placeholder for placeholder, value in known.items()}
        parts, position = [], 0
        for start, end, entity_type in spans:
            value = text[start:end]
            if value not in by_value:
                number = 1 + sum(key.startswith(f"<{entity_type}_") for key in known)
                by_value[value] = f"<{entity_type}_{number}>"
                known[by_value[value]] = value
            parts += [text[position:start], by_value[value]]
            position = end
        masked = "".join(parts) + text[position:]
        # The analyzer can miss a value it found elsewhere.
        for value in sorted(by_value, key=len, reverse=True):
            masked = re.sub(
                rf"(?<!\w){re.escape(value)}(?!\w)", lambda _, new=by_value[value]: new, masked
            )
        return masked

    def _confirmed_in_a_sentence(self, label: str, results: Any) -> Any:
        prefix, suffix = _LABEL_FRAME
        confirmed = [
            (found.start - len(prefix), found.end - len(prefix))
            for found in self._analyze(prefix + label + suffix)
            if found.entity_type == "PERSON"
        ]
        return [
            result
            for result in results
            if result.entity_type != "PERSON"
            or any(start < result.end and result.start < end for start, end in confirmed)
        ]

    def _analyze(self, text: str) -> Any:
        entities = self._entity_filter()
        try:
            results = self._analyzer().analyze(
                text=text,
                language=self.config.analyzer_language,
                entities=entities,
            )
        except Exception as exc:
            raise PiiGuardError("PII analysis failed") from exc
        # Context gate for bare SSNs (#215 AC2/AC4): the bare 9-digit
        # pattern scores 0.05, boosted to ~0.40 only by nearby SSN
        # context.  Dropping sub-threshold US_SSN results keeps dashed
        # SSNs (0.50+) and context-supported bare SSNs while leaving
        # order references and other bare 9-digit non-SSNs untouched.
        # Entity-specific: every other category passes through unchanged.
        return [
            result
            for result in results
            if result.entity_type != "US_SSN" or result.score >= _US_SSN_MIN_SCORE
        ]

    def _anonymize(self, text: str, analyzer_results: Any) -> str:
        operators = self._operators(text, analyzer_results)
        try:
            engine_result = self._anonymizer().anonymize(
                text=text,
                analyzer_results=analyzer_results,
                operators=operators,
            )
        except Exception as exc:
            raise PiiGuardError("PII anonymization failed") from exc
        return engine_result.text

    def _entity_filter(self) -> Optional[List[str]]:
        if self.config.enabled_categories is None:
            return sorted(DEFAULT_ENABLED_CATEGORIES)
        return sorted(self.config.enabled_categories)

    def _operators(self, text: str, analyzer_results: Any) -> Optional[Dict[str, Any]]:
        if not self.config.operators:
            return None

        from presidio_anonymizer.entities import OperatorConfig

        operators: Dict[str, Any] = {}
        for entity_type in {result.entity_type for result in analyzer_results}:
            operator_name = self.config.operators.get(entity_type)
            if operator_name is None:
                continue
            if operator_name == "replace":
                operators[entity_type] = OperatorConfig(
                    "replace", {"new_value": f"<{entity_type}>"}
                )
            elif operator_name == "mask":
                operators[entity_type] = OperatorConfig(
                    "mask",
                    {
                        "masking_char": self.config.mask_char,
                        "chars_to_mask": self._mask_chars(entity_type, analyzer_results, text),
                        "from_end": False,
                    },
                )
            elif operator_name == "redact":
                operators[entity_type] = OperatorConfig("redact", None)
        return operators or None

    @staticmethod
    def _mask_chars(entity_type: str, analyzer_results: Any, text: str) -> int:
        """Return the mask length covering the longest detected span of a type.

        The Presidio anonymizer merges same-type spans that intersect or are
        separated only by spaces before operating on them, and its mask
        operator masks at most ``min(span_length, chars_to_mask)`` characters.
        Sizing ``chars_to_mask`` to the longest such merged span guarantees
        every detected span of this entity type is masked completely. Because
        the operator clamps to the span length, a slight over-estimate is
        harmless.
        """
        spans = sorted(
            (result.start, result.end)
            for result in analyzer_results
            if result.entity_type == entity_type
        )
        merged: List[Tuple[int, int]] = []
        for start, end in spans:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        runs: List[Tuple[int, int]] = []
        for start, end in merged:
            if runs and re.fullmatch(r" +", text[runs[-1][1] : start]):
                runs[-1] = (runs[-1][0], end)
            else:
                runs.append((start, end))
        return max(end - start for start, end in runs)

    def _analyzer(self) -> Any:
        if self._analyzer_engine is None:
            from presidio_analyzer import (
                AnalyzerEngine,
                Pattern,
                PatternRecognizer,
                RecognizerRegistry,
            )

            registry = RecognizerRegistry()
            registry.load_predefined_recognizers()

            credential_recognizer = PatternRecognizer(
                supported_entity="CREDENTIAL",
                name="credential_detector",
                patterns=[Pattern(name, pattern, 0.9) for name, pattern in _CREDENTIAL_PATTERNS],
                context=_CREDENTIAL_CONTEXT,
            )
            registry.add_recognizer(credential_recognizer)

            registry.add_recognizer(_build_arc_ssn_recognizer())

            self._analyzer_engine = AnalyzerEngine(
                registry=registry,
                nlp_engine=_build_nlp_engine(),
            )
        return self._analyzer_engine

    def _anonymizer(self) -> Any:
        if self._anonymizer_engine is None:
            from presidio_anonymizer import AnonymizerEngine

            self._anonymizer_engine = AnonymizerEngine()
        return self._anonymizer_engine
