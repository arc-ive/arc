"""Configurable, provider-agnostic embedding abstraction (Secure RAG).

Provider selection is environment-driven (``EMBEDDING_PROVIDER`` /
``EMBEDDING_MODEL``, documented in ``.env.example``) and fails closed:
an unknown provider or an invalid configuration raises
``EmbeddingConfigurationError`` before any service is built.

Supported providers:

- ``deterministic`` — local word-hash provider for development and tests.
- ``openai`` — OpenAI (text-embedding-3-small), directly or through
  ``EMBEDDING_BASE_URL``.
- ``workers_ai`` — Cloudflare Workers AI (bge-m3) over the same client.

Embedding storage is fixed at ``EMBEDDING_DIMENSIONS`` dimensions
(``vector(1024)`` in the schema); providers produce exactly this dimension,
and the retrieval service validates provider output against it so that
storage-dimension mismatches fail fast with a clear error instead of a
database error.
"""

import math
import os
import re
import zlib
from dataclasses import dataclass, field
from typing import List, Optional, Protocol, runtime_checkable

from arc.services.llm import quota_error, workers_ai_base_url

EMBEDDING_DIMENSIONS = 1024
_WORKERS_AI_DEFAULT_MODEL = "@cf/baai/bge-m3"
_WORKERS_AI_BATCH = 100


class EmbeddingError(Exception):
    """Raised when an embedding provider cannot produce a vector.

    Embedding failures are fail-closed: nothing is persisted and no
    partial or misleading retrieval results are produced.
    """


