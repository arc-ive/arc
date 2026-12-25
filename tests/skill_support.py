"""Skills and a full engine for tests: real services and storage, tools that count their calls."""

import uuid
from types import SimpleNamespace

from pydantic import BaseModel

from arc.domain.models import Tenant, TenantContext, UserRole
from arc.domain.skill_definition import SkillDefinition
from arc.repositories.approvals import PostgreSQLApprovalRequestRepository
from arc.repositories.knowledge import PostgreSQLKnowledgeRepository
from arc.repositories.skill_execution import PostgreSQLSkillExecutionRecordRepository
from arc.repositories.skills import PostgreSQLSkillRepository
from arc.repositories.tools import PostgreSQLToolExecutionRepository
from arc.security.authorization import TOOL_EXECUTE, AuthorizationService
from arc.security.encryption import EncryptionService
from arc.security.models import ApplicationRole, AuthenticatedPrincipal
from arc.services.approvals import HumanApprovalService
from arc.services.pii import PiiGuardConfig, PiiGuardService
from arc.services.skill_execution import SkillExecutionService
from arc.services.skills import SkillService
from arc.services.tools import (
    SERVICE_HEALTH_TOOL,
    ToolAuditPolicy,
    ToolDefinition,
    ToolExecutionPolicy,
    ToolExecutionPolicyMode,
    ToolExecutionService,
    ToolRegistry,
    ToolRiskLevel,
)

#: Finds nothing, so tests about something else do not load the language model.
NO_PII = PiiGuardService(PiiGuardConfig(enabled_categories=set()))


def unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def tool_step(tool="check_service_health", id="act", **changes) -> dict:
    return {"id": id, "kind": "tool", "title": f"Call {tool}", "tool": tool, **changes}


def definition(*steps, **parts) -> dict:
    return {"steps": list(steps) or [tool_step()], **parts}


async def publish_skill(service, context, content=None, *, name=None, purpose="Test purpose"):
    skill = await service.create_skill(
        context,
        name=name or unique("skill"),
        purpose=purpose,
        definition=SkillDefinition.model_validate(content or definition()),
    )
    return await service.publish(context, skill.id, 1)


def publish_via_api(client, tenant_id, headers, content=None, *, name=None, purpose="Purpose"):
    """Create and publish as the caller, who must be a company administrator."""
    created = client.post(
        f"/tenants/{tenant_id}/skills",
        headers=headers,
        json={
            "name": name or unique("skill"),
            "purpose": purpose,
            "definition": content or definition(),
        },
    )
    assert created.status_code == 200, created.text
    skill_id = created.json()["id"]
    published = client.post(
        f"/tenants/{tenant_id}/skills/{skill_id}/versions/1/publish", headers=headers, json={}
    )
    assert published.status_code == 200, published.text
    return skill_id


class OrderInput(BaseModel):
    order: str
    amount: float | None = None


class OrderOutput(BaseModel):
    tenant_id: str
    reference: str
    order: str


def counting_registry(calls: list) -> ToolRegistry:
    """``look`` runs at once, ``pay`` needs an approval, ``boom`` fails, ``never`` is denied."""

    def tool(name, *, mode=ToolExecutionPolicyMode.ALLOW, risk=ToolRiskLevel.LOW, fails=False):
        def handler(input_data, tenant_id):
            calls.append((name, input_data))
            if fails:
                raise RuntimeError("secret detail")
            return {
                "tenant_id": tenant_id,
                "reference": f"R-{len(calls)}",
                "order": input_data["order"],
            }

        return ToolDefinition(
            name=name,
            version="1",
            description=name,
            input_model=OrderInput,
            output_model=OrderOutput,
            required_permissions=frozenset({TOOL_EXECUTE}),
            risk_level=risk,
            execution_policy=ToolExecutionPolicy(mode=mode),
            audit_policy=ToolAuditPolicy(record_summary_only=True),
            handler=handler,
        )

    gate = ToolExecutionPolicyMode.REQUIRE_HUMAN_APPROVAL
    tools = [
        SERVICE_HEALTH_TOOL,
        tool("look"),
        tool("pay", mode=gate, risk=ToolRiskLevel.HIGH),
        tool("boom", fails=True),
        tool("never", mode=ToolExecutionPolicyMode.DENY),
    ]
    return ToolRegistry({item.name: item for item in tools})


async def build_engine(db, repositories, *, pii_guard=NO_PII, tenant=None, user_id="user-1"):
    """One company with a working engine. ``calls`` lists what really happened."""
    if tenant is None:
        tenant = await repositories[0].create(Tenant(id=unique("tenant"), name="Engine Tenant"))
    calls: list = []
    registry = counting_registry(calls)
    approvals = HumanApprovalService(PostgreSQLApprovalRequestRepository(db))
    tools = ToolExecutionService(
        registry,
        PostgreSQLToolExecutionRepository(db),
        approval_service=approvals,
        pii_guard=pii_guard,
        encryption_service=EncryptionService(),
    )
    skills = SkillService(
        PostgreSQLSkillRepository(db),
        pii_guard=pii_guard,
        tool_registry=registry,
        knowledge_repo=PostgreSQLKnowledgeRepository(db),
    )
    runs = PostgreSQLSkillExecutionRecordRepository(db)
    engine = SkillExecutionService(skills, tools, runs, pii_guard, approval_service=approvals)
    env = SimpleNamespace(
        db=db,
        tenant=tenant,
        calls=calls,
        approvals=approvals,
        tools=tools,
        skills=skills,
        runs=runs,
        engine=engine,
        context=TenantContext(
            tenant_id=tenant.id, tenant_name="Engine Tenant", user_id=user_id, role=UserRole.MEMBER
        ),
        principal=AuthenticatedPrincipal(user_id=user_id),
        authorization=AuthorizationService({user_id: ApplicationRole.OPERATIONS_USER}),
    )

    async def run(content, inputs=None, **options):
        skill = await publish_skill(skills, env.context, content)
        return await engine.run(
            env.context, env.principal, skill.id, inputs or {}, env.authorization, **options
        )

    env.run = run
    env.resume = lambda run_id, **options: engine.resume(
        env.context, env.principal, run_id, env.authorization, **options
    )
    return env
