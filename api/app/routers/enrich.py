"""Enrichment: queue the 5-hop profiler, never run it here.

`/bulk` is declared before `/{entity_id}` on purpose: FastAPI matches in declaration order and
the literal word "bulk" satisfies the entity-id shape.

A single record is cheap and internal, so it goes straight to the queue. A bulk run is billed
third-party traffic at scale, so it is a staged operation: without a consumed tap for this exact
body, nothing is submitted and the caller gets a 403 that names the tap it needs to approve.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted, enforce_idempotency, profile,
                      require_roles, tenant_repo)
from app.schemas.common import JobAccepted
from app.schemas.leads import EnrichBulkRequest, EnrichRequest
from app.schemas.ops import EnrichmentJobsPage
from app.services import taps as tap_flow
from app.services.arq_submit import JOB_ENRICH_BULK, JOB_ENRICH_ONE, submit_and_record
from app.services.ports import TenantRepo

router = APIRouter(prefix="/enrich", tags=["enrich"])

#: worker/db.claim_sql bounds one claim at 50; asking for more turns the job into a refusal.
_ENRICH_BATCH_MAX = 50


@router.post("/bulk", response_model=JobAccepted, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF), dependencies=[Depends(enforce_idempotency)])
async def enrich_bulk(request: Request, body: EnrichBulkRequest,
                      principal: Any = Depends(require_roles("founder", "operator")),
                      repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    svc = request.app.state.svc
    payload: dict[str, Any] = {"ids": body.ids, "stages": body.stages}
    if body.require_tap:
        await tap_flow.require_tap(request, svc, repo, actor=principal.user_id, action="enrich.bulk",
                                   path="/api/v1/enrich/bulk", body=payload, lane="manual",
                                   note=f"enrich {len(payload['ids'])} records")
    job_id = await submit_and_record(svc, JOB_ENRICH_BULK, org8=repo.org8, kind=JOB_ENRICH_BULK,
                                     args={"limit": max(1, min(len(body.ids), _ENRICH_BATCH_MAX))},
                                     meta={"count": len(body.ids)})
    await svc.audit.record(request, action="enrich.bulk", target=job_id, actor=principal.user_id,
                           org8=repo.org8, meta={"count": len(body.ids)})
    return accepted(job_id)


@router.get("/jobs", response_model=EnrichmentJobsPage, openapi_extra=profile(PROFILE_SESSION_READ))
async def list_jobs(request: Request, repo: TenantRepo = Depends(tenant_repo),
                    limit: int = Query(default=20, ge=1, le=50),
                    cursor: str | None = Query(default=None, max_length=120)) -> EnrichmentJobsPage:
    """This org's enrichment queue, newest first.

    Declared before `/{entity_id}`: FastAPI matches paths in declaration order, and a GET on the
    entity route is the 405 the console was getting (`jobs` is a legal entity id shape).
    """
    rows, next_cursor = await repo.list_enrichment_jobs(limit, cursor)
    return EnrichmentJobsPage(items=rows, next_cursor=next_cursor)


@router.post("/{entity_id}", response_model=JobAccepted, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def enrich_one(request: Request, entity_id: str, body: EnrichRequest,
                     principal: Any = Depends(require_roles("founder", "operator")),
                     repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    svc = request.app.state.svc
    if await repo.get_entity(entity_id) is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found.")
    job_id = await submit_and_record(svc, JOB_ENRICH_ONE, org8=repo.org8, kind=JOB_ENRICH_ONE,
                                     args={"org_id": repo.org_id, "entity_id": entity_id, "stages": body.stages},
                                     meta={"entity_id": entity_id})
    await svc.audit.record(request, action="enrich.one", target=job_id, actor=principal.user_id, org8=repo.org8,
                           meta={"entity_id": entity_id, "stages": len(body.stages)})
    return accepted(job_id)
