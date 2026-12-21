"""Map lane: India PIN-level geocoding joined to this tenant's live consumer counts.

The PIN file is a read-only SQLite blob that may legitimately be absent on a fresh box, so the
route answers `ready: false` with the tenant counts still attached rather than failing a console
panel. Coordinates come from the geocoder, never from a tenant row the client supplied.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.deps import PROFILE_SESSION_READ, identity, profile, tenant_repo
from app.schemas.ops import MapOut, PinOut
from app.services.ports import TenantRepo

router = APIRouter(prefix="/map", tags=["map"])


@router.get("/india", response_model=MapOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def india(request: Request, principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                pin: str | None = Query(default=None, pattern=r"^\d{6}$"),
                q: str | None = Query(default=None, min_length=2, max_length=60),
                limit: int = Query(default=400, ge=1, le=2_000)) -> MapOut:
    svc = request.app.state.svc
    counts = {str(r.get("pin")): int(r.get("leads") or 0) for r in await repo.pin_counts()}
    if pin:
        located = svc.pins.lookup(pin)
        return MapOut(ready=svc.pins.ready, pins=[x for x in (_pin(located, counts),) if x],
                      total_leads=sum(counts.values()))
    if q:
        rows = svc.pins.search(q, min(limit, 200))
        return MapOut(ready=svc.pins.ready, pins=[x for x in (_pin(r, counts) for r in rows) if x],
                      total_leads=sum(counts.values()),
                      note="" if svc.pins.ready else "the place index is not installed on this host")
    # A lead row can carry anything in pin_code; only a real 6-digit PIN reaches the response
    # model, so a dirty write upstream degrades the map instead of failing the request.
    usable = {c: n for c, n in counts.items() if c.isdigit() and len(c) == 6}
    pins: list[PinOut] = []
    for code, leads in sorted(usable.items(), key=lambda kv: kv[1], reverse=True)[:limit]:
        located = svc.pins.lookup(code) or {}
        pins.append(_pin({**located, "pin": code}, counts, leads=leads))  # type: ignore[arg-type]
    return MapOut(ready=svc.pins.ready, pins=pins, total_leads=sum(counts.values()))


def _pin(row: dict[str, Any] | None, counts: dict[str, int],
         leads: int | None = None) -> PinOut | None:
    if not row:
        return None
    code = str(row.get("pin", ""))[:6]
    if not (code.isdigit() and len(code) == 6):
        return None
    return PinOut(pin=code, district=_text(row.get("district"), 80), state=_text(row.get("state"), 80),
                  region=_text(row.get("region"), 40), lat=_num(row.get("lat")), lng=_num(row.get("lng")),
                  leads=int(leads if leads is not None else counts.get(code, 0)))


def _text(value: Any, limit: int) -> str | None:
    return str(value)[:limit] if value else None


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None
