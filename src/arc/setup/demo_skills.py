"""Five published Skills of the demo company, with the documents their rules come from.

Development only: they are created at startup together with the reference data. The documents
are in ``demo/knowledge``, and every rule quotes its document word for word.
"""

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict

from pydantic import BaseModel, ConfigDict, Field

from arc.db.connection import DuplicateKeyError
from arc.domain.models import KnowledgeSource, TenantContext, UserRole
from arc.domain.skill_definition import SkillDefinition
from arc.security.authorization import TOOL_EXECUTE
from arc.services.knowledge import KnowledgeService
from arc.services.skills import SkillService
from arc.services.tools import (
    ToolAuditPolicy,
    ToolDefinition,
    ToolExecutionPolicy,
    ToolRiskLevel,
)

logger = logging.getLogger(__name__)

DEMO_TENANT = "ref-acme-technologies"
#: Relative to the working directory: the repository, or /app in the image.
DOCUMENTS = Path("demo/knowledge")


class OpenTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    details: str = Field(default="", max_length=3000)


class OpenTaskOutput(BaseModel):
    tenant_id: str
    team: str
    reference: str


def _open_task(input_data: Dict[str, Any], tenant_id: str) -> Dict[str, Any]:
    """The same task always gets the same reference, so runs are easy to compare."""
    text = json.dumps([tenant_id, input_data], sort_keys=True)
    number = int(hashlib.sha256(text.encode()).hexdigest(), 16) % 10_000
    return {"tenant_id": tenant_id, "team": input_data["team"], "reference": f"TASK-{number:04}"}


OPEN_TASK_TOOL = ToolDefinition(
    name="open_task",
    version="1",
    description="Open a task for a team. Simulated for the demo: it returns a reference only.",
    input_model=OpenTaskInput,
    output_model=OpenTaskOutput,
    required_permissions=frozenset({TOOL_EXECUTE}),
    risk_level=ToolRiskLevel.LOW,
    execution_policy=ToolExecutionPolicy(),
    audit_policy=ToolAuditPolicy(record_summary_only=True),
    handler=_open_task,
)


def _from(document: str, *quotes: str) -> list:
    return [{"document_id": document, "quote": quote} for quote in quotes]


def _is(name: str, value: Any, op: str = "eq") -> dict:
    return {"left": name, "op": op, "right": value}


def _given(name: str) -> dict:
    return {"left": name, "op": "exists"}


_REFUND = {
    "name": "Hardware refund",
    "purpose": "Pay a client back for a laptop, screen or accessory that they return.",
    "document": "refund-policy.md",
    "title": "Acme Technologies Hardware Refund Policy v2.0",
    "definition": {
        "inputs": [
            {"name": "order", "label": "Order number"},
            {"name": "amount", "label": "Amount in pounds", "type": "number"},
            {"name": "delivered_on", "label": "Delivery date", "type": "date"},
            {
                "name": "reason",
                "label": "Why it comes back",
                "type": "choice",
                "choices": ["damaged", "wrong_item", "changed_mind"],
            },
        ],
        "steps": [
            {
                "id": "in_time",
                "kind": "check",
                "title": "Returned within 30 days",
                "when": [_is("inputs.reason", "damaged", "ne")],
                "require": [_is("inputs.delivered_on", 30, "within_days")],
                "otherwise": "Order {inputs.order} was delivered on {inputs.delivered_on}. "
                "A return is possible for 30 days.",
                "sources": _from(
                    "refund-policy.md",
                    "A client can return an item within 30 days of the delivery date.",
                ),
            },
            {
                "id": "damaged_in_time",
                "kind": "check",
                "title": "Damaged item returned within 90 days",
                "when": [_is("inputs.reason", "damaged")],
                "require": [_is("inputs.delivered_on", 90, "within_days")],
                "otherwise": "Order {inputs.order} was delivered on {inputs.delivered_on}. "
                "A damaged item can be returned for 90 days.",
                "sources": _from(
                    "refund-policy.md",
                    "An item that arrived damaged can be returned within 90 days of the "
                    "delivery date.",
                ),
            },
            {
                "id": "delivery_fee",
                "kind": "decide",
                "title": "Pay back the delivery fee?",
                "cases": [
                    {
                        "when": [_is("inputs.reason", ["damaged", "wrong_item"], "in")],
                        "value": "yes",
                    }
                ],
                "default": "no",
                "sources": _from(
                    "refund-policy.md",
                    "The delivery fee is paid back only when the item arrived damaged or was "
                    "the wrong item.",
                ),
            },
            {
                "id": "second_person",
                "kind": "approval",
                "title": "A second person approves more than £200",
                "when": [_is("inputs.amount", 200, "gt")],
                "message": "Refund £{inputs.amount} for order {inputs.order} "
                "({inputs.reason}, delivery fee: {steps.delivery_fee.value})?",
                "sources": _from(
                    "refund-policy.md",
                    "A refund of more than £200 needs the approval of a second person.",
                ),
            },
            {
                "id": "task",
                "kind": "tool",
                "title": "Ask Finance to pay",
                "tool": "open_task",
                "input": {
                    "team": "Finance",
                    "title": "Refund £{inputs.amount} for order {inputs.order}",
                    "details": "Reason: {inputs.reason}. Delivery fee: {steps.delivery_fee.value}.",
                },
                "sources": _from(
                    "refund-policy.md",
                    "Open a task for the Finance team with the order number and the amount.",
                ),
            },
        ],
        "outputs": {
            "task": "{steps.task.reference}",
            "delivery_fee": "{steps.delivery_fee.value}",
        },
        "verify": [_given("steps.task.reference")],
    },
}

