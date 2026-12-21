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

import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.errors import REQUEST_ID_STATE
from app.deps import PROFILE_PUBLIC, profile, services_of
from app.schemas.ops import HealthOut
from app.services.bootstrap import probe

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


def _state(started: bool, serviceable: bool) -> str:
    """`starting` until the lifespan finished, then `live` or `degraded`. No fourth word."""
    if not started:
        return "starting"
    return "live" if serviceable else "degraded"
