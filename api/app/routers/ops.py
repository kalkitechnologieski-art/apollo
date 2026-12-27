"""`GET /ops/health` — the one route that must answer without a session.

The container orchestrator curls this path and treats anything but HTTP 200 as "not serviceable", so
the status code carries the whole decision and the body exists for the human who arrives five minutes
later. Two properties are enforced here, and the contract test keeps them enforced:

* **200 only when the process can actually serve.** The control plane answers as `kalki_api` and redis
  backs idempotency, the replay guard, job status and every SSE fan-out. Either one down means a
  request that looks accepted may not be, so the answer is 503 with a named degradation. What is *not*
  allowed to gate is the tenant pools (they open per request, by design), the place-name index (an
  optional read-only file) or the queue worker's beat (another daemon; restarting this container would
  not restart that one and coupling the two turns one incident into a restart storm).
* **Nothing secret-shaped, ever.** The body is built from `Settings.safe_dump()` and from a fixed
  vocabulary of names. No driver message, no host, no port, no DSN, no SQL fragment reaches it: a
  health response is the single most widely read and most often screenshotted thing this service emits,
  and it is served to an unauthenticated caller.
"""

from __future__ import annotations

import json

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from app.core.errors import REQUEST_ID_STATE
from app.deps import (PROFILE_ADMIN, PROFILE_PUBLIC, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, identity, profile,
                      require_control_role, services_of, tenant_repo)
from app.schemas.ops import (AiStatusOut, DemandAnalyticsOut, HealthOut, NotificationReadRequest,
                             NotificationsPage, OpsCounterDay, OpsCountersOut)
from app.services.bootstrap import probe
from app.services.ports import TenantRepo

router = APIRouter(prefix="/ops", tags=["ops"])

# The build this process is running, as `/ops/health` reports it. Declared here rather than in
# `app/main.py` because the health route is its only reader and `main` imports this module — the
# version must not arrive through a cycle.
VERSION = "1"

# A probe must never be the reason a healthcheck times out.
PROBE_TIMEOUT_S = 2.0
# `ok` is decided by exactly these two; everything else in `checks` is reporting.
_GATING = ("control", "redis")


@router.get("/health", response_model=HealthOut, openapi_extra=profile(PROFILE_PUBLIC))
async def health(request: Request) -> Any:
    """Live state, in the contract's own shape. Never raises on a dependency being down."""
    svc = services_of(request)
    checks = await probe(svc, timeout_s=PROBE_TIMEOUT_S)
    serviceable = all(checks.get(name) == "up" for name in _GATING)
    state = _state(svc.started, serviceable)
    dump = svc.settings.safe_dump()
    limits = dict(dump["limits"])
    limits.update({
        "request_body_limit": svc.settings.request_body_limit,
        "bulk_body_limit": svc.settings.bulk_body_limit,
        "control_pool_max": svc.settings.control_pool_max,
        "tenant_pool_max": svc.settings.tenant_pool_max,
        "access_ttl_s": svc.settings.access_ttl_s,
        "refresh_ttl_s": svc.settings.refresh_ttl_s,
        "uptime_s": int(max(0.0, time.time() - svc.started_at)) if svc.started_at else 0,
    })
    body = HealthOut(ok=serviceable, state=state, version=VERSION,
                     request_id=str(getattr(request.state, REQUEST_ID_STATE, "00000000")),
                     checks=checks, limits=limits)
    if serviceable and state == "live":
        return body
    # Same object, different verdict: an operator reading the response sees which side is missing, and
    # the orchestrator sees the non-200. FastAPI passes a raw Response straight through.
    return JSONResponse(status_code=503, content=body.model_dump())


#: The send window, the counter rows and the operator's reading of "today" are IST. A fixed offset
#: is deliberate: India has no DST, and a tz database lookup in a request path is a dependency on a
#: file that may be absent from a slim image.
IST = timezone(timedelta(hours=5, minutes=30))


