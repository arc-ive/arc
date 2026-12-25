from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, status

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context, skill_errors
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    ReviewNoteRequest,
    SkillCreateRequest,
    SkillDraftRequest,
    SkillStatusRequest,
)
from arc.domain.models import Skill, SkillVersion, TenantContext
from arc.security.authorization import (
    SKILL_CREATE,
    SKILL_DELETE,
    SKILL_PUBLISH,
    SKILL_READ,
    SKILL_UPDATE,
)
from arc.security.dependencies import require_tenant_permission
from arc.services.skill_sources import unsupported_numbers
from arc.services.skills import SkillService

router = APIRouter()


def _summary(skill: Skill) -> Dict[str, Any]:
    current = skill.published or skill.draft
    return {
        "id": skill.id,
        "name": skill.name,
        "purpose": skill.purpose,
        "status": skill.status.value,
        "published_version": skill.published.version if skill.published else None,
        "draft_version": skill.draft.version if skill.draft else None,
        "needs_review": skill.needs_review,
        "tools": sorted(current.definition.tools) if current else [],
        "updated_at": skill.updated_at.isoformat(),
    }


def _detail(skill: Skill, service: SkillService) -> Dict[str, Any]:
    published, draft = skill.published, skill.draft
    current = published or draft
    return {
        **_summary(skill),
        "inputs": [item.model_dump() for item in current.definition.inputs] if current else [],
        "published": published
        and {
            "version": published.version,
            "definition": published.definition.model_dump(mode="json"),
            "published_by": published.reviewed_by,
            "published_at": published.reviewed_at.isoformat(),
        },
        "draft": draft
        and {
            "version": draft.version,
            "name": draft.name,
            "purpose": draft.purpose,
            "definition": draft.definition.model_dump(mode="json"),
            "origin": draft.origin,
            "created_by": draft.created_by,
            "created_at": draft.created_at.isoformat(),
            "problems": service.problems(draft.definition),
            "hints": unsupported_numbers(draft.definition),
        },
    }


def _version_payload(version: SkillVersion) -> Dict[str, Any]:
    return {
        "version": version.version,
        "status": version.status.value,
        "origin": version.origin,
        "created_by": version.created_by,
        "created_at": version.created_at.isoformat(),
        "reviewed_by": version.reviewed_by,
        "reviewed_at": version.reviewed_at.isoformat() if version.reviewed_at else None,
        "note": version.note,
    }


@router.post("/tenants/{tenant_id}/skills", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_skill(
    body: SkillCreateRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_CREATE)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Create a Skill as a draft. It runs only after somebody published it."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        skill = await skill_service.create_skill(
            context, name=body.name, purpose=body.purpose, definition=body.definition
        )
    return _detail(skill, skill_service)


@router.get("/tenants/{tenant_id}/skills", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_skills(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """List the company's Skills, newest first."""
    _require_path_tenant_matches_context(tenant_id, context)
    params = PaginationParams.from_query(limit, offset)
    skills, total = await skill_service.list_skills_paginated(context, params.limit, params.offset)
    return paginate([_summary(skill) for skill in skills], total, params)


@router.get("/tenants/{tenant_id}/skills/{skill_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_skill(
    skill_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """One Skill with its published version and its draft, and what is wrong with the draft."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        return _detail(await skill_service.get_skill(context, skill_id), skill_service)


@router.delete(
    "/tenants/{tenant_id}/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_skill(
    skill_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_DELETE)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> None:
    """Delete a Skill that was never published. A published one can only be archived."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        await skill_service.delete_skill(context, skill_id)


@router.put("/tenants/{tenant_id}/skills/{skill_id}/draft", responses=AUTHENTICATED_ERROR_RESPONSES)
async def save_skill_draft(
    skill_id: str,
    body: SkillDraftRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_UPDATE)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Replace the draft. Each saved draft gets a new number, the published version stays."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        await skill_service.save_draft(
            context, skill_id, body.definition, name=body.name, purpose=body.purpose
        )
        return _detail(await skill_service.get_skill(context, skill_id), skill_service)


@router.get(
    "/tenants/{tenant_id}/skills/{skill_id}/versions", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def list_skill_versions(
    skill_id: str,
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """The history of a Skill, newest first. Replaced drafts are not kept."""
    _require_path_tenant_matches_context(tenant_id, context)
    params = PaginationParams.from_query(limit, offset)
    with skill_errors():
        versions = await skill_service.list_versions(context, skill_id)
    page = versions[params.offset : params.offset + params.limit]
    return paginate([_version_payload(version) for version in page], len(versions), params)


@router.get(
    "/tenants/{tenant_id}/skills/{skill_id}/versions/{version}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def get_skill_version(
    skill_id: str,
    version: int,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """One version with its definition."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        found = await skill_service.get_version(context, skill_id, version)
    return {
        **_version_payload(found),
        "name": found.name,
        "purpose": found.purpose,
        "definition": found.definition.model_dump(mode="json"),
    }


@router.post(
    "/tenants/{tenant_id}/skills/{skill_id}/versions/{version}/publish",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def publish_skill_version(
    skill_id: str,
    version: int,
    body: ReviewNoteRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_PUBLISH)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Let the draft with this number run. 409 when it changed meanwhile or cannot run."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        skill = await skill_service.publish(context, skill_id, version, body.note)
    return _detail(skill, skill_service)


@router.post(
    "/tenants/{tenant_id}/skills/{skill_id}/versions/{version}/reject",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def reject_skill_version(
    skill_id: str,
    version: int,
    body: ReviewNoteRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_PUBLISH)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Close the draft with this number without running it. It stays in the history."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        skill = await skill_service.reject(context, skill_id, version, body.note)
    return _detail(skill, skill_service)


@router.put(
    "/tenants/{tenant_id}/skills/{skill_id}/status", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def set_skill_status(
    skill_id: str,
    body: SkillStatusRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_PUBLISH)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Pause, archive or reactivate a Skill. Only an active Skill runs."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        skill = await skill_service.set_status(context, skill_id, body.status)
    return _detail(skill, skill_service)


@router.post(
    "/tenants/{tenant_id}/skills/{skill_id}/review/dismiss",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def dismiss_skill_review(
    skill_id: str,
    body: ReviewNoteRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(SKILL_PUBLISH)),
    skill_service: SkillService = Depends(lambda: app_context.skill_service),
) -> Dict[str, Any]:
    """Say that the Skill is still right although something it is based on changed."""
    _require_path_tenant_matches_context(tenant_id, context)
    with skill_errors():
        skill = await skill_service.dismiss_review(context, skill_id, body.note)
    return _detail(skill, skill_service)
