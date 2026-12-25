"""Background job status.

Whoever may read the company's operations sees every job; anyone else sees
only the jobs they asked for.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context
from arc.api.schemas import AUTHENTICATED_ERROR_RESPONSES
from arc.domain.models import Job
from arc.security.authorization import OBSERVABILITY_READ, AuthorizationService
from arc.security.dependencies import (
    TenantReadScope,
    get_authenticated_principal,
    get_authorization_service,
    require_tenant_permission_or_self,
)
from arc.security.models import AuthenticatedPrincipal
from arc.services.job_handlers import error_message
from arc.services.jobs import JobService

router = APIRouter()


def job_payload(job: Job) -> Dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "error_kind": job.error_kind,
        "error": error_message(job.error_kind),
        "result": job.result,
        "created_by": job.created_by,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
    }


async def _get_or_404(jobs: JobService, scope: TenantReadScope, job_id: str) -> Job:
    job = await jobs.repository.get(scope.context.tenant_id, job_id, scope.restrict_to_user_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return job


@router.get("/tenants/{tenant_id}/jobs", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_jobs(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(OBSERVABILITY_READ)),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    _require_path_tenant_matches_context(tenant_id, scope.context)
    params = PaginationParams.from_query(limit, offset)
    items, total = await jobs.repository.list_recent(
        scope.context.tenant_id, scope.restrict_to_user_id, params.limit, params.offset
    )
    return paginate([job_payload(job) for job in items], total, params)


@router.get("/tenants/{tenant_id}/jobs/{job_id}", responses=AUTHENTICATED_ERROR_RESPONSES)
async def get_job(
    tenant_id: str,
    job_id: str,
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(OBSERVABILITY_READ)),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    _require_path_tenant_matches_context(tenant_id, scope.context)
    return job_payload(await _get_or_404(jobs, scope, job_id))


@router.post("/tenants/{tenant_id}/jobs/{job_id}/retry", responses=AUTHENTICATED_ERROR_RESPONSES)
async def retry_job(
    tenant_id: str,
    job_id: str,
    scope: TenantReadScope = Depends(require_tenant_permission_or_self(OBSERVABILITY_READ)),
    authorization: AuthorizationService = Depends(get_authorization_service),
    principal: AuthenticatedPrincipal = Depends(get_authenticated_principal),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    """Retry a failed job. Needs the permission that asking for the work needs."""
    _require_path_tenant_matches_context(tenant_id, scope.context)
    job = await _get_or_404(jobs, scope, job_id)
    permission = jobs.permission_for(job.kind)
    if permission is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This job cannot be retried. Start the work again instead.",
        )
    if not authorization.has_permission(principal, permission):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions"
        )
    retried = await jobs.retry(scope.context.tenant_id, job_id, principal.user_id)
    if retried is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Only a failed job can be retried"
        )
    return job_payload(retried)
