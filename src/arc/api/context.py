from typing import Any, Dict

from arc.services.agent import AgentExecutionService
from arc.services.connector_credentials import (
    ConnectorCredentialService,
)
from arc.services.connector_sync import ConnectorSyncService
from arc.services.connectors import ConnectorService
from arc.services.domain import (
    MembershipService,
    TenantContextService,
    TenantService,
    UserService,
)
from arc.services.intelligence import UnifiedIntelligenceService
from arc.services.jobs import JobService
from arc.services.knowledge import KnowledgeService
from arc.services.retrieval import RetrievalService
from arc.services.skill_execution import SkillExecutionService
from arc.services.skill_extraction import SkillExtractionService
from arc.services.skills import SkillService
from arc.services.tools import (
    ToolExecutionService,
)
from arc.services.webhook_ingestion import (
    WebhookIngestionService,
)
from arc.services.webhook_pipeline import (
    WebhookPipelineService,
)


class ServiceRegistry:
    """Registry for accessing domain services."""

    def __init__(self):
        self._services = {}

    def register(self, name: str, service):
        """Register a service."""
        self._services[name] = service

    def get(self, name: str):
        """Get a service by name."""
        return self._services[name]

    def get_optional(self, name: str, default=None):
        """Get a service that may legitimately not be registered.

        Separate from ``get`` on purpose: a missing REQUIRED service is a
        wiring bug and should raise, while an optional one (OCR, which is
        off unless configured) has a meaningful absent state.
        """
        return self._services.get(name, default)


class ApplicationContext:
    """Application context for service access."""

    def __init__(self):
        self.services = ServiceRegistry()

    def register_services(self, services: Dict[str, Any]):
        """Register domain services."""
        for name, service in services.items():
            self.services.register(name, service)

    @property
    def tenant_service(self) -> TenantService:
        return self.services.get("tenant_service")

    @property
    def user_service(self) -> UserService:
        return self.services.get("user_service")

    @property
    def membership_service(self) -> MembershipService:
        return self.services.get("membership_service")

    @property
    def tenant_context_service(self) -> TenantContextService:
        return self.services.get("tenant_context_service")

    @property
    def connector_service(self) -> ConnectorService:
        return self.services.get("connector_service")

    @property
    def connector_sync_service(self) -> ConnectorSyncService:
        return self.services.get("connector_sync_service")

    @property
    def connector_credential_service(self) -> ConnectorCredentialService:
        return self.services.get("connector_credential_service")

    @property
    def job_service(self) -> JobService:
        return self.services.get("job_service")

    @property
    def knowledge_service(self) -> KnowledgeService:
        return self.services.get("knowledge_service")

    @property
    def ocr_provider(self):
        """The configured OCR provider, or None when OCR is off (ADR-014)."""
        return self.services.get_optional("ocr_provider")

    @property
    def retrieval_service(self) -> RetrievalService:
        return self.services.get("retrieval_service")

    @property
    def intelligence_service(self) -> UnifiedIntelligenceService:
        return self.services.get("intelligence_service")

    @property
    def skill_service(self) -> SkillService:
        return self.services.get("skill_service")

    @property
    def skill_execution_service(self) -> SkillExecutionService:
        return self.services.get("skill_execution_service")

    @property
    def skill_extraction_service(self) -> SkillExtractionService:
        return self.services.get("skill_extraction_service")

    @property
    def agent_service(self) -> AgentExecutionService:
        return self.services.get("agent_service")

    @property
    def tool_service(self) -> ToolExecutionService:
        return self.services.get("tool_service")

    @property
    def webhook_ingestion_service(self) -> WebhookIngestionService:
        return self.services.get("webhook_ingestion_service")

    @property
    def webhook_pipeline_service(self) -> WebhookPipelineService:
        return self.services.get("webhook_pipeline_service")

    @property
    def observability_service(self):
        return self.services.get("observability_service")

    @property
    def human_approval_service(self):
        return self.services.get("human_approval_service")

    @property
    def capability_service(self):
        return self.services.get("capability_service")


# Global application context
app_context = ApplicationContext()
