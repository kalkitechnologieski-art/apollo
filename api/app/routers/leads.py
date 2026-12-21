"""Leads — the golden consumer record (`osint_entities`) and everything derived from it.

Two things every handler here inherits and never re-checks by hand: the repo came from the
session, so a foreign id is simply absent (404, never a 403 that confirms it exists), and the
org id used in any statement is the session's, never a body field.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted, enforce_idempotency, identity,
                      profile, require_roles, tenant_repo)
from app.schemas.leads import (BulkItem, BulkStageOut, BulkStageRequest, EntityRole, LeadOut, LeadPatch,
                               LeadSearchOut, MarkCompetitorRequest, SuppressRequest, VerifyOut, VerifyRequest)
from app.services import taps as tap_flow
from app.services.arq_submit import JOB_VERIFY_CONTACT, submit_and_record
from app.services.ports import TenantRepo

router = APIRouter(prefix="/leads", tags=["leads"])

EXPORT_COLUMNS = ("id", "name", "entity_role", "consumer_score", "enrichment_stage", "crm_stage", "phone", "email",
                  "company", "pin_code", "lat", "lng", "source_tier", "confidence", "notes", "suppression_reason")

# Static paths are declared before /{id}: FastAPI matches in declaration order and the word
# `search` satisfies the id pattern.


@router.get("/search", response_model=LeadSearchOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def search(
    request: Request,
    principal: Any = Depends(identity),
    repo: TenantRepo = Depends(tenant_repo),
    q: str = Query(default="", max_length=80),
    entity_role: EntityRole | None = Query(default=None),
    min_score: int = Query(default=0, ge=0, le=100),
    enrichment_stage: int | None = Query(default=None, ge=0, le=4),
    crm_stage: str | None = Query(default=None, max_length=40),
    pin: str | None = Query(default=None, pattern=r"^\d{6}$"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> LeadSearchOut:
    filters = {"q": q, "entity_role": entity_role, "min_score": min_score or None,
               "enrichment_stage": enrichment_stage, "crm_stage": crm_stage, "pin": pin}
    total = await repo.count_entities(filters)
    rows = await repo.search_entities(filters, limit, offset)
    return LeadSearchOut(items=[_lead(r) for r in rows], limit=limit, offset=offset, total=total)


@router.post("/bulk-stage", response_model=BulkStageOut, status_code=201,
             openapi_extra=profile(PROFILE_SESSION_CSRF),
             dependencies=[Depends(enforce_idempotency)])
async def bulk_stage(request: Request, body: BulkStageRequest,
                     principal: Any = Depends(require_roles("founder", "operator")),
                     repo: TenantRepo = Depends(tenant_repo)) -> BulkStageOut:
    """Staging rows is a *write to our own schema* — no external call, so no tap.

    The tap gate sits in front of anything that leaves the building (verify, bulk enrich,
    splink, campaign lanes), which is what makes the approval surface small enough to audit.
    """
    now = int(time.time())
    rows: list[dict[str, Any]] = []
    for item in body.items:
        rows.append({"id": _entity_id(item), "name": item.name, "phone": item.phone, "email": _email(item),
                     "company": item.company, "pin_code": item.pin_code, "entity_role": item.entity_role,
                     "notes": item.notes, "source_tier": item.source_tier, "confidence": item.confidence,
                     "source_url": item.source_url, "created_at": now})
    inserted, skipped = await repo.stage_entities(rows)
    await request.app.state.svc.audit.record(request, action="leads.bulk_stage", target=body.list_id or "",
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"accepted": len(inserted), "duplicates": len(skipped)})
    return BulkStageOut(accepted=len(inserted), duplicates=len(skipped),
                        item_ids=[str(r["id"]) for r in inserted][:500])


@router.post("/verify", response_model=VerifyOut, status_code=202, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def verify(request: Request, body: VerifyRequest,
                 principal: Any = Depends(require_roles("founder", "operator")),
                 repo: TenantRepo = Depends(tenant_repo)) -> VerifyOut:
    """Contact verification is metered by third parties, so it spends: tap first, then 202."""
    svc = request.app.state.svc
    payload: dict[str, Any] = {"ids": body.ids, "channels": body.channels}
    await tap_flow.require_tap(request, svc, repo, actor=principal.user_id, action="leads.verify",
                              path="/api/v1/leads/verify", body=payload, lane="manual",
                              note=f"verify {len(body.ids)} contacts")
    job_id = await submit_and_record(svc, JOB_VERIFY_CONTACT, org8=repo.org8, kind=JOB_VERIFY_CONTACT,
                                     args={"ids": body.ids, "channels": body.channels, "org_id": repo.org_id},
                                     meta={"count": len(body.ids)})
    answer = accepted(job_id)
    return VerifyOut(job_id=answer.job_id, status_url=answer.status_url, requested=len(body.ids))


@router.get("/export", response_class=Response, openapi_extra=profile(PROFILE_SESSION_READ))
async def export(
    request: Request,
    principal: Any = Depends(identity),
    repo: TenantRepo = Depends(tenant_repo),
    fmt: str = Query(default="csv", pattern=r"^(csv|jsonl)$"),
    limit: int = Query(default=5_000, ge=1, le=5_000),
    entity_role: EntityRole | None = Query(default=None),
) -> Response:
    """Read-only, but it leaves the building — capped and audited for exactly that reason."""
    filters = {"entity_role": entity_role}
    rows = await repo.search_entities(filters, limit, 0)
    stamp = int(time.time())
    if fmt == "jsonl":
        from app.services.taps import canonical_json  # noqa: PLC0415

        text = "".join(canonical_json({k: r.get(k) for k in EXPORT_COLUMNS}) + "\n" for r in rows)
        media, name = "application/x-ndjson", f"leads-{stamp}.jsonl"
    else:
        text = _csv(rows)
        media, name = "text/csv", f"leads-{stamp}.csv"
    await request.app.state.svc.audit.record(request, action="leads.export", actor=principal.user_id,
                                             org8=repo.org8, meta={"rows": len(rows), "format": fmt})
    return Response(content=text, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "X-Rows": str(len(rows)), "Cache-Control": "no-store"})


@router.get("/{entity_id}", response_model=LeadOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def get_lead(request: Request, entity_id: str, principal: Any = Depends(identity),
                   repo: TenantRepo = Depends(tenant_repo)) -> LeadOut:
    row = await repo.get_entity(entity_id)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found.")
    return _lead(row)


@router.patch("/{entity_id}", response_model=LeadOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def patch_lead(request: Request, entity_id: str, body: LeadPatch,
                     principal: Any = Depends(require_roles("founder", "operator")),
                     repo: TenantRepo = Depends(tenant_repo)) -> LeadOut:
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    if "email" in patch:
        patch["email"] = str(patch["email"]).lower()
    role = patch.get("entity_role")
    if role is not None and role != "suppressed":
        # The outreach gate refuses on `suppression_reason`, not on `entity_role`, so a lead moved back
        # to consumer while still carrying a reason would look active and never send. `update_entity`
        # only writes keys it is given, and the comprehension above drops None, so this is the one
        # place the clear can be expressed.
        patch["suppression_reason"] = None
    if not patch:
        raise ApiError(422, ErrorCode.INVALID_BODY, "Nothing to change.")
    row = await repo.update_entity(entity_id, patch)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found.")
    await request.app.state.svc.audit.record(request, action="leads.patch", target=entity_id,
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"fields": sorted(patch)})
    return _lead(row)


@router.post("/{entity_id}/suppress", response_model=LeadOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def suppress_lead(request: Request, entity_id: str, body: SuppressRequest,
                        principal: Any = Depends(require_roles("founder", "operator")),
                        repo: TenantRepo = Depends(tenant_repo)) -> LeadOut:
    """Blacklist and restore in one named action.

    This exists beside the generic patch because suppressing is the one lead edit that stops money:
    it is the quench the WhatsApp and cold-email lanes check before they read a counter. Giving it its
    own path means the audit log carries `leads.suppress` with a reason, rather than a field list that
    happens to contain `entity_role`.
    """
    # Restoring names the role the lead returns to, because `entity_role` is NOT NULL and no default
    # here is the tenant's truth — a rival wrongly suppressed comes back as a competitor, not a
    # consumer. The reason always goes to NULL, which is what actually releases the outreach gate.
    patch = ({"entity_role": body.restore_role, "suppression_reason": None} if body.undo
             else {"entity_role": "suppressed", "suppression_reason": body.reason})
    row = await repo.update_entity(entity_id, patch)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found.")
    await request.app.state.svc.audit.record(request, action="leads.unsuppress" if body.undo
                                             else "leads.suppress", target=entity_id,
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"reason": body.reason[:64]})
    return _lead(row)


@router.post("/{entity_id}/mark-competitor", response_model=LeadOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def mark_competitor(request: Request, entity_id: str, body: MarkCompetitorRequest,
                          principal: Any = Depends(require_roles("founder", "operator")),
                          repo: TenantRepo = Depends(tenant_repo)) -> LeadOut:
    """The consumer/competitor split is the one classification that must be a human decision:
    a rival wrongly scored as a consumer ends up in a campaign."""
    row = await repo.promote_to_competitor(entity_id, body.reason)
    if row is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found.")
    if body.watch:
        await repo.add_competitor({"id": f"cw_{new_id()[:18]}", "name": str(row.get("name", "")),
                                   "domain": None, "handle": None, "watch_reason": body.reason[:400],
                                   "created_at": int(time.time())})
    await request.app.state.svc.audit.record(request, action="leads.mark_competitor", target=entity_id,
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"watch": body.watch})
    return _lead(row)


# --------------------------------------------------------------------------------------


def _email(item: BulkItem) -> str | None:
    return str(item.email).lower() if item.email else None


def _entity_id(item: BulkItem) -> str:
    # Deterministic per (name, phone, email): a re-run of the same upload must not create a second
    # golden record. `new_id()` here would make every retry a duplicate cluster.
    from app.core.security import sha256_hex

    seed = f"{item.name}|{item.phone or ''}|{_email(item) or ''}"
    return "ent_" + sha256_hex(seed)[:20]


def _lead(row: dict[str, Any]) -> LeadOut:
    return LeadOut(
        id=str(row.get("id", ""))[:64], name=str(row.get("name", ""))[:180],
        entity_role=str(row.get("entity_role") or "consumer"),  # type: ignore[arg-type]
        consumer_score=_maybe_int(row.get("consumer_score")), enrichment_stage=int(row.get("enrichment_stage") or 0),
        crm_stage=_opt_str(row.get("crm_stage"), 40), espo_lead_id=_opt_str(row.get("espo_lead_id"), 64),
        phone=_opt_str(row.get("phone"), 32), email=_opt_str(row.get("email"), 160),
        company=_opt_str(row.get("company"), 160), pin_code=_opt_str(row.get("pin_code"), 6),
        lat=_maybe_float(row.get("lat")), lng=_maybe_float(row.get("lng")),
        source_tier=_opt_str(row.get("source_tier"), 32), confidence=_maybe_int(row.get("confidence")),
        notes=_opt_str(row.get("notes"), 4000),
        suppression_reason=_opt_str(row.get("suppression_reason"), 64),
        updated_at=int(row.get("updated_at") or 0),
    )


def _opt_str(value: Any, limit: int) -> str | None:
    if value is None or value == "":
        return None
    return str(value)[:limit]


def _maybe_int(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _maybe_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _csv(rows: list[dict[str, Any]]) -> str:
    def cell(value: Any) -> str:
        text = "" if value is None else str(value)
        if any(ch in text for ch in ',"\n\r'):
            # A lead note containing a quote must not be able to add columns to a spreadsheet.
            return '"' + text.replace('"', '""') + '"'
        return text

    lines = [",".join(EXPORT_COLUMNS)]
    lines += [",".join(cell(row.get(column)) for column in EXPORT_COLUMNS) for row in rows]
    return "\r\n".join(lines) + "\r\n"
