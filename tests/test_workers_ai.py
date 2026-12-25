"""Workers AI settings, the daily limit, masking of questions and labels, and re-indexing.

The provider replies here are written from Cloudflare's and OpenRouter's documentation,
not recorded from a live account; ``test_workers_ai_live.py`` checks the real ones.
"""

import json
import shutil
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import openai
import pytest

from arc.app import require_production_config
from arc.db.connection import ArcDatabase
from arc.db.migrate import MIGRATIONS, migrate
from arc.domain.models import RetrievalMethod, TenantContext, UserRole
from arc.main import ai_quota_handler
from arc.repositories.retrieval import PostgreSQLKnowledgeChunkRepository
from arc.services.embeddings import (
    EMBEDDING_DIMENSIONS,
    DeterministicEmbeddingProvider,
    EmbeddingConfigurationError,
    build_embedding_provider,
    get_embedding_settings,
)
from arc.services.intelligence import UnifiedIntelligenceService
from arc.services.llm import (
    AiQuotaError,
    LlmConfigurationError,
    LlmUsageReport,
    build_llm_provider,
    get_llm_settings,
)
from arc.services.llm_pricing import build_llm_usage_record
from arc.services.pii import PiiGuardError, PiiGuardService
from arc.services.retrieval import RetrievalService
from tests.conftest import DATABASE_URL

ACCOUNT = "0123456789abcdef0123456789abcdef"
# Workers AI error table, code 3036.
DAILY = {
    "errors": [{"code": 3036, "message": "you have used up your daily free allocation"}],
    "success": False,
}


@pytest.fixture
def workers_env(monkeypatch):
    for name in ("LLM_MODEL", "EMBEDDING_MODEL", "LLM_BASE_URL", "EMBEDDING_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "workers_ai")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "workers_ai")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setenv("CLOUDFLARE_AI_TOKEN", "cf-token")


def _llm(handler):
    provider = build_llm_provider(get_llm_settings())
    provider._client = httpx.Client(transport=httpx.MockTransport(handler))
    provider._base_delay = provider._max_delay = 0
    return provider


class TestSettings:
    def test_production_accepts_workers_ai(self, workers_env, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("CONNECTOR_PROVIDER_MODE", "live")
        monkeypatch.setenv("JWT_SECRET", "x" * 40)
        require_production_config()

    @pytest.mark.parametrize(
        "name,value",
        [
            ("CLOUDFLARE_ACCOUNT_ID", ""),
            ("CLOUDFLARE_ACCOUNT_ID", "../../other"),
            ("CLOUDFLARE_AI_TOKEN", ""),
        ],
    )
    def test_bad_values_stop_the_start(self, workers_env, monkeypatch, name, value):
        monkeypatch.setenv(name, value)
        with pytest.raises(LlmConfigurationError, match=name):
            get_llm_settings()
        with pytest.raises(EmbeddingConfigurationError, match=name):
            get_embedding_settings()

    def test_another_providers_model_name_is_refused(self, workers_env, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "anthropic/claude-3-haiku")
        with pytest.raises(LlmConfigurationError, match="LLM_MODEL"):
            get_llm_settings()


class TestChat:
    def test_request_goes_to_workers_ai_and_usage_costs_nothing(self, workers_env):
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["auth"] = request.headers["authorization"]
            seen["model"] = json.loads(request.content)["model"]
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "hello"}}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                },
            )

        provider = _llm(handler)

        assert provider.complete("hi") == "hello"
        assert seen == {
            "url": f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/v1/chat/completions",
            "auth": "Bearer cf-token",
            "model": "@cf/zai-org/glm-4.7-flash",
        }
        record = build_llm_usage_record(provider.last_usage, call_type="complete")
        assert (record.provider, record.total_tokens, record.cost_usd) == (
            "workers_ai",
            10,
            Decimal(0),
        )

    @pytest.mark.parametrize(
        "reply",
        [
            httpx.Response(429, json=DAILY),
            httpx.Response(
                429, json={"error": {"message": "Rate limit exceeded: free-models-per-day."}}
            ),
        ],
    )
    def test_a_spent_daily_limit_is_not_retried(self, workers_env, reply):
        calls = []
        provider = _llm(lambda request: calls.append(1) or reply)

        with pytest.raises(AiQuotaError) as caught:
            provider.complete("hi")

        assert len(calls) == 1
        assert str(caught.value).startswith(
            "The daily limit for AI answers is used up. It resets at 00:00 UTC on "
        )

    def test_busy_model_is_retried_and_is_not_a_limit(self, workers_env):
        replies = [
            httpx.Response(
                429, json={"errors": [{"code": 3040, "message": "Capacity temporarily exceeded"}]}
            ),
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
        ]
        assert _llm(lambda request: replies.pop(0)).complete("hi") == "ok"


