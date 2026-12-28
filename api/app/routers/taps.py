"""The Tap Law surface.

Nothing in the API sends, publishes or spends without a consumed capability, and a capability only
exists as the output of `POST /taps/{id}/approve`. Three independent properties make that real:

* the token is an HMAC over (tap id, method, path, action, sha256 of the canonical body), so
  approving one payload cannot authorise another;
* it expires 60 seconds after approval, so an approval cannot age into a standing grant;
* the row claim is `UPDATE ... WHERE status='approved' AND claim_token IS NULL`, so a copied token
  loses the race against the first legitimate redemption at the database, not in this process.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import sha256_hex
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted, enforce_idempotency, identity,
                      profile, require_roles, services_of, tenant_repo)
from app.schemas.ops import TapConsumeRequest, TapDecisionRequest, TapOut, TapStageRequest
from app.services import taps as tap_flow
from app.services.arq_submit import JOB_TAP_EXECUTE, require_supported, submit_and_record
from app.services.ports import TenantRepo

router = APIRouter(prefix="/taps", tags=["taps"])

_DECIDABLE = ("staged",)


@router.get("", response_model=list[TapOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_taps(request: Request, principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                    status: str | None = Query(default=None,
                                              pattern=r"^(staged|pending|approved|rejected|consumed|expired)$"),
                    limit: int = Query(default=50, ge=1, le=200)) -> list[TapOut]:
    """`pending` is accepted as an alias for the DDL's `staged`; the answer always uses the DDL word."""
    return [_tap(r) for r in await repo.list_taps(status, limit)]


@router.post("", response_model=TapOut, status_code=201, openapi_extra=profile(PROFILE_SESSION_CSRF),
             dependencies=[Depends(enforce_idempotency)])
async def stage_tap(request: Request, body: TapStageRequest,
                    principal: Any = Depends(require_roles("founder", "operator")),
                    repo: TenantRepo = Depends(tenant_repo)) -> TapOut:
    """Stage an outbound operation. Staging has no side effect beyond the pending row."""
    svc = services_of(request)
    try:
        row = await tap_flow.stage(request, svc, repo, actor=principal.user_id, action=body.action, path=body.path,
                                  body=body.body, lane=body.lane, note=body.note)
    except Exception as exc:
        if "1062" in str(exc) or "Duplicate entry" in str(exc):
            raise ApiError(409, ErrorCode.CONFLICT, "An identical tap is already staged.")
        raise
    return _tap(row)


