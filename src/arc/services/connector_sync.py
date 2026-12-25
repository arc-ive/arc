"""Connector synchronization service (Person C connector slice).

Sync follows the ADR-001 ingestion boundary (Option A):

    Connector (GitHub/Slack/Linear)
        -> provider adapter (validated, typed records)
        -> Company Brain ingestion (KnowledgeService + PII Guard boundary)
        -> tenant-scoped sync audit record

This PR establishes provider integration and synchronization only. It
does NOT establish the final Company Brain knowledge identity model, RAG
indexing/chunking/embedding/retrieval model, permission-aware retrieval
model, or final knowledge deduplication model. Connector output is
consumed by the existing Company Brain ingestion pipeline (through the
KnowledgeService PII Guard boundary) and is available to the future
ingestion layer as an upstream source.

Sync deduplication is explicitly deferred: connector synchronization may
observe the same provider record multiple times, and final knowledge
deduplication/document identity are owned by the future Company Brain
ingestion layer. This PR does not define a provider-record-id-to-document
identity contract.

The tenant boundary comes exclusively from the trusted ``TenantContext``.
Provider credentials are never returned or logged; every attempt produces
an observable tenant-scoped audit record containing safe metadata only
(tenant, connector, provider, status, item count, generic error kind) and
never raw provider content, PII, or secrets. All failures surface to the
API as a single controlled error type.
"""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

from arc.domain.models import (
    ConnectorProvider,
    ConnectorSyncRecord,
    ConnectorSyncStatus,
    KnowledgeSource,
    TenantContext,
)
from arc.repositories import ConnectorRepository, ConnectorSyncRepository
from arc.services.connector_credentials import ConnectorCredentialService
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTransportError,
    ProviderValidationError,
    build_connector_external_id,
    build_connector_provenance,
)
from arc.services.connector_providers.registry import ProviderRegistry
from arc.services.connector_providers.settings import ConnectorCredentialStore
from arc.services.embeddings import EmbeddingError
from arc.services.knowledge import KnowledgeService
from arc.services.llm import AiQuotaError
from arc.services.pii import PiiGuardError

logger = logging.getLogger("arc.connector_sync")


class ConnectorSyncError(Exception):
    """Controlled failure of a connector synchronization attempt."""

    def __init__(self, message: str, error_kind: str):
        super().__init__(message)
        self.error_kind = error_kind


@dataclass(frozen=True)
class ConnectorSyncItem:
    """Safe metadata of one fetched record (never raw content)."""

    source_id: str
    title: str
    url: Optional[str] = None


@dataclass(frozen=True)
class ConnectorSyncResult:
    """Safe summary of a successful synchronization."""

    connector_id: str
    provider: ConnectorProvider
    items_fetched: int
    items: List[ConnectorSyncItem] = field(default_factory=list)


_ERROR_KINDS = {
    ProviderValidationError: "invalid_target",
    ProviderAuthError: "auth_failed",
    ProviderRateLimitError: "rate_limited",
    ProviderTransportError: "transport_error",
    ProviderResponseError: "invalid_provider_response",
}

_INGEST_ERRORS = (
    (PiiGuardError, "pii_guard_failed", "Connector content failed the PII guard"),
    (EmbeddingError, "embedding_failed", "Connector content could not be indexed"),
    (AiQuotaError, "ai_limit_reached", "The AI usage limit is used up. Sync again later"),
    (ValueError, "invalid_record", "Connector synchronization failed"),
    (Exception, "ingestion_failed", "Connector synchronization failed"),
)


