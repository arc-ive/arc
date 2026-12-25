"""Check Workers AI for real. Skipped without credentials; spends a few neurons.

CLOUDFLARE_ACCOUNT_ID=... CLOUDFLARE_AI_TOKEN=... pytest tests/test_workers_ai_live.py -v -s
"""

import os

import pytest

from arc.services.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingSettings,
    build_embedding_provider,
)
from arc.services.llm import LlmSettings, build_llm_provider

ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID")
TOKEN = os.getenv("CLOUDFLARE_AI_TOKEN")

pytestmark = pytest.mark.skipif(not (ACCOUNT and TOKEN), reason="no Cloudflare credentials")


def test_chat_answers_and_reports_usage():
    model = os.getenv("LLM_MODEL") or "@cf/zai-org/glm-4.7-flash"
    provider = build_llm_provider(
        LlmSettings(provider="workers_ai", model=model, api_key=TOKEN, account_id=ACCOUNT)
    )
    answer = provider.complete("Reply with the single word: ready")
    usage = provider.last_usage
    print(f"\nanswer={answer!r} usage={usage}")
    assert answer.strip()
    assert usage.input_tokens and usage.output_tokens


def test_embeddings_have_the_stored_dimension():
    provider = build_embedding_provider(
        EmbeddingSettings(provider="workers_ai", api_key=TOKEN, account_id=ACCOUNT)
    )
    vectors = provider.embed_many(["annual leave", "server outage"])
    assert [len(vector) for vector in vectors] == [EMBEDDING_DIMENSIONS] * 2
    assert len(provider.embed("annual leave")) == EMBEDDING_DIMENSIONS
