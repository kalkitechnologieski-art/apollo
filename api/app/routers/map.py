"""Map lane: India PIN-level geocoding joined to this tenant's live consumer counts.

The PIN file is a read-only SQLite blob that may legitimately be absent on a fresh box, so the
route answers `ready: false` with the tenant counts still attached rather than failing a console
panel. Coordinates come from the geocoder, never from a tenant row the client supplied.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.db import to_epoch
from app.deps import PROFILE_SESSION_READ, identity, profile, tenant_repo
from app.schemas.ops import MapAggregateOut, MapBucketOut, MapOut, MapSignalOut, MapSignalsOut, PinOut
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


@router.get("/aggregate", response_model=MapAggregateOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def aggregate(principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                    hours: int = Query(default=24, ge=1, le=168)) -> MapAggregateOut:
    """City-bucket rollup behind the map: centroid, volume, freshness, kind mix."""
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    rows = await repo.map_aggregate(since)
    buckets = [MapBucketOut(city=r["city"], state=r.get("state"), lat=r.get("lat"), lng=r.get("lng"),
                            count=r["count"], latest_at=to_epoch(r.get("latest_at")) or 0,
                            by_kind=r.get("by_kind") or {}) for r in rows]
    return MapAggregateOut(hours=hours, generated_at=int(time.time()),
                           total=sum(b.count for b in buckets), buckets=buckets)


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
    stats = {
        "dual_gold": sum(1 for m in items if m.contact_tier == "DUAL_GOLD"),
        "single_ready": sum(1 for m in items if m.contact_tier == "SINGLE_READY"),
        "hot": sum(1 for m in items if m.urgency == "HOT"),
        "active_15m": sum(1 for m in items if m.pulse_tier == "sonar"),
        "comments": sum(1 for m in items if m.signal_type == "comment"),
        "reviews": sum(1 for m in items if m.signal_type == "review"),
        "hiring": sum(1 for m in items if m.signal_type == "hiring"),
        "rera": sum(1 for m in items if m.signal_kind == "rera_project"),
        "launches": sum(1 for m in items if m.signal_kind == "company_launch"),
        "deep_enriched": sum(1 for m in items if m.enrichment_stage >= 3),
    }
    return MapSignalsOut(
        items=items,
        total=len(items),
        hours=hours,
        generated_at=int(time.time()),
        strict_both=strict_both,
        stats=stats,
        note="" if items else "No contactable geocoded signals match these filters yet.",
    )


_SOURCE_LABELS: dict[str, str] = {
    "youtube_comment": "YouTube Buyer Comment",
    "reddit_ask": "Reddit Active Ask",
    "quora_question": "Quora Buyer Question",
    "linkedin_demand": "LinkedIn B2B Demand",
    "fb_group_demand": "Facebook Group Demand",
    "telegram_demand": "Telegram Demand",
    "ats_hiring": "Active Company Hiring",
    "gbp_pain_review": "Low-Rating Pain Lead",
    "osm_construction": "Active Construction Site",
    "rera_project": "RERA New Project",
    "company_launch": "New Company Launch",
    "buyer_intent_rss": "Buyer Intent Signal",
    "enriched_consumer": "Enriched Business Lead",
    "mega_enriched": "8-Hop Verified Lead",
    "gbp_listing": "Google Business Listing",
}


def _pulse_tier(captured_at: int, now: int) -> str:
    if not captured_at:
        return "static"
    age_s = max(0, now - captured_at)
    if age_s <= 900:
        return "sonar"
    if age_s <= 14_400:
        return "pulse"
    return "static"


def _parse_dossier(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        d = raw.get("mega_dossier")
        return d if isinstance(d, dict) else {}
    try:
        import json  # noqa: PLC0415

        parsed = json.loads(str(raw))
        if isinstance(parsed, dict) and isinstance(parsed.get("mega_dossier"), dict):
            return parsed["mega_dossier"]
    except Exception:
        pass
    return {}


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
    signal_kind = str(row.get("signal_kind") or "")[:48]
    body = str(row.get("body") or row.get("headline") or "").strip()
    bits = [str(b) for b in (row.get("job_title"), row.get("salary_band"),
                             (f"{float(row['rating_stars']):.1f}★" if row.get("rating_stars") is not None else None))
            if b]
    summary = " • ".join(bits) or str(row.get("headline") or "")[:280]
    phone = row.get("whatsapp_e164") or row.get("phone_e164") or row.get("phone")
    score = int(row.get("consumer_score") or 0)
    captured_at = int(to_epoch(row.get("collected_at")) or 0)
    now = int(time.time())

    dossier = _parse_dossier(row.get("custom_fields"))
    dns_info = dossier.get("dns") if isinstance(dossier.get("dns"), dict) else {}
    raw_urg = str(dossier.get("urgency") or "").upper()
    if raw_urg in ("HOT", "WARM", "COLD"):
        urgency = raw_urg
    elif score >= 80 or contact.tier == "DUAL_GOLD":
        urgency = "HOT"
    elif score >= 60:
        urgency = "WARM"
    else:
        urgency = "COLD"

    source_label = _SOURCE_LABELS.get(signal_kind) or (
        f"Pain Review ({float(row['rating_stars']):.1f}★)"
        if row.get("rating_stars") is not None
        else f"{str(row.get('platform') or 'signal').title()} {kind.title()}"
    )

    return MapSignalOut(
        signal_id=str(row.get("id") or ""), entity_id=entity_id,
        signal_type=kind if kind in ("comment", "review", "hiring") else "comment",
        platform=str(row.get("platform") or "")[:32], signal_kind=signal_kind,
        name=str(row.get("name") or "")[:180], company=_text(row.get("company"), 160),
        phone=_text(phone, 32), email=_text(row.get("email"), 160),
        pin_code=_text(row.get("pin_code"), 6),
        city=_text(row.get("city"), 100), state=_text(row.get("state"), 100),
        lat=round(lat + dy, 5), lng=round(lng + dx, 5),
        score=score, entity_role=str(row.get("entity_role") or "consumer")[:16],
        crm_stage=_text(row.get("crm_stage"), 40), espo_lead_id=_text(row.get("espo_lead_id"), 64),
        signal_text=body[:400], extracted_summary=summary[:280],
        source_url=str(row.get("source_url") or "")[:500],
        source_label=source_label[:64],
        captured_at=captured_at,
        rating_stars=(float(row["rating_stars"]) if row.get("rating_stars") is not None else None),
        job_title=_text(row.get("job_title"), 180), salary_band=_text(row.get("salary_band"), 100),
        contact_tier=contact.tier, email_ready=contact.email_ready,
        wa_ready=contact.wa_ready, contact_badge=contact.badge,
        scenario_id=_text(dossier.get("scenario_id"), 24),
        scenario_label=_text(dossier.get("scenario_label"), 120),
        family=_text(dossier.get("family"), 40),
        urgency=urgency,  # type: ignore[arg-type]
        pulse_tier=_pulse_tier(captured_at, now),  # type: ignore[arg-type]
        ai_opener=_text(dossier.get("ai_opener"), 220),
        dns_mx=(bool(dns_info.get("has_mx")) if "has_mx" in dns_info else None),
        holehe_hits=int(dossier.get("holehe_hits") or 0),
        carrier=_text(dossier.get("carrier"), 40),
        identity_score=int(dossier.get("identity_score") or 0),
        enrichment_stage=int(row.get("enrichment_stage") or 0),
    )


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
