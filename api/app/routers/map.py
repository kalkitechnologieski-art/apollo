"""Map lane: India PIN-level geocoding joined to this tenant's live consumer counts.

The PIN file is a read-only SQLite blob that may legitimately be absent on a fresh box, so the
route answers `ready: false` with the tenant counts still attached rather than failing a console
panel. Coordinates come from the geocoder, never from a tenant row the client supplied.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.db import to_epoch
from app.deps import PROFILE_SESSION_READ, identity, profile, tenant_repo
from app.schemas.ops import MapOut, MapSignalOut, MapSignalsOut, PinOut
from app.services.contactable_map_gate import classify_row, micro_offset, passes_map_gate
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


@router.get("/signals", response_model=MapSignalsOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def signals(principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                  platform: str | None = Query(default=None, max_length=32),
                  signal_type: str | None = Query(default=None, pattern=r"^(comment|review|hiring)$"),
                  hours: int = Query(default=24, ge=1, le=168),
                  min_score: int | None = Query(default=None, ge=0, le=100),
                  pin_code: str | None = Query(default=None, pattern=r"^\d{6}$"),
                  strict_both: bool = Query(default=False),
                  limit: int = Query(default=600, ge=1, le=2000)) -> MapSignalsOut:
    """Live Signal Map snapshot (blueprint §3.3a): geocoded contactable signals for this org, newest first.

    Enforces the Contactable-Only Map Gate: ``HANDLE_ONLY`` rows never blink on the map, and when
    ``strict_both=True`` only ``DUAL_GOLD`` rows (valid email AND WhatsApp-ready phone) are returned.
    Each lead gets a stable micro-offset derived from its entity id so nearby pins remain clickable.
    """
    rows = await repo.map_signals(platform=platform, signal_type=signal_type, hours=hours,
                                  min_score=min_score, pin_code=pin_code,
                                  strict_both=strict_both, limit=limit)
    items = [m for m in (_map_signal(row, strict_both=strict_both) for row in rows) if m is not None]
    return MapSignalsOut(items=items, total=len(items), hours=hours, generated_at=int(time.time()),
                         note="" if items else "No contactable geocoded signals match these filters yet.")


def _map_signal(row: dict[str, Any], *, strict_both: bool = False) -> MapSignalOut | None:
    lat, lng = _num(row.get("lat")), _num(row.get("lng"))
    if lat is None or lng is None:
        return None
    contact = classify_row(row)
    if not passes_map_gate(contact.tier, strict_both=strict_both):
        return None
    entity_id = str(row.get("entity_id") or "")
    dy, dx = micro_offset(entity_id)
    kind = str(row.get("signal_type") or "comment")
    body = str(row.get("body") or row.get("headline") or "").strip()
    bits = [str(b) for b in (row.get("job_title"), row.get("salary_band"),
                             (f"{float(row['rating_stars']):.1f}★" if row.get("rating_stars") is not None else None))
            if b]
    summary = " • ".join(bits) or str(row.get("headline") or "")[:280]
    phone = row.get("whatsapp_e164") or row.get("phone_e164") or row.get("phone")
    return MapSignalOut(
        signal_id=str(row.get("id") or ""), entity_id=entity_id,
        signal_type=kind if kind in ("comment", "review", "hiring") else "comment",
        platform=str(row.get("platform") or "")[:32], signal_kind=str(row.get("signal_kind") or "")[:48],
        name=str(row.get("name") or "")[:180], company=_text(row.get("company"), 160),
        phone=_text(phone, 32), email=_text(row.get("email"), 160),
        pin_code=_text(row.get("pin_code"), 6),
        lat=round(lat + dy, 5), lng=round(lng + dx, 5),
        score=int(row.get("consumer_score") or 0), entity_role=str(row.get("entity_role") or "consumer")[:16],
        crm_stage=_text(row.get("crm_stage"), 40), espo_lead_id=_text(row.get("espo_lead_id"), 64),
        signal_text=body[:400], extracted_summary=summary[:280],
        source_url=str(row.get("source_url") or "")[:500],
        captured_at=int(to_epoch(row.get("collected_at")) or 0),
        rating_stars=(float(row["rating_stars"]) if row.get("rating_stars") is not None else None),
        job_title=_text(row.get("job_title"), 180), salary_band=_text(row.get("salary_band"), 100),
        contact_tier=contact.tier, email_ready=contact.email_ready,
        wa_ready=contact.wa_ready, contact_badge=contact.badge)


def _micro_offset(entity_id: str) -> tuple[float, float]:
    return micro_offset(entity_id)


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
