"""Browser sessions: the collector's identities, and the human's window into one.

`/sessions/verify` and `/sessions/novnc-start` are async because both hand work to the Tier2
browser pool, which is capped memory the gateway must never spend inline. noVNC is the one route
where a person watches a live browser: it requires a stated reason and is audited on both sides
(request and queue accept), and the stream event it emits is how the console shows the countdown.
No worker function implements either hand-off yet, so both refuse with 501 `job_not_implemented`
rather than accept work nothing will run.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.core.errors import ApiError, ErrorCode
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted, identity, profile, require_roles,
                      tenant_repo)
from app.schemas.common import JobAccepted
from app.schemas.ops import NoVncStartRequest, SessionRowOut, SessionVerifyRequest
from app.services.arq_submit import (JOB_NOVNC_START, JOB_SESSION_PAUSE, JOB_SESSION_VERIFY,
                                     require_supported, submit_and_record)
from app.services.ports import TenantRepo
from app.services.redis_store import channel

router = APIRouter(prefix="/sessions", tags=["browser-sessions"])

_STATES = {"idle", "live", "paused", "closed", "expired"}


@router.get("/browser", response_model=list[SessionRowOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_browser(request: Request, principal: Any = Depends(identity),
                       repo: TenantRepo = Depends(tenant_repo)) -> list[SessionRowOut]:
    return [_row(r) for r in await repo.list_browser_sessions()]


@router.post("/verify", response_model=JobAccepted, status_code=202, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def verify_session(request: Request, body: SessionVerifyRequest,
                         principal: Any = Depends(require_roles("founder", "operator")),
                         repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    svc = request.app.state.svc
    row = await repo.get_browser_session(body.session_id)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Browser session not found.")
    job_id = await submit_and_record(svc, JOB_SESSION_VERIFY, org8=repo.org8, kind=JOB_SESSION_VERIFY,
                                     args={"org_id": repo.org_id, "session_id": body.session_id,
                                           "challenge": body.challenge[:128]},
                                     meta={"session_id": body.session_id})
    await svc.audit.record(request, action="browser.verify", target=job_id, actor=principal.user_id,
                           org8=repo.org8, meta={"session_id": body.session_id})
    return accepted(job_id)


@router.post("/novnc-start", response_model=JobAccepted, status_code=202, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def novnc_start(request: Request, body: NoVncStartRequest,
                     principal: Any = Depends(require_roles("founder")),
                     repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    """Only a founder: opening a live, logged-in browser is equivalent to handing over the account."""
    svc = request.app.state.svc
    row = await repo.get_browser_session(body.session_id)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Browser session not found.")
    job_id = await submit_and_record(svc, JOB_NOVNC_START, org8=repo.org8, kind=JOB_NOVNC_START,
                                     args={"org_id": repo.org_id, "session_id": body.session_id,
                                           "minutes": body.minutes},
                                     meta={"session_id": body.session_id, "reason": body.reason[:200]})
    await svc.audit.record(request, action="browser.novnc_start", target=job_id, actor=principal.user_id,
                           org8=repo.org8, meta={"session_id": body.session_id, "minutes": body.minutes,
                                                 "reason": body.reason[:200]})
    await svc.pubsub.publish(channel(repo.org8, "session_alert"),
                             {"session_id": body.session_id, "state": "live", "job_id": job_id,
                              "until": int(time.time()) + body.minutes * 60})
    return accepted(job_id)


@router.post("/{session_id}/pause", response_model=JobAccepted, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def pause_session(request: Request, session_id: str,
                        principal: Any = Depends(require_roles("founder", "operator")),
                        repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    """The row flips here (state is gateway-owned) and the worker tears the container down."""
    svc = request.app.state.svc
    # No worker function implements this yet: refuse before the row flips, or the console
    # shows a paused session that nothing is actually tearing down.
    require_supported(JOB_SESSION_PAUSE)
    updated = await repo.set_browser_session_state(session_id, "paused")
    if updated is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Browser session not found.")
    job_id = await submit_and_record(svc, JOB_SESSION_PAUSE, org8=repo.org8, kind=JOB_SESSION_PAUSE,
                                     args={"org_id": repo.org_id, "session_id": session_id},
                                     meta={"session_id": session_id})
    await svc.audit.record(request, action="browser.pause", target=job_id, actor=principal.user_id,
                           org8=repo.org8, meta={"session_id": session_id})
    await svc.pubsub.publish(channel(repo.org8, "session_alert"),
                             {"session_id": session_id, "state": "paused", "job_id": job_id})
    return accepted(job_id)


def _row(row: dict[str, Any]) -> SessionRowOut:
    state = str(row.get("state") or "idle")
    return SessionRowOut(id=str(row.get("id", ""))[:64],
                         state=state if state in _STATES else "expired",  # type: ignore[arg-type]
                         profile_label=(str(row["profile_label"])[:80] if row.get("profile_label") else None),
                         proxy_bound=bool(row.get("proxy_bound")),
                         sticky_until=(int(row["sticky_until"]) if row.get("sticky_until") else None),
                         last_used_at=int(row.get("last_used_at") or 0))
