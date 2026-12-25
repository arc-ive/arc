"""One regression test per audited ingestion, retrieval, connector and webhook defect."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from random import Random
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from arc.api.routes import webhooks as webhook_routes
from arc.db.connection import ArcDatabase, NotFoundError
from arc.domain.models import (
    LLM_CALL_TYPES,
    ConnectorConfig,
    ConnectorProvider,
    ConnectorStatus,
    ConnectorSyncStatus,
    KnowledgeDocument,
    KnowledgeSource,
    KnowledgeStatus,
    SkillExecutionStatus,
    Tenant,
    TenantContext,
    UserRole,
    WebhookEvent,
    WebhookEventStatus,
)
from arc.repositories.connector_sync import PostgreSQLConnectorSyncRepository
from arc.repositories.connectors import PostgreSQLConnectorRepository
from arc.repositories.knowledge import PostgreSQLKnowledgeRepository
from arc.repositories.retrieval import PostgreSQLKnowledgeChunkRepository
from arc.repositories.tenancy import PostgreSQLTenantRepository
from arc.repositories.webhook_events import PostgreSQLWebhookEventRepository
from arc.services import job_handlers, llm_pricing
from arc.services.connector_providers.base import ProviderCredential
from arc.services.connector_providers.github import GitHubProviderAdapter
from arc.services.connector_providers.linear import LinearProviderAdapter
from arc.services.connector_providers.registry import ProviderRegistry
from arc.services.connector_providers.settings import ConnectorCredentialStore
from arc.services.connector_providers.slack import SlackProviderAdapter
from arc.services.connector_sync import ConnectorSyncError, ConnectorSyncService
from arc.services.document_extraction import EmptyExtractionError
from arc.services.embeddings import DeterministicEmbeddingProvider, EmbeddingError
from arc.services.jobs import DoNotRetry
from arc.services.knowledge import KnowledgeService
from arc.services.retrieval import RetrievalService
from arc.services.webhook_config import WebhookEndpointStore
from arc.services.webhook_pipeline import (
    WebhookPipelineService,
    WebhookProcessingError,
    _process_retryable_for_tenant,
)


def _unique(prefix: str) -> str:
    return f"ir-{prefix}-{uuid.uuid4().hex[:10]}"


class _Guard:
    def sanitize(self, text: str):
        return SimpleNamespace(sanitized_text=text)


class _OtherModel(DeterministicEmbeddingProvider):
    model_name = "another-model"


@pytest.fixture
async def tenant(db):
    repo = PostgreSQLTenantRepository(db)
    created = await repo.create(Tenant(id=_unique("tenant"), name="Regression Tenant"))
    yield created
    await repo.delete(created.id)


def _context(tenant_id: str) -> TenantContext:
    return TenantContext(
        tenant_id=tenant_id, tenant_name="Acme", user_id="user-1", role=UserRole.OWNER
    )


def _knowledge(db, provider=None) -> KnowledgeService:
    return KnowledgeService(
        PostgreSQLKnowledgeRepository(db),
        pii_guard=_Guard(),
        indexer=RetrievalService(
            PostgreSQLKnowledgeChunkRepository(db),
            embedding_provider=provider or DeterministicEmbeddingProvider(),
        ),
    )


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _sync_setup(db, tenant_id, handler, target="acme/one", knowledge=None):
    connectors = PostgreSQLConnectorRepository(db)
    connector = await connectors.create(
        ConnectorConfig(
            id=_unique("connector"),
            tenant_id=tenant_id,
            provider=ConnectorProvider.GITHUB,
            name=_unique("name"),
            target=target,
            status=ConnectorStatus.ACTIVE,
        )
    )
    service = ConnectorSyncService(
        connector_repo=connectors,
        sync_repo=PostgreSQLConnectorSyncRepository(db),
        registry=ProviderRegistry(
            {ConnectorProvider.GITHUB: GitHubProviderAdapter(_mock_client(handler))}
        ),
        credential_store=ConnectorCredentialStore(
            raw=json.dumps({tenant_id: {"github": "dev-token"}})
        ),
        knowledge_service=knowledge or _knowledge(db),
    )
    return service, connector


def _issues(*numbers):
    def handler(request):
        repo = request.url.path.split("/repos/")[1].rsplit("/issues", 1)[0]
        return httpx.Response(
            200,
            json=[{"number": n, "title": f"{repo} {n}", "body": "body"} for n in numbers],
        )

    return handler


async def test_github_issues_of_two_repositories_stay_separate(db, tenant):
    context = _context(tenant.id)
    knowledge = _knowledge(db)
    # A row synced under the old repository-less identity.
    legacy = await knowledge.ingest_document(
        context,
        source=KnowledgeSource.INTERNAL_KNOWLEDGE,
        provenance="connector:github:github-issue-1",
        content="Issue #1: whichever repository synced last",
        external_id="github:github-issue-1",
    )
    for target in ("acme/one", "Acme/Two"):
        service, connector = await _sync_setup(db, tenant.id, _issues(1), target, knowledge)
        await service.sync(context, connector.id)

    repo = PostgreSQLKnowledgeRepository(db)
    active = await repo.list_for_tenant(tenant.id)
    assert {doc.external_id for doc in active} == {
        "github:github-issue-acme/one#1",
        "github:github-issue-acme/two#1",
    }
    archived = await repo.get_by_id(legacy.id, tenant.id)
    assert archived.status is KnowledgeStatus.ARCHIVED


async def test_slack_underscore_channel_on_second_page_with_image_only_message():
    def handler(request):
        if request.url.path.endswith("conversations.list"):
            if "cursor" not in request.url.params:
                return httpx.Response(
                    200,
                    json={"ok": True, "channels": [], "response_metadata": {"next_cursor": "p2"}},
                )
            return httpx.Response(
                200, json={"ok": True, "channels": [{"name": "eng_ops", "id": "C1"}]}
            )
        return httpx.Response(
            200,
            json={"ok": True, "messages": [{"ts": "1", "text": ""}, {"ts": "2", "text": "hi"}]},
        )

    result = await SlackProviderAdapter(_mock_client(handler)).fetch(
        ProviderCredential(ConnectorProvider.SLACK, "t"), "eng_ops"
    )
    assert [record.source_id for record in result.records] == ["slack-eng_ops-2"]


async def test_linear_fetch_filters_issues_by_team_key():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        node = {"identifier": "ENG-1", "title": "t"}
        return httpx.Response(200, json={"data": {"issues": {"nodes": [node]}}})

    result = await LinearProviderAdapter(_mock_client(handler)).fetch(
        ProviderCredential(ConnectorProvider.LINEAR, "t"), "ENG"
    )
    assert "filter: { team: { key: { eqIgnoreCase: $teamKey } } }" in seen["query"]
    assert "team(key" not in seen["query"]
    assert [record.source_id for record in result.records] == ["linear-ENG-1"]


async def test_sync_failures_are_audited_and_keep_the_good_records(db, tenant):
    class Flaky(DeterministicEmbeddingProvider):
        def embed_many(self, texts):
            if any("acme/one 2" in text for text in texts):
                raise EmbeddingError("provider down")
            return super().embed_many(texts)

    context = _context(tenant.id)
    syncs = PostgreSQLConnectorSyncRepository(db)

    service, connector = await _sync_setup(
        db, tenant.id, _issues(1, 2, 3), knowledge=_knowledge(db, Flaky())
    )
    with pytest.raises(ConnectorSyncError):
        await service.sync(context, connector.id)
    assert len(await PostgreSQLKnowledgeRepository(db).list_for_tenant(tenant.id)) == 2

    service, connector = await _sync_setup(
        db, tenant.id, lambda request: httpx.Response(200, text="<html>maintenance</html>")
    )
    with pytest.raises(ConnectorSyncError):
        await service.sync(context, connector.id)

    records = await syncs.list_for_tenant(tenant.id)
    assert {r.error_kind for r in records} == {"embedding_failed", "invalid_provider_response"}
    assert all(r.status is ConnectorSyncStatus.FAILED for r in records)


async def test_update_saves_content_and_metadata_without_losing_concurrent_edits(db, tenant):
    context = _context(tenant.id)
    service = _knowledge(db)
    repo = service.knowledge_repo
    document = await service.ingest_document(
        context, source=KnowledgeSource.POLICY, provenance="old", content="v1"
    )

    write = repo.update_document_with_chunks

    async def write_after_a_competitor(*args, **kwargs):
        repo.update_document_with_chunks = write
        # Another request commits a status change between our read and our write.
        await service.update_document(context, document.id, status=KnowledgeStatus.ARCHIVED)
        return await write(*args, **kwargs)

    repo.update_document_with_chunks = write_after_a_competitor
    await service.update_document(context, document.id, content="v2", provenance="new")

    stored = await repo.get_by_id(document.id, tenant.id)
    assert (stored.content, stored.provenance, stored.version) == ("v2", "new", 2)
    assert stored.status is KnowledgeStatus.ARCHIVED


async def test_changing_the_embedding_model_hides_old_vectors_until_reingested(db, tenant):
    context = _context(tenant.id)
    identity = dict(
        source=KnowledgeSource.POLICY, provenance="p", content="remote work", external_id="m-1"
    )
    first = await _knowledge(db).ingest_document(context, **identity)

    switched = _knowledge(db, _OtherModel())
    assert await switched.indexer.search(context, "remote work") == []

    again = await switched.ingest_document(context, **identity)
    assert (again.id, again.version) == (first.id, 1)
    assert len(await switched.indexer.search(context, "remote work")) == 1

    # Rows from before the model was recorded are labelled with the configured one.
    async with db._connection_pool.acquire() as conn:
        await conn.execute(
            "UPDATE knowledge_chunks SET embedding_model = NULL WHERE tenant_id = $1", tenant.id
        )
        await PostgreSQLKnowledgeChunkRepository(db).label_unlabelled_chunks("deterministic")
        models = await conn.fetch(
            "SELECT embedding_model FROM knowledge_chunks WHERE tenant_id = $1", tenant.id
        )
    assert [row["embedding_model"] for row in models] == ["deterministic"]


async def test_small_tenant_still_gets_results_behind_many_foreign_chunks(db, tenant):
    tenants = PostgreSQLTenantRepository(db)
    crowd = await tenants.create(Tenant(id=_unique("crowd"), name="Crowd"))

    # Spread-out random vectors keep the HNSW graph well connected, so the scan is predictable.
    random = Random(7)

    def vector(weights):
        values = [*weights, *(random.uniform(-0.3, 0.3) for _ in range(32))]
        return "[" + ",".join(map(str, values + [0.0] * (1536 - len(values)))) + "]"

    async with db._connection_pool.acquire() as conn:
        for owner, weights, count in ((crowd.id, (1, 0), 300), (tenant.id, (0.2, 1), 3)):
            await PostgreSQLKnowledgeRepository(db).create(
                KnowledgeDocument(
                    id=f"doc-{owner}",
                    tenant_id=owner,
                    source=KnowledgeSource.POLICY,
                    provenance="p",
                    version=1,
                    status=KnowledgeStatus.ACTIVE,
                    content="c",
                )
            )
            await conn.executemany(
                "INSERT INTO knowledge_chunks (id, document_id, tenant_id, content, sequence,"
                " embedding) VALUES ($1, $2, $3, 'c', $4, $5::vector)",
                [(f"{owner}-{i}", f"doc-{owner}", owner, i, vector(weights)) for i in range(count)],
            )
        # Force the HNSW path, and start from the pre-1.0 pgvector default of no iteration.
        database = await conn.fetchval("SELECT current_database()")
        settings = ("enable_seqscan", "enable_bitmapscan", "enable_sort", "hnsw.iterative_scan")
        for name in settings:
            await conn.execute(f'ALTER DATABASE "{database}" SET {name} = off')
    fresh = ArcDatabase(db.database_url)
    try:
        await fresh.connect()
        query = [1.0] + [0.0] * 1535
        matches = await PostgreSQLKnowledgeChunkRepository(fresh).search(tenant.id, query, 3)
        assert len(matches) == 3
    finally:
        await fresh.disconnect()
        async with db._connection_pool.acquire() as conn:
            for name in settings:
                await conn.execute(f'ALTER DATABASE "{database}" RESET {name}')
        await tenants.delete(crowd.id)


async def test_orphaned_events_are_swept_and_dead_letters_can_be_replayed(db, tenant):
    events = PostgreSQLWebhookEventRepository(db)
    skills = AsyncMock()
    skills.execute.return_value = SimpleNamespace(
        status=SkillExecutionStatus.FAILED, error_kind="tool_denied"
    )
    action = {"type": "skill", "skill_id": "s", "tool_calls": [{"tool_name": "t"}]}
    endpoint = {"tenant_id": tenant.id, "secret": "s" * 32, "action": action}
    pipeline = WebhookPipelineService(
        webhook_repository=events,
        endpoint_store=WebhookEndpointStore(raw=json.dumps({"hook": endpoint})),
        tenant_repository=PostgreSQLTenantRepository(db),
        skill_execution_service=skills,
        pii_guard=_Guard(),
    )
    # Stored an hour ago and never claimed: the process died after the insert.
    await events.create(
        WebhookEvent(
            id=_unique("event"),
            tenant_id=tenant.id,
            endpoint_id="hook",
            event_id="orphan",
            event_type="push",
            payload_size_bytes=1,
            created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
    )

    await _process_retryable_for_tenant(pipeline, tenant.id, 600)
    stored = await events.get_by_event_id("orphan", tenant.id)
    assert (stored.status, stored.retry_count) == (WebhookEventStatus.DEAD_LETTER, 0)

    # Automatic paths never replay.
    with pytest.raises(NotFoundError):
        await pipeline.process(tenant.id, "orphan")

    # A replay of an old event counts as freshly claimed, not as stuck.
    assert await events.claim_dead_letter("orphan", tenant.id) is not None
    assert await events.sweep_stuck_processing(tenant.id, 600) == []
    await events.mark_dead_letter("orphan", tenant.id, "tool_denied")

    with pytest.raises(HTTPException):
        await webhook_routes.process_webhook_event(
            tenant.id, "orphan", _context(tenant.id), pipeline
        )
    with pytest.raises(WebhookProcessingError):
        await pipeline.process(tenant.id, "orphan", replay_dead_letter=True)
    skills.execute.return_value = SimpleNamespace(
        status=SkillExecutionStatus.SUCCEEDED, error_kind=None
    )
    result = await webhook_routes.process_webhook_event(
        tenant.id, "orphan", _context(tenant.id), pipeline
    )
    assert result["status"] == "processed"


@pytest.mark.parametrize(
    "raw",
    [
        "[1]",
        '{"p/m": 5}',
        '{"p/m": {"input_cost_per_1k_tokens": "x", "output_cost_per_1k_tokens": "1"}}',
        '{"p/m": {"input_cost_per_1k_tokens": "NaN", "output_cost_per_1k_tokens": "1"}}',
        '{"p/m": {"input_cost_per_1k_tokens": "1e40", "output_cost_per_1k_tokens": "1"}}',
    ],
)
def test_bad_pricing_never_fails_a_request(monkeypatch, raw):
    monkeypatch.setenv("LLM_PRICING_JSON", raw)
    llm_pricing.reset_pricing_cache()
    usage = SimpleNamespace(
        provider="p", model="m", input_tokens=1, output_tokens=1, total_tokens=2, latency_ms=1
    )
    try:
        record = llm_pricing.build_llm_usage_record(usage, next(iter(LLM_CALL_TYPES)))
        assert record.cost_usd is None
    finally:
        llm_pricing.reset_pricing_cache()


async def test_upload_applies_the_configured_ocr_page_limit(monkeypatch):
    seen = []

    def extract(data, filename, ocr, max_ocr_images):
        seen.append(max_ocr_images)
        raise EmptyExtractionError("nothing")

    monkeypatch.setenv("OCR_MAX_PAGES", "3")
    monkeypatch.setattr(job_handlers, "extract", extract)
    monkeypatch.setattr(job_handlers, "get_authorization_service", MagicMock())
    tenant_contexts = SimpleNamespace(create_tenant_context=AsyncMock(return_value=_context("t")))
    jobs = MagicMock()
    jobs.repository.get_upload = AsyncMock(
        return_value=SimpleNamespace(data=b"x", filename="scan.pdf")
    )
    handle = job_handlers.upload_handler(tenant_contexts, jobs, MagicMock(), lambda: None)

    with pytest.raises(DoNotRetry):
        await handle(SimpleNamespace(id="j", tenant_id="t", created_by="u", payload={}))
    assert seen == [3]