_PRICING = {
    "name": "Pricing exception",
    "purpose": "Decide on a discount for a client's contract and tell Sales.",
    "document": "pricing-policy.md",
    "title": "Acme Technologies Discount Policy v1.4",
    "definition": {
        "inputs": [
            {"name": "client", "label": "Client"},
            {"name": "seats", "label": "Number of seats", "type": "number"},
            {"name": "discount", "label": "Discount in percent", "type": "number"},
            {
                "name": "charity",
                "label": "Registered charity",
                "type": "boolean",
                "required": False,
            },
        ],
        "steps": [
            {
                "id": "is_charity",
                "kind": "decide",
                "title": "Is the client a registered charity?",
                "cases": [
                    {
                        "when": [_given("inputs.charity"), _is("inputs.charity", True)],
                        "value": "yes",
                    }
                ],
                "default": "no",
                "sources": _from(
                    "pricing-policy.md",
                    "Registered charities can get a discount on a contract of any size.",
                ),
            },
            {
                "id": "size",
                "kind": "check",
                "title": "At least 25 seats",
                "when": [_is("steps.is_charity.value", "no")],
                "require": [_is("inputs.seats", 25, "gte")],
                "otherwise": "{inputs.client} has {inputs.seats} seats. "
                "Fewer than 25 seats pay the list price.",
                "sources": _from(
                    "pricing-policy.md",
                    "A contract with fewer than 25 seats pays the list price.",
                ),
            },
            {
                "id": "highest",
                "kind": "check",
                "title": "Not more than 25%",
                "require": [_is("inputs.discount", 25, "lte")],
                "otherwise": "{inputs.discount}% is above the highest discount of 25%.",
                "sources": _from(
                    "pricing-policy.md", "Nobody can give a discount of more than 25%."
                ),
            },
            {
                "id": "second_person",
                "kind": "approval",
                "title": "A second person approves more than 10%",
                "when": [_is("inputs.discount", 10, "gt")],
                "message": "Give {inputs.client} a discount of {inputs.discount}% "
                "on {inputs.seats} seats?",
                "sources": _from(
                    "pricing-policy.md",
                    "A discount of up to 10% needs no approval.",
                    "A discount of more than 10% needs the approval of a second person.",
                ),
            },
            {
                "id": "task",
                "kind": "tool",
                "title": "Tell Sales",
                "tool": "open_task",
                "input": {
                    "team": "Sales",
                    "title": "Discount of {inputs.discount}% for {inputs.client}",
                    "details": "{inputs.seats} seats. Charity: {steps.is_charity.value}.",
                },
                "sources": _from("pricing-policy.md", "Open a task for the Sales team."),
            },
        ],
        "outputs": {"task": "{steps.task.reference}", "discount": "{inputs.discount}"},
    },
}

