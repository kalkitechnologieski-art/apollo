"""Signals: what the collectors noticed, and the command to go look again.

`POST /signals` exists for the worker and for an operator pasting a discovery by hand. It is an
insert, not a message: nothing in this module can reach a person.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted, enforce_idempotency, identity,
                      profile, require_roles, tenant_repo)
from app.schemas.common import JobAccepted
from app.schemas.ops import PollNowRequest, SignalCreate, SignalFeedPage, SignalOut
from app.services.arq_submit import JOB_POLL_SIGNALS, submit_and_record
from app.services.ports import TenantRepo

router = APIRouter(tags=["signals"])

_SIGNAL_LIMIT = 500


@router.get("/signals", response_model=list[SignalOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_signals(
    request: Request,
    principal: Any = Depends(identity),
    repo: TenantRepo = Depends(tenant_repo),
    platform: str | None = Query(default=None, min_length=2, max_length=40),
    entity_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=_SIGNAL_LIMIT),
    offset: int = Query(default=0, ge=0, le=100_000),
) -> list[SignalOut]:
    rows = await repo.list_signals({"platform": platform, "entity_id": entity_id}, limit, offset)
    return [_signal(r) for r in rows]


@router.get("/signals/feed", response_model=SignalFeedPage, openapi_extra=profile(PROFILE_SESSION_READ))
async def signal_feed(principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                      hours: int = Query(default=24, ge=1, le=168),
                      limit: int = Query(default=60, ge=1, le=200)) -> SignalFeedPage:
    """Collected signal rows from the last `hours`, newest first.

    Distinct from GET /signals, which is the rule/row list the console's table reads: this is the
    feed panel, and it is the read the console had to fall back to SSE for (G12). The window is
    bounded by the same 168 hours the map uses, so no caller can walk three years in one request.
    """
    rows = await repo.recent_signals(hours, limit)
    return SignalFeedPage(items=[_signal(r) for r in rows])


@router.post("/signals", response_model=SignalOut, status_code=201, openapi_extra=profile(PROFILE_SESSION_CSRF),
             dependencies=[Depends(enforce_idempotency)])
async def create_signal(request: Request, body: SignalCreate,
                        principal: Any = Depends(require_roles("founder", "operator")),
                        repo: TenantRepo = Depends(tenant_repo)) -> SignalOut:
    row = {"id": f"sig_{new_id()[:18]}", "platform": body.platform.lower(), "entity_id": body.entity_id,
           "source_url": body.source_url, "kind": body.kind.lower(), "excerpt": body.excerpt,
           "detected_at": int(body.detected_at or time.time()), "rule_id": body.rule_id}
    stored = await repo.insert_signal(row)
    await request.app.state.svc.audit.record(request, action="signals.create", target=row["id"],
                                            actor=principal.user_id, org8=repo.org8,
                                            meta={"platform": row["platform"], "kind": row["kind"]})
    return _signal(stored or row)


@router.delete("/signals/{signal_id}", response_model=dict, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def delete_signal(request: Request, signal_id: str,
                        principal: Any = Depends(require_roles("founder", "operator")),
                        repo: TenantRepo = Depends(tenant_repo)) -> dict[str, bool]:
    if not await repo.delete_signal(signal_id):
        raise ApiError(404, ErrorCode.NOT_FOUND, "Signal not found.")
    await request.app.state.svc.audit.record(request, action="signals.delete", target=signal_id,
                                             actor=principal.user_id, org8=repo.org8)
    return {"ok": True}


@router.post("/signals/poll-now", response_model=JobAccepted, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def poll_now(request: Request, body: PollNowRequest,
                   principal: Any = Depends(require_roles("founder", "operator")),
                   repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    """Collection is always asynchronous. The gateway queues and returns; it never scrapes inline.

    No tap: a poll reads public pages against this org's own per-platform daily caps, which the
    worker enforces — it sends nothing and spends nothing that is billed per message.
    """
    svc = request.app.state.svc
    args = {"org_id": repo.org_id, "rule_id": body.rule_id, "platform": body.platform, "limit": body.limit}
    job_id = await submit_and_record(svc, JOB_POLL_SIGNALS, org8=repo.org8, kind=JOB_POLL_SIGNALS, args=args,
                                     meta={"platform": body.platform or "all"})
    await svc.audit.record(request, action="signals.poll_now", target=job_id, actor=principal.user_id,
                           org8=repo.org8, meta={"rule_id": body.rule_id or ""})
    return accepted(job_id)


def _signal(row: dict[str, Any]) -> SignalOut:
    return SignalOut(id=str(row.get("id", ""))[:64], platform=str(row.get("platform", ""))[:40],
                     entity_id=(str(row["entity_id"])[:64] if row.get("entity_id") else None),
                     source_url=(str(row["source_url"])[:512] if row.get("source_url") else None),
                     kind=str(row.get("kind", ""))[:40],
                     excerpt=(str(row["excerpt"])[:2000] if row.get("excerpt") else None),
                     detected_at=int(row.get("detected_at") or 0),
                     rule_id=(str(row["rule_id"])[:64] if row.get("rule_id") else None))
