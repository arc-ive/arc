"""Draft skills from documents, and contradictions between documents."""

import hashlib
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    ConflictResolveRequest,
    SkillExtractionRequest,
)
from arc.db.connection import NotFoundError
from arc.domain.models import TenantContext
from arc.security.authorization import SKILL_CREATE, SKILL_READ, SKILL_UPDATE
from arc.security.dependencies import require_tenant_permission
from arc.services.job_handlers import EXTRACTION_JOB
from arc.services.jobs import JobService
from arc.services.knowledge import KnowledgeService
from arc.services.pii import PiiGuardError
from arc.services.skill_extraction import SkillExtractionService

router = APIRouter()


@router.post(
    "/tenants/{tenant_id}/skill-extractions",
    status_code=status.HTTP_202_ACCEPTED,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def extract_skills(
    tenant_id: str,
    body: SkillExtractionRequest,
    context: TenantContext = Depends(require_tenant_permission(SKILL_CREATE)),
    knowledge_service: KnowledgeService = Depends(lambda: app_context.knowledge_service),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    """Read documents in the background and propose draft skills. Nothing is published."""
    _require_path_tenant_matches_context(tenant_id, context)
    document_ids = list(dict.fromkeys(body.document_ids))
    for document_id in document_ids:
        try:
            await knowledge_service.get_document(context, document_id)
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Knowledge document not found")
    digest = hashlib.sha256("\n".join(sorted(document_ids)).encode()).hexdigest()
    job = await jobs.enqueue(
        EXTRACTION_JOB,
        tenant_id=context.tenant_id,
        payload={"document_ids": document_ids},
        created_by=context.user_id,
        # Asking twice while it waits is one job, but another person's job is not theirs to see.
        unique_key=f"{EXTRACTION_JOB}:{context.user_id[:100]}:{digest}",
    )
    return {"job_id": job.id, "status": job.status}


@router.get("/tenants/{tenant_id}/skill-conflicts", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_skill_conflicts(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(SKILL_READ)),
    extraction: SkillExtractionService = Depends(lambda: app_context.skill_extraction_service),
) -> Dict[str, Any]:
    """List contradictions between documents, open ones first."""
    _require_path_tenant_matches_context(tenant_id, context)
    params = PaginationParams.from_query(limit, offset)
    conflicts, total = await extraction.list_conflicts(context, params.limit, params.offset)
    return paginate(conflicts, total, params)


@router.post(
    "/tenants/{tenant_id}/skill-conflicts/{conflict_id}/resolve",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def resolve_skill_conflict(
    tenant_id: str,
    conflict_id: str,
    body: ConflictResolveRequest,
    context: TenantContext = Depends(require_tenant_permission(SKILL_UPDATE)),
    extraction: SkillExtractionService = Depends(lambda: app_context.skill_extraction_service),
) -> Dict[str, Any]:
    """Close a contradiction with a note that says what applies."""
    _require_path_tenant_matches_context(tenant_id, context)
    try:
        conflict = await extraction.resolve_conflict(context, conflict_id, body.note)
    except PiiGuardError:
        raise HTTPException(status_code=500, detail="The note could not be saved")
    if conflict is None:
        raise HTTPException(status_code=404, detail="Open conflict not found")
    return conflict