@router.post("/{tap_id}/approve", response_model=TapOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def approve_tap(request: Request, tap_id: str, body: TapDecisionRequest,
                      principal: Any = Depends(require_roles("founder")),
                      repo: TenantRepo = Depends(tenant_repo)) -> TapOut:
    """Founder only: an approval is the owner's tap, and an operator asking for it is normal."""
    svc = services_of(request)
    row = await _decidable(repo, tap_id)
    token, digest = svc.caps.issue(tap_id=tap_id, method=str(row.get("method") or "POST"),
                                  path=str(row["path"]), action=str(row["action"]), body=row.get("body") or {})
    now = int(time.time())
    updated = await repo.set_tap(tap_id, {"status": "approved", "decided_by": principal.user_id,
                                          "capability_hash": sha256_hex(token), "expires_at": now + 60,
                                          "from_status": "staged"})
    if updated is None:
        raise ApiError(409, ErrorCode.CONFLICT, "That request was already decided.")
    await svc.audit.record(request, action="tap.approve", target=tap_id, actor=principal.user_id, org8=repo.org8,
                           meta={"lane": row.get("lane"), "action": row.get("action"), "reason": body.reason,
                                 "hash": digest[:16]})
    return _tap({**updated, "capability": token})


@router.post("/{tap_id}/reject", response_model=TapOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def reject_tap(request: Request, tap_id: str, body: TapDecisionRequest,
                     principal: Any = Depends(require_roles("founder")),
                     repo: TenantRepo = Depends(tenant_repo)) -> TapOut:
    svc = services_of(request)
    await _decidable(repo, tap_id)
    updated = await repo.set_tap(tap_id, {"status": "rejected", "decided_by": principal.user_id,
                                         "capability_hash": None, "expires_at": int(time.time()),
                                         "from_status": "staged"})
    if updated is None:
        raise ApiError(409, ErrorCode.CONFLICT, "That request was already decided.")
    await svc.audit.record(request, action="tap.reject", target=tap_id, actor=principal.user_id, org8=repo.org8,
                           meta={"reason": body.reason})
    return _tap(updated)


@router.post("/{tap_id}/consume", response_model=dict, status_code=202, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def consume_tap(request: Request, tap_id: str, body: TapConsumeRequest,
                      principal: Any = Depends(identity)) -> dict[str, Any]:
    """Execute the approved thing. The capability arrives by header; nothing else authorises this.

    A CRM record write runs here because it is a sync between two of our own systems. Anything in
    a human-facing lane (`email`, `official`) is refused until the worker implements it: the
    gateway is never the thing that messages a person, and a 501 must not burn the capability.
    """
    svc = services_of(request)
    if principal.role not in ("founder", "operator"):
        raise ApiError(403, ErrorCode.FORBIDDEN, "This role cannot execute a tap.")
    repo = await principal.tenant()
    capability = (request.headers.get(tap_flow.CAPABILITY_HEADER) or "").strip()
    row = await repo.get_tap(tap_id)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Tap not found.")
    # The capability was signed over the *staged* row's method/path/action (see `approve_tap`), so
    # redemption must verify against those same three, read back from the row and never from the
    # caller. Passing the request's own path would let an approval for one endpoint authorise
    # another, and passing nothing raises before the signature is ever looked at.
    lane = str(row.get("lane") or "manual")
    if lane in tap_flow.HUMAN_LANES:
        # Checked before the capability is claimed: a 501 after redemption would burn the
        # owner's single-use approval and still execute nothing.
        require_supported(JOB_TAP_EXECUTE)
    await tap_flow.redeem(request, svc, repo, capability=capability, tap=row, body=body.body,
                          action=str(row.get("action") or ""), path=str(row.get("path") or ""))
    if lane in tap_flow.HUMAN_LANES:
        job_id = await submit_and_record(svc, JOB_TAP_EXECUTE, org8=repo.org8, kind=JOB_TAP_EXECUTE,
                                        args={"org_id": repo.org_id, "tap_id": tap_id, "lane": lane,
                                              "action": row.get("action"), "body": body.body,
                                              "capability": capability},
                                        meta={"lane": lane, "tap_id": tap_id})
        return {**accepted(job_id).model_dump(), "tap_id": tap_id, "executed_by": "worker"}
    if str(row.get("action")) == "crm.push_lead":
        ack = await svc.crm.push_lead(repo.org8, body.body, capability=capability)
        await svc.audit.record(request, action="tap.execute", target=tap_id, actor=principal.user_id,
                               org8=repo.org8, meta={"lane": lane, "crm_id": str(ack.get("id", ""))[:64]})
        return {"ok": True, "tap_id": tap_id, "executed_by": "gateway", "crm_id": str(ack.get("id", ""))[:64]}
    raise ApiError(409, ErrorCode.CONFLICT,
                   "This action runs by calling the endpoint it was staged for, with the capability header.")


async def _decidable(repo: TenantRepo, tap_id: str) -> dict[str, Any]:
    row = await repo.get_tap(tap_id)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Tap not found.")
    if str(row.get("status")) not in _DECIDABLE:
        raise ApiError(409, ErrorCode.CONFLICT, "That request was already decided.")
    if int(row.get("expires_at") or 0) <= int(time.time()):
        await repo.set_tap(tap_id, {"status": "expired", "decided_by": None, "capability_hash": None,
                                    "expires_at": int(time.time()), "from_status": "staged"})
        raise ApiError(409, ErrorCode.CAPABILITY_EXPIRED, "That request expired before it was decided.")
    return row


def _tap(row: dict[str, Any]) -> TapOut:
    capability = row.get("capability")
    return TapOut(id=str(row.get("id", ""))[:64], action=str(row.get("action", ""))[:60],
                  method=str(row.get("method") or "POST"), path=str(row.get("path", ""))[:200],
                  lane=str(row.get("lane") or "manual"), status=str(row.get("status") or "staged"),
                  body_hash=str(row.get("body_hash") or ""), size=int(row.get("size") or 0),
                  note=(str(row["note"])[:400] if row.get("note") else None),
                  requested_by=(str(row["requested_by"])[:64] if row.get("requested_by") else None),
                  decided_by=(str(row["decided_by"])[:64] if row.get("decided_by") else None),
                  created_at=int(row.get("created_at") or 0), expires_at=int(row.get("expires_at") or 0),
                  capability=str(capability)[:512] if capability else None)