class ConnectorSyncService:
    """Controlled connector synchronization (ADR-002)."""

    def __init__(
        self,
        connector_repo: ConnectorRepository,
        sync_repo: ConnectorSyncRepository,
        registry: ProviderRegistry,
        credential_store: ConnectorCredentialStore,
        knowledge_service: KnowledgeService,
        connector_credential_service: Optional[ConnectorCredentialService] = None,
        capability_service=None,
    ):
        self.connector_repo = connector_repo
        self.sync_repo = sync_repo
        self.registry = registry
        self.credential_store = credential_store
        self.knowledge_service = knowledge_service
        self._credential_service = connector_credential_service
        self.capability_service = capability_service

    async def status(self, context: TenantContext, connector_ids: List[str]) -> dict:
        return await self.sync_repo.status_by_connector(context.tenant_id, connector_ids)

    async def find(self, context: TenantContext, connector_id: str):
        """Return the connector if this tenant may sync it, without contacting anyone."""
        # Platform capability gate: connector_sync must be enabled for
        # this tenant. Checked early to fail fast before any DB access.
        if self.capability_service is not None:
            if not await self.capability_service.is_enabled(context.tenant_id, "connector_sync"):
                raise ConnectorSyncError(
                    "Connector sync is not enabled for this tenant", "capability_disabled"
                )

        return await self.connector_repo.get_by_id(connector_id, context.tenant_id)

    async def sync(self, context: TenantContext, connector_id: str) -> ConnectorSyncResult:
        """Synchronize one tenant-owned connector.

        Flow: tenant-scoped connector lookup -> adapter selection ->
        credential resolution -> provider fetch -> validated records ->
        Company Brain ingestion (PII boundary) -> success audit record.
        Any controlled failure produces a failed audit record and raises
        ``ConnectorSyncError``; ``NotFoundError`` from the connector lookup
        propagates unchanged so the API can return a safe 404.
        """
        config = await self.find(context, connector_id)

        adapter = self.registry.get(config.provider)
        if adapter is None:
            await self._record_failure(context, config, "unsupported_provider")
            raise ConnectorSyncError("Connector provider is not supported", "unsupported_provider")

        # Credential resolution: DB credential takes precedence over ENV.
        # DB credentials (V2-ADR-015) are encrypted at rest and decrypted
        # narrowly for this execution only. ENV fallback remains available
        # for development.
        token = None
        if self._credential_service is not None:
            try:
                token = await self._credential_service.resolve_credential(
                    context.tenant_id, config.provider
                )
            except Exception as exc:
                # Infrastructure failure, not a missing credential: audit it
                # distinctly so it is never mistaken for "not configured".
                await self._record_failure(context, config, "credential_resolution_failed")
                raise ConnectorSyncError(
                    "Connector credential resolution failed", "credential_resolution_failed"
                ) from exc
        if token is None:
            token = self.credential_store.get(context.tenant_id, config.provider)
        if token is None:
            await self._record_failure(context, config, "missing_credential")
            raise ConnectorSyncError(
                "Connector credentials are not configured", "missing_credential"
            )

        credential = ProviderCredential(provider=config.provider, token=token)
        try:
            result = await adapter.fetch(credential, config.target)
        except ProviderError as exc:
            error_kind = _ERROR_KINDS.get(type(exc), "provider_error")
            await self._record_failure(context, config, error_kind)
            raise ConnectorSyncError("Connector synchronization failed", error_kind) from exc

        first_error: Optional[Exception] = None
        for record in result.records:
            try:
                await self._ingest_record(context, config, record)
            except Exception as exc:
                # One bad record must not lose the others. Type only: messages may quote content.
                logger.warning(
                    "connector_record_failed connector=%s error=%s", config.id, type(exc).__name__
                )
                first_error = first_error or exc
        if first_error is not None:
            error_kind, message = next(
                (kind, text)
                for error_type, kind, text in _INGEST_ERRORS
                if isinstance(first_error, error_type)
            )
            await self._record_failure(context, config, error_kind)
            raise ConnectorSyncError(message, error_kind) from first_error

        await self._record_success(context, config, len(result.records))
        return ConnectorSyncResult(
            connector_id=config.id,
            provider=config.provider,
            items_fetched=len(result.records),
            items=[
                ConnectorSyncItem(source_id=record.source_id, title=record.title, url=record.url)
                for record in result.records
            ],
        )

    async def _ingest_record(self, context: TenantContext, config, record) -> None:
        await self.knowledge_service.ingest_document(
            context,
            source=KnowledgeSource.INTERNAL_KNOWLEDGE,
            # Source metadata contract (Issue #326): grammar helpers
            # pin the frozen `connector:{provider}:{source_id}` /
            # `{provider}:{source_id}` shapes. Byte-stable by test;
            # never enrich here (provenance is write-once, the
            # external_id is ADR-003 identity).
            provenance=build_connector_provenance(config.provider, record.source_id),
            content=record.content,
            # ADR-003 logical identity: repeated syncs of one source
            # record resolve to ONE tenant-scoped document instead of
            # duplicating it. The provider prefix keeps identities of
            # different providers distinct within a tenant.
            external_id=build_connector_external_id(config.provider, record.source_id),
        )
        if record.legacy_source_id:
            # Only after the replacement exists, so a failed ingest never hides the old copy.
            await self.knowledge_service.archive_superseded(
                context,
                source=KnowledgeSource.INTERNAL_KNOWLEDGE,
                provenance=build_connector_provenance(config.provider, record.legacy_source_id),
                external_id=build_connector_external_id(config.provider, record.legacy_source_id),
            )

    async def _record_success(
        self,
        context: TenantContext,
        config,
        items_fetched: int,
    ) -> None:
        await self.sync_repo.create_record(
            ConnectorSyncRecord(
                id=str(uuid.uuid4()),
                tenant_id=context.tenant_id,
                connector_id=config.id,
                provider=config.provider,
                status=ConnectorSyncStatus.SUCCESS,
                items_fetched=items_fetched,
                created_at=datetime.now(timezone.utc),
            )
        )

    async def _record_failure(
        self,
        context: TenantContext,
        config,
        error_kind: str,
    ) -> None:
        await self.sync_repo.create_record(
            ConnectorSyncRecord(
                id=str(uuid.uuid4()),
                tenant_id=context.tenant_id,
                connector_id=config.id,
                provider=config.provider,
                status=ConnectorSyncStatus.FAILED,
                error_kind=error_kind,
                created_at=datetime.now(timezone.utc),
            )
        )