_ESCALATION = {
    "name": "Client escalation",
    "purpose": "Escalate a client's open issue to the right team.",
    "document": "customer-escalation.md",
    "title": "Acme Technologies Client Escalation Procedure v3.0",
    "definition": {
        "inputs": [
            {"name": "client", "label": "Client"},
            {"name": "problem", "label": "What is wrong"},
            {
                "name": "kind",
                "label": "Kind of issue",
                "type": "choice",
                "choices": ["security", "cannot_work", "other"],
            },
            {"name": "days_open", "label": "Working days since it was reported", "type": "number"},
        ],
        "steps": [
            {
                "id": "service_desk_first",
                "kind": "check",
                "title": "The Service Desk had 2 working days",
                "when": [_is("inputs.kind", "other")],
                "require": [_is("inputs.days_open", 2, "gte")],
                "otherwise": "The issue is open for {inputs.days_open} working days. "
                "The Service Desk has 2 working days to solve it.",
                "sources": _from(
                    "customer-escalation.md",
                    "The Service Desk has 2 working days to solve an issue before it is escalated.",
                    "An issue that stops the client from working is escalated at once.",
                ),
            },
            {
                "id": "team",
                "kind": "decide",
                "title": "Which team takes it",
                "cases": [
                    {"when": [_is("inputs.kind", "security")], "value": "Security Operations"}
                ],
                "default": "Client Delivery",
                "sources": _from(
                    "customer-escalation.md",
                    "Escalated issues go to Client Delivery.",
                    "Security issues skip Client Delivery and go directly to Security Operations.",
                ),
            },
            {
                "id": "task",
                "kind": "tool",
                "title": "Hand it over",
                "tool": "open_task",
                "input": {
                    "team": "{steps.team.value}",
                    "title": "Escalation from {inputs.client}",
                    "details": "{inputs.problem}",
                },
                "sources": _from(
                    "customer-escalation.md",
                    "The task names the client and describes the problem in one or two sentences.",
                ),
            },
        ],
        "outputs": {"team": "{steps.team.value}", "task": "{steps.task.reference}"},
    },
}

_ONBOARDING = {
    "name": "Employee onboarding",
    "purpose": "Prepare laptop, start pack and access for a person who starts at the company.",
    "document": "starter-checklist.md",
    "title": "Acme Technologies New Starter Checklist v1.1",
    "definition": {
        "inputs": [
            {"name": "person", "label": "Name of the new starter"},
            {"name": "start_date", "label": "Start date", "type": "date"},
            {
                "name": "contract",
                "label": "Contract",
                "type": "choice",
                "choices": ["employee", "contractor"],
            },
            {
                "name": "access",
                "label": "Access",
                "type": "choice",
                "choices": ["standard", "production"],
            },
            {
                "name": "induction_done",
                "label": "Security induction completed",
                "type": "boolean",
                "required": False,
            },
        ],
        "steps": [
            {
                "id": "induction",
                "kind": "check",
                "title": "Security induction before production access",
                "when": [_is("inputs.access", "production")],
                "require": [_given("inputs.induction_done"), _is("inputs.induction_done", True)],
                "otherwise": "Production access is possible only after the security induction.",
                "sources": _from(
                    "starter-checklist.md",
                    "Production access is given only after the security induction is completed.",
                ),
            },
            {
                "id": "allowance",
                "kind": "decide",
                "title": "Home-working allowance",
                "cases": [{"when": [_is("inputs.contract", "contractor")], "value": "none"}],
                "default": "£300",
                "sources": _from(
                    "starter-checklist.md",
                    "Employees get a home-working allowance of £300. Contractors do not get it.",
                ),
            },
            {
                "id": "laptop",
                "kind": "tool",
                "title": "Order the laptop",
                "tool": "open_task",
                "input": {
                    "team": "Service Desk",
                    "title": "Laptop for {inputs.person}",
                    "details": "Ready with multi-factor authentication before {inputs.start_date}.",
                },
                "sources": _from(
                    "starter-checklist.md",
                    "The Service Desk prepares a laptop with multi-factor authentication "
                    "before day one.",
                ),
            },
            {
                "id": "start_pack",
                "kind": "tool",
                "title": "Send the start pack",
                "tool": "open_task",
                "input": {
                    "team": "People Operations",
                    "title": "Start pack for {inputs.person}",
                    "details": "Starts on {inputs.start_date} as {inputs.contract}. "
                    "Home-working allowance: {steps.allowance.value}.",
                },
                "sources": _from("starter-checklist.md", "People Operations sends the start pack."),
            },
            {
                "id": "second_person",
                "kind": "approval",
                "title": "A second person approves production access",
                "when": [_is("inputs.access", "production")],
                "message": "Give {inputs.person} production access?",
                "sources": _from(
                    "starter-checklist.md",
                    "Production access for a new starter needs the approval of a second person.",
                ),
            },
            {
                "id": "grant",
                "kind": "tool",
                "title": "Give production access",
                "when": [_is("inputs.access", "production")],
                "tool": "grant_temporary_access",
                "input": {"justification": "New starter {inputs.person}"},
                "sources": _from(
                    "starter-checklist.md",
                    "Production access for a new starter needs the approval of a second person.",
                ),
            },
        ],
        "outputs": {
            "laptop": "{steps.laptop.reference}",
            "start_pack": "{steps.start_pack.reference}",
            "allowance": "{steps.allowance.value}",
        },
    },
}

