"""Every product route, one module per area."""

from fastapi import APIRouter

from arc.api.routes import (
    agent,
    approvals,
    capabilities,
    connectors,
    knowledge,
    observability,
    skills,
    tenants,
    tools,
    webhooks,
)

api_router = APIRouter()
for _area in (
    agent,
    approvals,
    capabilities,
    connectors,
    knowledge,
    observability,
    skills,
    tenants,
    tools,
    webhooks,
):
    api_router.include_router(_area.router)