@router.get("/counters", response_model=OpsCountersOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def counters(request: Request, repo: TenantRepo = Depends(tenant_repo),
                   days: int = Query(default=1, ge=1, le=31)) -> OpsCountersOut:
    """The console's daily funnel, for the last `days` IST days (newest first).

    `approvals_pending` is a snapshot of the live queue, repeated on every day row because a client
    that renders only `items[0]` must still see it; it is deliberately excluded from `totals`, where
    a sum of daily snapshots would be a number nobody could act on.
    """
    today = datetime.now(IST).date()
    first = today - timedelta(days=days - 1)
    since = datetime.combine(first, datetime.min.time(), tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)
    stored = {str(row.get("day")): row for row in await repo.ops_counters(since)}
    pending = await repo.pending_approvals()
    items: list[OpsCounterDay] = []
    for offset in range(days):
        day = (today - timedelta(days=offset)).isoformat()
        row = {key: value for key, value in (stored.get(day) or {}).items() if key != "day"}
        items.append(OpsCounterDay(day=day, approvals_pending=pending, **row))
    totals: dict[str, int] = {}
    for item in items:
        for name, value in item.model_dump().items():
            if name in ("day", "approvals_pending"):
                continue
            totals[name] = totals.get(name, 0) + int(value)
    totals["approvals_pending"] = pending
    return OpsCountersOut(items=items, totals=totals, days=days, generated_at=int(time.time()))



@router.get("/demand-analytics", response_model=DemandAnalyticsOut,
           openapi_extra=profile(PROFILE_SESSION_READ))
async def demand_analytics(request: Request, repo: TenantRepo = Depends(tenant_repo),
                           days: int = Query(default=7, ge=1, le=31)) -> DemandAnalyticsOut:
    """Windowed demand picture: volume, mix, deterministic intent tiers,
    contactability and capture quality, with the previous-window trend."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    since = now - timedelta(days=days)
    data = await repo.demand_analytics(since, since - timedelta(days=days))
    return DemandAnalyticsOut(window_days=days, generated_at=int(time.time()), **data)


@router.get("/notifications", response_model=NotificationsPage,
           openapi_extra=profile(PROFILE_SESSION_READ))
async def notifications(request: Request, repo: TenantRepo = Depends(tenant_repo),
                        limit: int = Query(default=20, ge=1, le=50)) -> NotificationsPage:
    """Bell feed: newest first. Server digests are hourly LLM-written prime
    items; per-job stream events are batched client-side (see web bell)."""
    data = await repo.list_notifications(limit)
    return NotificationsPage(**data)


@router.post("/notifications/read", openapi_extra=profile(PROFILE_SESSION_CSRF))
async def notifications_read(request: Request, body: NotificationReadRequest,
                             principal: Any = Depends(identity),
                             repo: TenantRepo = Depends(tenant_repo)) -> dict[str, Any]:
    """Ack notifications: all unread, or the given ids."""
    updated = await repo.mark_notifications_read(None if body.all else body.ids)
    return {"updated": updated}


@router.post("/notifications/ai-status", response_model=AiStatusOut,
           openapi_extra=profile(PROFILE_SESSION_CSRF))
async def notifications_ai_status(request: Request,
                                  principal: Any = Depends(identity),
                                  repo: TenantRepo = Depends(tenant_repo)) -> AiStatusOut:
    """Instant whole-platform status: live facts -> one soft LLM call ->
    Hinglish pointer notification with exact numbers (template fallback,
    number-guarded). Identical facts within 5 minutes return the cached
    notification instead of spending another LLM call."""
    import hashlib as _hashlib

    from app.services.ai_status import compose_ai_status

    facts = await repo.status_facts()
    dedupe_key = "ai-status:" + _hashlib.sha256(
        json.dumps(facts, sort_keys=True).encode("utf-8")).hexdigest()[:32]
    recent = await repo.find_recent_notification(dedupe_key)
    if recent:
        return AiStatusOut(id=str(recent["id"]), title_hi=str(recent["title_hi"]),
                           body_hi=str(recent["body_hi"]), source="cache",
                           prime=bool(recent.get("prime")), facts=facts)
    title, body, source = compose_ai_status(facts)
    nid = await repo.insert_notification("ai_status", title, body, False, dedupe_key)
    return AiStatusOut(id=nid, title_hi=title, body_hi=body, source=source,
                       prime=False, facts=facts)


@router.post("/canary-probe", openapi_extra=profile(PROFILE_ADMIN))
async def canary_probe(request: Request, principal: Any = Depends(require_control_role())) -> Any:
    """Live canary: dependency probes in the health shape, admin-gated.

    Same gating rule as /health (control + redis decide), but authenticated so
    an operator can distinguish "the process is up" from "the datastores it
    would actually use are up" before shipping a change.
    """
    svc = services_of(request)
    checks = await probe(svc, timeout_s=PROBE_TIMEOUT_S)
    serviceable = all(checks.get(name) == "up" for name in _GATING)
    body = {
        "ok": serviceable,
        "checks": checks,
        "probed_at": int(time.time()),
        "request_id": str(getattr(request.state, REQUEST_ID_STATE, "00000000")),
    }
    if serviceable:
        return body
    return JSONResponse(status_code=503, content=body)


@router.post("/splink-run", openapi_extra=profile(PROFILE_ADMIN))
async def splink_run(request: Request, principal: Any = Depends(require_control_role())) -> Any:
    """Entity-resolution run trigger: mounted honestly, engine not installed.

    Splink is not part of this deployment (see CONTRACT); the nightly SQL
    dedupe in the worker remains authoritative. Answering 503 with a named
    code beats a 404 that reads as 'route missing' during incident triage.
    """
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": "splink_not_configured",
                "message": "Splink entity-resolution is not installed on this deployment; "
                           "the nightly dedupe remains authoritative.",
                "request_id": str(getattr(request.state, REQUEST_ID_STATE, "00000000")),
            }
        },
    )


def _state(started: bool, serviceable: bool) -> str:
    """`starting` until the lifespan finished, then `live` or `degraded`. No fourth word."""
    if not started:
        return "starting"
    return "live" if serviceable else "degraded"