_INCIDENT = {
    "name": "Engineering incident",
    "purpose": "Start the response to a technical incident in one of the internal services.",
    "document": "engineering-incident.md",
    "title": "Acme Technologies Engineering Incident Procedure v2.2",
    "definition": {
        "inputs": [
            {"name": "service", "label": "Affected service"},
            {
                "name": "severity",
                "label": "Severity",
                "type": "choice",
                "choices": ["major", "minor"],
            },
            {
                "name": "needs_access",
                "label": "Temporary production access needed",
                "type": "boolean",
                "required": False,
            },
        ],
        "steps": [
            {
                "id": "access",
                "kind": "decide",
                "title": "Is temporary access needed?",
                "cases": [
                    {
                        "when": [_given("inputs.needs_access"), _is("inputs.needs_access", True)],
                        "value": "yes",
                    }
                ],
                "default": "no",
                "sources": _from(
                    "engineering-incident.md",
                    "Temporary production access is given only during a major incident.",
                ),
            },
            {
                "id": "major_only",
                "kind": "check",
                "title": "Access only in a major incident",
                "when": [_is("steps.access.value", "yes")],
                "require": [_is("inputs.severity", "major")],
                "otherwise": "Temporary production access is possible only in a major incident.",
                "sources": _from(
                    "engineering-incident.md",
                    "Temporary production access is given only during a major incident.",
                ),
            },
            {
                "id": "health",
                "kind": "tool",
                "title": "Check the internal services",
                "tool": "check_service_health",
                "sources": _from(
                    "engineering-incident.md",
                    "Check the health of the internal services first and keep the result with "
                    "the incident.",
                ),
            },
            {
                "id": "deadline",
                "kind": "decide",
                "title": "How fast",
                "cases": [{"when": [_is("inputs.severity", "major")], "value": "within 1 hour"}],
                "default": "on the next working day",
                "sources": _from(
                    "engineering-incident.md",
                    "A major incident gets an incident lead within 1 hour.",
                    "A minor incident is handled on the next working day.",
                ),
            },
            {
                "id": "task",
                "kind": "tool",
                "title": "Call Engineering",
                "tool": "open_task",
                "input": {
                    "team": "Engineering",
                    "title": "{inputs.severity} incident in {inputs.service}",
                    "details": "Needs a lead {steps.deadline.value}. "
                    "Health check: {steps.health.services}",
                },
                "sources": _from(
                    "engineering-incident.md",
                    "Check the health of the internal services first and keep the result with "
                    "the incident.",
                ),
            },
            {
                "id": "grant",
                "kind": "tool",
                "title": "Temporary production access",
                "when": [_is("steps.access.value", "yes")],
                "tool": "grant_temporary_access",
                "input": {"justification": "Major incident in {inputs.service}"},
                "sources": _from(
                    "engineering-incident.md",
                    "Temporary production access needs the approval of a second person.",
                ),
            },
        ],
        "outputs": {"task": "{steps.task.reference}", "deadline": "{steps.deadline.value}"},
    },
}

DEMO_SKILLS = (_REFUND, _PRICING, _ESCALATION, _ONBOARDING, _INCIDENT)


async def seed_demo_skills(
    knowledge: KnowledgeService, skills: SkillService, tenant_id: str = DEMO_TENANT
) -> None:
    """Create what is missing. A demo Skill that somebody changed or archived is left alone."""
    context = TenantContext(
        tenant_id=tenant_id, tenant_name="Demo", user_id="system:seed", role=UserRole.OWNER
    )
    existing = {skill.name for skill in await skills.list_skills(context)}
    for demo in DEMO_SKILLS:
        if demo["name"] in existing:
            continue
        path = DOCUMENTS / demo["document"]
        if not path.is_file():
            logger.warning("demo_skill_skipped document=%s", path.name)
            continue
        document = await knowledge.ingest_document(
            context,
            KnowledgeSource.POLICY,
            demo["title"],
            path.read_text(encoding="utf-8"),
            external_id=f"demo-{path.stem}",
        )
        text = json.dumps(demo["definition"]).replace(json.dumps(path.name), f'"{document.id}"')
        try:
            skill = await skills.create_skill(
                context,
                name=demo["name"],
                purpose=demo["purpose"],
                definition=SkillDefinition.model_validate_json(text),
            )
            await skills.publish(context, skill.id, 1)
        except DuplicateKeyError:
            # Another process started at the same moment.
            continue