class TestEmbeddings:
    def test_batches_without_the_dimensions_parameter(self, workers_env):
        client = MagicMock()
        client.embeddings.create.side_effect = lambda **kwargs: SimpleNamespace(
            data=[SimpleNamespace(embedding=[0.0] * EMBEDDING_DIMENSIONS) for _ in kwargs["input"]]
        )
        with patch("openai.OpenAI", return_value=client) as constructor:
            provider = build_embedding_provider(get_embedding_settings())
            assert len(provider.embed_many(["text"] * 150)) == 150

        assert constructor.call_args.kwargs["base_url"].endswith(f"/accounts/{ACCOUNT}/ai/v1")
        assert constructor.call_args.kwargs["max_retries"] == 0
        calls = client.embeddings.create.call_args_list
        assert [len(call.kwargs["input"]) for call in calls] == [100, 50]
        assert all("dimensions" not in call.kwargs for call in calls)
        assert provider.model_name == "@cf/baai/bge-m3"

    def test_spent_daily_limit(self, workers_env):
        response = httpx.Response(429, json=DAILY, request=httpx.Request("POST", "https://x"))
        client = MagicMock()
        client.embeddings.create.side_effect = openai.RateLimitError(
            "limit", response=response, body=None
        )
        with patch("openai.OpenAI", return_value=client):
            provider = build_embedding_provider(get_embedding_settings())
            with pytest.raises(AiQuotaError, match="daily limit"):
                provider.embed("text")


async def test_limit_reaches_the_caller_as_429_with_retry_after():
    error = AiQuotaError(datetime.now(timezone.utc).replace(year=2999), daily=True)
    response = await ai_quota_handler(None, error)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0
    assert "daily limit" in json.loads(response.body)["detail"]


QUESTION = "What access does jane.doe@example.com have?"


class _Recorder:
    """Stands in for the model and the embedder and keeps what it was sent."""

    def __init__(self):
        self.seen = []

    def complete(self, prompt):
        self.seen.append(prompt)
        return "answer [1]"

    def embed(self, text):
        self.seen.append(text)
        return [0.0] * EMBEDDING_DIMENSIONS


def _context():
    return TenantContext(tenant_id="t1", tenant_name="T", user_id="u1", role=UserRole.OWNER)


async def test_question_is_masked_for_the_models_and_returned_as_typed():
    recorder = _Recorder()

    class Retrieval:
        async def approved_search(self, context, query, **kwargs):
            recorder.seen.append(query)
            item = SimpleNamespace(
                content="policy", citation_reference="d#c0", document_id="d", provenance="Policy"
            )
            return SimpleNamespace(
                items=[item],
                request_id="r",
                retrieval_method=RetrievalMethod.HYBRID_RRF,
                query=query,
            )

    service = UnifiedIntelligenceService(Retrieval(), llm_provider=recorder)
    answer = await service.answer_query(_context(), QUESTION)

    assert answer.query == QUESTION
    assert len(recorder.seen) == 2
    assert all("jane.doe" not in text for text in recorder.seen)
    assert "<EMAIL_ADDRESS>" in recorder.seen[1]


