"""Every product route, one module per area."""

from fastapi import APIRouter

from arc.api.routes import (
    agent,
    approvals,
    capabilities,
    connectors,
    jobs,
    knowledge,
    observability,
    skill_extraction,
    skill_runs,
    skills,
    tenants,
    tools,
    webhooks,
)

_AREAS = (
    agent,
    approvals,
    capabilities,
    connectors,
    jobs,
    knowledge,
    observability,
    skill_extraction,
    skill_runs,
    skills,
    tenants,
    tools,
    webhooks,
)

# One flat list, not include_router: that nests each area, and the API surface
# tests read api_router.routes to prove which endpoints are exposed.
api_router = APIRouter(routes=[route for area in _AREAS for route in area.router.routes])