class EmbeddingConfigurationError(Exception):
    """Raised when the embedding configuration is missing or invalid.

    Configuration failures fail closed: the application refuses to start
    with an unsupported provider or an invalid value.
    """


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Provider-agnostic embedding interface.

    Implementations must be deterministic for identical inputs and
    produce exactly ``EMBEDDING_DIMENSIONS``-dimensional vectors.
    """

    def embed(self, text: str) -> List[float]:
        """Return the embedding vector for ``text``."""
        ...

    def embed_many(self, texts: List[str]) -> List[List[float]]:
        """Return the embedding vectors for ``texts`` (in order)."""
        ...


@dataclass(frozen=True)
class EmbeddingSettings:
    """Embedding configuration derived from the environment.

    ``provider`` is ``deterministic`` (development/tests), ``openai`` or
    ``workers_ai``.

    ``api_key`` is the OpenAI key or the Cloudflare token. With ``openai``
    behind a gateway (``base_url`` set) the gateway holds the credential and
    the key is optional.
    """

    provider: str = "deterministic"
    model: Optional[str] = None
    api_key: Optional[str] = field(default=None, repr=False)
    base_url: Optional[str] = None
    account_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.provider or not self.provider.strip():
            raise EmbeddingConfigurationError("EMBEDDING_PROVIDER must not be empty")
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            raise EmbeddingConfigurationError("EMBEDDING_BASE_URL must be an http or https URL")
        if self.provider == "openai" and not self.api_key and not self.base_url:
            raise EmbeddingConfigurationError(
                "OPENAI_API_KEY is required when EMBEDDING_BASE_URL is not configured"
            )
        if self.provider == "workers_ai":
            try:
                workers_ai_base_url(self.account_id, self.api_key)
            except ValueError as exc:
                raise EmbeddingConfigurationError(str(exc)) from exc
            if self.model and not self.model.startswith("@"):
                raise EmbeddingConfigurationError(
                    "EMBEDDING_MODEL must be a Workers AI model id such as "
                    + _WORKERS_AI_DEFAULT_MODEL
                )


def get_embedding_settings() -> EmbeddingSettings:
    """Build embedding settings from the environment.

    Defaults to the deterministic provider, so the application runs without
    configuration while keeping the configuration explicit.
    """
    provider = os.getenv("EMBEDDING_PROVIDER", "deterministic")
    workers = provider == "workers_ai"
    return EmbeddingSettings(
        provider=provider,
        model=os.getenv("EMBEDDING_MODEL") or None,
        api_key=os.getenv("CLOUDFLARE_AI_TOKEN" if workers else "OPENAI_API_KEY") or None,
        base_url=os.getenv("EMBEDDING_BASE_URL") or None,
        account_id=os.getenv("CLOUDFLARE_ACCOUNT_ID") or None,
    )


def build_embedding_provider(settings: EmbeddingSettings) -> EmbeddingProvider:
    """Build the configured embedding provider.

    Raises:
        EmbeddingConfigurationError: for any unsupported provider.
            Fail closed: unknown providers are never silently substituted.
    """
    if settings.provider == "deterministic":
        return DeterministicEmbeddingProvider()
    if settings.provider == "openai":
        # When routing through a gateway (base_url set), the gateway
        # manages the provider credential per ADR-007. The OpenAI SDK
        # requires a non-empty api_key; a placeholder suffices because
        # all requests route through the configured base_url.
        api_key = settings.api_key if settings.api_key else "gateway-managed"
        return OpenAIEmbeddingProvider(
            api_key=api_key,
            model=settings.model or "text-embedding-3-small",
            base_url=settings.base_url,
        )
    if settings.provider == "workers_ai":
        return OpenAIEmbeddingProvider(
            api_key=settings.api_key,
            model=settings.model or _WORKERS_AI_DEFAULT_MODEL,
            base_url=workers_ai_base_url(settings.account_id, settings.api_key),
            workers_ai=True,
        )
    raise EmbeddingConfigurationError(
        f"Unsupported EMBEDDING_PROVIDER: {settings.provider!r} "
        "(supported providers: deterministic, openai, workers_ai)"
    )


class DeterministicEmbeddingProvider:
    """Local, deterministic embedding provider for development and tests.

    Produces a fixed-dimension vector from word hashing: text is
    lowercased, split into alphanumeric words, each word is hashed
    (``zlib.crc32``, stable across processes) into a bucket, and the
    resulting histogram is L2-normalized.

    Properties:

    - identical inputs always produce identical vectors
    - texts sharing words produce similar (cosine) vectors
    - unrelated texts produce near-orthogonal vectors

    This is NOT a semantic model and is never a production provider.
    """

    model_name = "deterministic"

    def __init__(self, dimensions: int = EMBEDDING_DIMENSIONS):
        if dimensions < 1:
            raise ValueError("dimensions must be a positive integer")
        self._dimensions = dimensions

    def embed(self, text: str) -> List[float]:
        """Return the deterministic embedding vector for ``text``."""
        vector = [0.0] * self._dimensions
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            bucket = zlib.crc32(word.encode("utf-8")) % self._dimensions
            vector[bucket] += 1.0
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0.0:
            return vector
        return [value / norm for value in vector]

    def embed_many(self, texts: List[str]) -> List[List[float]]:
        """Return the deterministic embedding vectors for ``texts``."""
        return [self.embed(text) for text in texts]


class OpenAIEmbeddingProvider:
    """Production OpenAI embedding provider (ADR-007).

    Uses the OpenAI ``text-embedding-3-small`` model (or a configurable
    model) routed through the project's configured gateway
    (OmniRoute/OpenRouter) or directly to OpenAI.

    The provider validates output dimension against the expected
    ``EMBEDDING_DIMENSIONS`` and translates provider-specific errors into
    ``EmbeddingError`` so the application abstraction is not coupled to
    the OpenAI SDK.

    ADR-007 V1: no automatic retry/backoff. Transient errors surface as
    ``EmbeddingError`` in logs.

    With ``workers_ai`` the same client talks to Cloudflare, which is not
    sent ``dimensions``: bge-m3 always returns 1024.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "text-embedding-3-small",
        dimensions: int = EMBEDDING_DIMENSIONS,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        workers_ai: bool = False,
    ):
        if not api_key:
            raise ValueError("api_key is required")
        if dimensions < 1:
            raise ValueError("dimensions must be a positive integer")
        self._model = model
        self.model_name = model
        self._dimensions = dimensions
        self._timeout = timeout
        # The SDK asks for base64 by default, which Workers AI is not documented to return.
        self._request_extra = (
            {"encoding_format": "float"} if workers_ai else {"dimensions": dimensions}
        )
        self._batch_size = _WORKERS_AI_BATCH if workers_ai else 2048

        try:
            from openai import OpenAI
        except ImportError as exc:
            raise EmbeddingConfigurationError(
                "openai package is required for the openai embedding provider; "
                "install it with: pip install openai"
            ) from exc

        client_kwargs = {"api_key": api_key, "timeout": timeout}
        if base_url:
            client_kwargs["base_url"] = base_url
        if workers_ai:
            # The SDK would retry a 429 even when the daily allowance is spent.
            client_kwargs["max_retries"] = 0
        self._client = OpenAI(**client_kwargs)

    def _validate_vector(self, vector: List[float]) -> None:
        """Validate a returned vector against the expected dimension."""
        if len(vector) != self._dimensions:
            raise EmbeddingError(
                f"Embedding provider returned {len(vector)} dimensions; expected {self._dimensions}"
            )

    def _create(self, inputs):
        try:
            return self._client.embeddings.create(
                model=self._model, input=inputs, **self._request_extra
            )
        except Exception as exc:
            if getattr(exc, "status_code", None) == 429:
                quota = quota_error(exc.response)
                if quota is not None:
                    raise quota from exc
            raise EmbeddingError(f"OpenAI embedding request failed: {type(exc).__name__}") from exc

    def embed(self, text: str) -> List[float]:
        """Return the OpenAI embedding vector for ``text``."""
        response = self._create(text)

        if not response.data:
            raise EmbeddingError("OpenAI embedding response contained no data")

        vector = response.data[0].embedding
        self._validate_vector(vector)
        return vector

    def embed_many(self, texts: List[str]) -> List[List[float]]:
        """Return the OpenAI embedding vectors for ``texts`` (in order)."""
        vectors: List[List[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            response = self._create(batch)

            if not response.data:
                raise EmbeddingError("OpenAI embedding response contained no data")

            if len(response.data) != len(batch):
                raise EmbeddingError(
                    f"OpenAI returned {len(response.data)} embeddings for {len(batch)} inputs"
                )

            vectors.extend(item.embedding for item in response.data)

        for vector in vectors:
            self._validate_vector(vector)
        return vectors