async def test_search_embeds_the_masked_question():
    recorder = _Recorder()

    class Chunks:
        async def search(self, *args, **kwargs):
            return []

    service = RetrievalService(Chunks(), embedding_provider=recorder)
    await service.search(_context(), QUESTION)

    assert recorder.seen == ["What access does <EMAIL_ADDRESS> have?"]


async def test_a_failing_guard_stops_the_question():
    class Broken:
        def sanitize(self, text):
            raise PiiGuardError("PII analysis failed")

    recorder = _Recorder()
    service = RetrievalService(MagicMock(), embedding_provider=recorder, pii_guard=Broken())
    with pytest.raises(PiiGuardError):
        await service.search(_context(), QUESTION)
    assert recorder.seen == []


@pytest.mark.parametrize(
    "label", ["E2E Smoke Skill", "Offboarding Checklist", "Grant Temporary Access"]
)
def test_a_label_is_not_mistaken_for_a_name(label):
    assert PiiGuardService().sanitize_label(label).sanitized_text == label


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Escalate to John Smith", "<PERSON>"),
        ("Maria Garcia Onboarding", "<PERSON>"),
        ("Mail jane.doe@example.com weekly", "<EMAIL_ADDRESS>"),
        ("Call +1 415 555 0132 for outages", "<PHONE_NUMBER>"),
        ("Verify SSN 123-45-6789", "<US_SSN>"),
    ],
)
def test_names_and_ids_in_a_label_are_still_masked(label, expected):
    assert expected in PiiGuardService().sanitize_label(label).sanitized_text


async def test_documents_stay_searchable_across_the_dimension_migration(tmp_path):
    """Apply 0005 to a database holding a 1536 chunk, then start-up re-indexing."""
    parts = urlsplit(DATABASE_URL)
    name = f"arc_reindex_{uuid.uuid4().hex[:8]}_test"
    url = urlunsplit(parts._replace(path=f"/{name}"))
    admin = await asyncpg.connect(urlunsplit(parts._replace(path="/postgres")))
    await admin.execute(f'CREATE DATABASE "{name}"')
    db = ArcDatabase(url)
    try:
        for path in MIGRATIONS.glob("*.sql"):
            if not path.name.startswith("0005"):
                shutil.copy(path, tmp_path)
        conn = await asyncpg.connect(url)
        try:
            await migrate(conn, tmp_path)
            await conn.execute("INSERT INTO tenants (id, name) VALUES ('t1', 'T')")
            await conn.execute(
                "INSERT INTO knowledge_documents (id, tenant_id, source, provenance, content) "
                "VALUES ('d1', 't1', 'policy', 'Handbook', 'Annual leave is twenty days')"
            )
            await conn.execute(
                "INSERT INTO knowledge_chunks (id, document_id, tenant_id, content, sequence, "
                "embedding) VALUES ('c1', 'd1', 't1', 'old', 0, $1::vector)",
                "[" + ",".join(["0.1"] * 1536) + "]",
            )
            await migrate(conn)
            assert await conn.fetchval("SELECT count(*) FROM knowledge_chunks") == 0
            assert "hnsw" in await conn.fetchval(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_knowledge_chunks_embedding'"
            )
        finally:
            await conn.close()

        await db.connect()
        service = RetrievalService(
            PostgreSQLKnowledgeChunkRepository(db),
            embedding_provider=DeterministicEmbeddingProvider(),
        )
        await service.rebuild_missing_chunks()
        await service.rebuild_missing_chunks()

        matches = await service.search(_context(), "annual leave")
        assert [(m.document_id, m.sequence) for m in matches] == [("d1", 0)]

        # A change of model replaces the chunks instead of leaving the document unsearchable.
        service.embedding_model = "another-model"
        await service.rebuild_missing_chunks()
        assert [m.document_id for m in await service.search(_context(), "annual leave")] == ["d1"]
    finally:
        await db.disconnect()
        await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        await admin.close()


def test_usage_of_an_unpriced_paid_provider_stays_unknown():
    usage = LlmUsageReport(provider="openrouter", model="m", input_tokens=1, output_tokens=1)
    assert build_llm_usage_record(usage, call_type="complete").cost_usd is None
