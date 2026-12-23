"""CRM lane: the inbound webhook, plus the two reads a console needs to trust its link.

Inbound authentication is the HMAC over the *raw* bytes, so the body is read before pydantic ever
sees it — a re-serialised JSON body is not byte-stable and would fail on the first key-order
change upstream. The org a webhook writes into comes from the server-side route lookup, never from
the payload: a signed body that names another tenant is still just its own tenant's row.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import (PROFILE_SIGNED, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted, identity, profile,
                      read_body, require_roles, services_of, tenant_repo)
from app.schemas.common import JobAccepted
from app.schemas.ops import CrmReconcileRequest, CrmSyncRequest, CrmWebhookPayload
from app.services import taps as tap_flow
from app.services.arq_submit import JOB_CRM_SYNC_RECONCILE, submit_and_record
from app.services.espocrm_sync import reject_replay, verify_inbound
from app.services.ports import TenantRepo
from app.services.redis_store import channel

router = APIRouter(tags=["crm"])
webhook_router = APIRouter(tags=["crm"])

_LEAD_EVENTS = {"lead.created", "lead.updated", "entity.updated"}
_APPLIED = "applied"


@router.get("/crm/status", response_model=dict, openapi_extra=profile(PROFILE_SESSION_READ))
async def crm_status(request: Request, principal: Any = Depends(identity),
                     repo: TenantRepo = Depends(tenant_repo)) -> dict[str, Any]:
    """One cheap upstream probe, neutralised. Answers "is my link alive", not "what did the CRM say"."""
    return await services_of(request).crm.probe(repo.org8)


@router.get("/crm/changes", response_model=dict, openapi_extra=profile(PROFILE_SESSION_READ))
async def crm_changes(request: Request, principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                      since: int = Query(ge=1_600_000_000, le=2_200_000_000),
                      limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    rows = await services_of(request).crm.list_updated(repo.org8, since=since, limit=limit)
    return {"count": len(rows), "since": since,
            "items": [{"id": str(r.get("id", ""))[:64], "stage": str(r.get("status", ""))[:40],
                       "modified_at": int(r.get("modifiedAt") or 0)} for r in rows[:limit]]}


@router.post("/crm/sync", response_model=JobAccepted, status_code=202, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def crm_sync(request: Request, body: CrmSyncRequest,
                   principal: Any = Depends(require_roles("founder", "operator")),
                   repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    """Pull-only. A sync writes to our schema; it never touches the CRM, so no tap is needed."""
    svc = services_of(request)
    since = int(body.since or (time.time() - 86_400))
    job_id = await submit_and_record(svc, JOB_CRM_SYNC_RECONCILE, org8=repo.org8,
                                    kind=JOB_CRM_SYNC_RECONCILE,
                                    args={"org_id": repo.org_id, "since": since, "limit": body.limit},
                                    meta={"since": since})
    await svc.audit.record(request, action="crm.sync", target=job_id, actor=principal.user_id, org8=repo.org8,
                           meta={"since": since, "limit": body.limit})
    return accepted(job_id)


@router.post("/crm/reconcile", response_model=JobAccepted, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def crm_reconcile(request: Request, body: CrmReconcileRequest,
                        principal: Any = Depends(require_roles("founder")),
                        repo: TenantRepo = Depends(tenant_repo)) -> JobAccepted:
    """`dry_run` is the default and the only un-tapped mode.

    A real reconcile pushes stage changes outward, which is a write to a system of record other
    people read — so it is a staged operation, and the capability is handed to the job so the
    worker can act on the same approval the owner gave.
    """
    svc = services_of(request)
    payload: dict[str, Any] = {"scope": body.scope, "dry_run": body.dry_run}
    if not body.dry_run:
        tap = await tap_flow.require_tap(request, svc, repo, actor=principal.user_id, action="crm.sync",
                                         path="/api/v1/crm/reconcile", body=payload, lane="manual",
                                         note=f"reconcile {body.scope}")
        payload["tap_id"] = str(tap["id"])  # type: ignore[index]
    job_id = await submit_and_record(svc, JOB_CRM_SYNC_RECONCILE, org8=repo.org8,
                                    kind=JOB_CRM_SYNC_RECONCILE,
                                    args={"org_id": repo.org_id, **payload}, meta={"dry_run": body.dry_run})
    await svc.audit.record(request, action="crm.reconcile", target=job_id, actor=principal.user_id,
                           org8=repo.org8, meta=payload)
    return accepted(job_id)


@webhook_router.post("/webhooks/espocrm", response_model=dict, status_code=200,
                     openapi_extra=profile(PROFILE_SIGNED))
async def crm_webhook(request: Request) -> dict[str, Any]:
    """Machine callback: no session, no origin, but a signature and a one-time delivery id."""
    svc = services_of(request)
    raw = await read_body(request, bulk=True)
    inbound = await verify_inbound(settings_secret=svc.settings.webhook_secret,
                                  route_lookup=svc.control.webhook_route,
                                  header=request.headers.get("x-kalki-signature"), raw=raw)
    decision = await svc.limiter.webhook(inbound.org8)
    decision.raise_if_blocked(message="Webhook rate exceeded for this organisation.")
    await reject_replay(svc.dedupe, inbound.org8, inbound.delivery_id)
    payload = _payload(inbound.payload)
    org = await svc.control.find_org_by_org8(inbound.org8)
    if org is None or str(org.get("status")) != "active":
        # A suspended tenant's link keeps answering, but nothing lands in its schema.
        await svc.audit.record(request, action="crm.webhook", outcome="org_inactive", target=inbound.delivery_id,
                               org8=inbound.org8, meta={"event": payload.event})
        return {"accepted": False, "state": "org_inactive", "request_id": getattr(request.state, "request_id", "")}
    # The org is chosen by the server-side route (webhook_id -> org8), so `repo()` here is a
    # trusted binding rather than the client-selected handle the session path refuses.
    repo = await svc.tenants.repo(str(org["id"]), inbound.org8)
    state = await _apply(svc, repo, payload)
    await svc.audit.record(request, action="crm.webhook", outcome=state, target=inbound.delivery_id,
                           org8=inbound.org8, meta={"event": payload.event, "entity": payload.entity_id})
    return {"accepted": True, "state": state, "request_id": getattr(request.state, "request_id", "")}


async def _apply(svc: Any, repo: TenantRepo, payload: CrmWebhookPayload) -> str:
    if payload.event not in _LEAD_EVENTS or payload.entity_type.lower() not in ("lead", "contact", "account"):
        return "ignored"
    data = payload.data or {}
    entity_id = await repo.upsert_entity_from_crm({
        "id": f"ent_{new_id()[:20]}", "espo_lead_id": payload.entity_id[:64],
        "name": str(data.get("name", ""))[:180] or "Unnamed contact",
        "phone": (str(data.get("phone", ""))[:32] or None), "email": (str(data.get("email", "")).lower()[:160] or None),
        "company": (str(data.get("companyName", ""))[:160] or None), "crm_stage": str(data.get("status", ""))[:40],
        "payload": {k: data[k] for k in list(data)[:24]},
    })
    await repo.record_crm_mirror({"entity_id": entity_id, "espo_lead_id": payload.entity_id[:64],
                                 "payload": {"event": payload.event, "stage": str(data.get("status", ""))[:40]},
                                 "synced_at": int(time.time())})
    is_new = payload.event == "lead.created"
    await svc.pubsub.publish(channel(repo.org8, "new_consumer" if is_new else "job_update"),
                             {"entity_id": entity_id, "event": payload.event, "at": int(time.time())})
    return _APPLIED


def _payload(raw: dict[str, Any]) -> CrmWebhookPayload:
    try:
        return CrmWebhookPayload.model_validate(raw)
    except Exception as exc:
        # The signature already passed, so a shape problem is the sender's bug, not an attack.
        raise ApiError(422, ErrorCode.INVALID_BODY, "Webhook body did not match the agreed shape.") from exc
