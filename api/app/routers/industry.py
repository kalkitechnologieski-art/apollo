"""The industry surface: which surfaces this tenant watches, and what a lead looks like in their vertical.

This is the multi-vertical configuration lane of CONTRACT §5 — the part that makes "many industries,
one build" a setting rather than a release. Four tables behind it, one chain through them:

    industry_packs -> signal_playbooks -> signal_rules -> osint_signals

The client owns the first two. The third is *derived* (`POST /org/playbooks/reconcile` rewrites it),
and the fourth belongs to the collectors. Nothing in this module fetches, sends, publishes, spends or
provisions anything: it declares what is worth looking at, and how often, and stops there. Collection
itself stays with the worker, which reads `signal_rules` and never a playbook.

Two rules this file is written around:

* **The org id comes from the session.** Every handler takes `Depends(tenant_repo)`, so `org_id` is the
  uuid in the verified session and `org8` names the schema. No body field, query parameter or header
  selects a tenant, so an id from elsewhere simply resolves to no row and the answer is 404 — never a
  403 that confirms the id exists.
* **A refusal names the field.** The bounds live in `schemas/industry.py` (mirroring every CHECK in
  `db/tenant/002-signals-industry.sql`), and `tenant_store._ddl_refusal` is the backstop for the
  refusals a body cannot express. Neither is allowed to reach the client as a 500.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, enforce_idempotency, identity, profile,
                      require_roles, tenant_repo)
from app.schemas.industry import (DerivedRuleOut, FieldDefOut, FieldsPut, FootprintMetricsOut, FootprintOut,
                                  FootprintPatch, FootprintPost, MetricPointOut, MetricSeriesOut, PackCreate,
                                  PackOut, PackPatch, PlaybookCreate, PlaybookOut, PlaybookPatch, ReconcileOut)
from app.services.ports import TenantRepo

router = APIRouter(tags=["industry"])

# `signal_rules` has no column that says "I came from a playbook", so the derived name carries it:
# `pb|<platform>|<signal_kind>|<8 hex of the pack code>`. The prefix is what `reconcile` recognises as
# its own, and the 8 hex characters are why the name stays inside `chk_rule_name` (1..120) for the
# longest platform and kind the schema can hold (32 + 48) and the longest pack code (48).
RULE_PREFIX = "pb|"
RULE_NAME_HASH = 8

# A config read is bounded, not paged: nobody scrolls past a few hundred rows of switches, and an
# unbounded read of a tenant table on this box is a load spike waiting to happen.
_MAX_ROWS = 500
_WRITE_ROLES = ("founder", "operator")


# ---- industry packs ----------------------------------------------------------------------------


@router.get("/org/packs", response_model=list[PackOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_packs(request: Request, principal: Any = Depends(identity),
                     repo: TenantRepo = Depends(tenant_repo)) -> list[PackOut]:
    """Every vertical this tenant sells into, with the lead shape each one declares."""
    return [PackOut.model_validate(r) for r in await repo.list_packs()]


@router.post("/org/packs", response_model=PackOut, status_code=201,
             openapi_extra=profile(PROFILE_SESSION_CSRF), dependencies=[Depends(enforce_idempotency)])
async def create_pack(request: Request, body: PackCreate,
                      principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                      repo: TenantRepo = Depends(tenant_repo)) -> PackOut:
    """Add a vertical. A pack is inert until a playbook points at it, so nothing here starts a crawl."""
    if await repo.get_pack(body.code):
        # A code that exists is a conflict, and the same answer for a code owned by another tenant
        # would be a leak — that one resolves to nothing above and is simply allowed.
        raise ApiError(409, ErrorCode.CONFLICT, "This tenant already has a pack with that code.",
                       details={"field": "code"})
    if body.is_default:
        _refuse_second_default(await repo.list_packs())
    row = {"id": new_id(), "code": body.code, "label": body.label, "family": body.family, "icp": body.icp,
           "weights": body.weights, "lexicon": body.lexicon, "is_default": body.is_default,
           "enabled": body.enabled, "notes": body.notes}
    stored = await repo.insert_pack(row)
    await request.app.state.svc.audit.record(request, action="industry.pack_add", target=str(row["id"]),
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"code": body.code, "family": body.family})
    return PackOut.model_validate(stored)


@router.patch("/org/packs", response_model=PackOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def patch_pack(request: Request, body: PackPatch,
                     principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                     repo: TenantRepo = Depends(tenant_repo)) -> PackOut:
    """Edit a pack by `code` — the key the console and the seed both use. `code` itself never changes."""
    pack = await repo.get_pack(body.code)
    if pack is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Industry pack not found.")
    if body.is_default:
        _refuse_second_default(await repo.list_packs(), keep=str(pack["id"]))
    patch = body.model_dump(exclude_unset=True, exclude={"code"})
    if not patch:
        return PackOut.model_validate(pack)
    updated = await repo.update_pack(str(pack["id"]), patch) or await repo.get_pack(body.code)
    if updated is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Industry pack not found.")
    await request.app.state.svc.audit.record(request, action="industry.pack_edit", target=str(pack["id"]),
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"code": body.code, "fields": sorted(patch)})
    return PackOut.model_validate(updated)


# ---- signal playbooks ---------------------------------------------------------------------------


@router.get("/org/packs/{pack_code}/playbooks", response_model=list[PlaybookOut],
            openapi_extra=profile(PROFILE_SESSION_READ))
async def list_pack_playbooks(request: Request, pack_code: str, principal: Any = Depends(identity),
                              repo: TenantRepo = Depends(tenant_repo)) -> list[PlaybookOut]:
    """The switches for one pack: platform × signal kind, with each one's cadence and ceiling."""
    pack = await repo.get_pack(pack_code)
    if pack is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Industry pack not found.")
    return [PlaybookOut.model_validate(r) for r in await repo.list_playbooks(str(pack["id"]))]


@router.post("/org/playbooks", response_model=PlaybookOut, status_code=201,
             openapi_extra=profile(PROFILE_SESSION_CSRF), dependencies=[Depends(enforce_idempotency)])
async def create_playbook(request: Request, body: PlaybookCreate,
                          principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                          repo: TenantRepo = Depends(tenant_repo)) -> PlaybookOut:
    """Turn a switch on for this pack. `CONTRACT §5` lists the read and the patch; a switch a client
    cannot add would make the surface seed-only, so the create path is declared here too."""
    pack = await repo.get_pack(body.pack_code)
    if pack is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Industry pack not found.")
    platform = body.platform.lower()
    for existing in await repo.list_playbooks(str(pack["id"])):
        if str(existing["platform"]).lower() == platform and str(existing["signal_kind"]).lower() == \
                body.signal_kind.lower():
            raise ApiError(409, ErrorCode.CONFLICT,
                           "This pack already watches that platform for that signal kind.",
                           details={"field": "signal_kind", "constraint": "uq_playbook"})
    row = {"id": new_id(), "pack_id": str(pack["id"]), "pack_code": body.pack_code, "platform": platform,
           "signal_kind": body.signal_kind.lower(), "selector_text": body.selector_text,
           "params": body.params, "tier_policy": body.tier_policy, "enabled": body.enabled,
           "weight": body.weight, "poll_interval_minutes": body.poll_interval_minutes,
           "daily_entity_cap": body.daily_entity_cap, "review_state": "active",
           "created_by": principal.user_id}
    stored = await repo.insert_playbook(row)
    await request.app.state.svc.audit.record(request, action="industry.playbook_add", target=str(row["id"]),
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"pack_code": body.pack_code, "platform": platform,
                                                   "signal_kind": row["signal_kind"]})
    return PlaybookOut.model_validate(stored)


@router.patch("/org/playbooks/{playbook_id}", response_model=PlaybookOut,
              openapi_extra=profile(PROFILE_SESSION_CSRF))
async def patch_playbook(request: Request, playbook_id: str, body: PlaybookPatch,
                         principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                         repo: TenantRepo = Depends(tenant_repo)) -> PlaybookOut:
    """Retune what will be collected from now on — and, per CONTRACT §5, nothing that already was.

    The patch touches `signal_playbooks` and only `signal_playbooks`. `osint_signals` rows are keyed by
    `rule_id` and are the collector's history; no path from this handler reaches them. The *derived*
    rule keeps its old shape until `POST /org/playbooks/reconcile` runs, so an edit here is a proposal
    until it is materialised — which is what makes the two operations independently safe to repeat.
    """
    playbook = await repo.get_playbook(playbook_id)
    if playbook is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Signal playbook not found.")
    patch = body.model_dump(exclude_unset=True)
    if not patch:
        return PlaybookOut.model_validate(playbook)
    updated = await repo.update_playbook(playbook_id, patch) or await repo.get_playbook(playbook_id)
    if updated is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Signal playbook not found.")
    await request.app.state.svc.audit.record(request, action="industry.playbook_edit", target=playbook_id,
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"fields": sorted(patch), "pack_code": str(updated.get("pack_code") or "")})
    return PlaybookOut.model_validate(updated)


@router.post("/org/playbooks/reconcile", response_model=ReconcileOut,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def reconcile_playbooks(request: Request, pack_code: str | None = Query(default=None, max_length=48),
                              principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                              repo: TenantRepo = Depends(tenant_repo)) -> ReconcileOut:
    """Rewrite `signal_rules` so it says exactly what the playbooks say.

    The playbook is the source of truth; the rule is a derived artifact, and this is the only writer
    of derived rules. It converges rather than accumulates: a rule is adopted by its deterministic
    name before a new one is inserted, so a second reconcile of an unchanged board reports
    `created: 0, updated: 0, retired: 0`. That property is the whole reason a double-click, a retry
    after a timeout, and a nightly cron of this call are all safe.

    Rules this lane never made are left alone and *reported* (`orphans`), because a hand-made rule is
    somebody's deliberate act and silently switching it off would be the surprising outcome.
    """
    pack_id: str | None = None
    if pack_code:
        pack = await repo.get_pack(pack_code)
        if pack is None:
            raise ApiError(404, ErrorCode.NOT_FOUND, "Industry pack not found.")
        pack_id = str(pack["id"])

    playbooks = await repo.list_playbooks(pack_id)
    rules = await repo.list_rules()
    by_name = {str(r["name"]): r for r in rules}
    by_id = {str(r["id"]): r for r in rules}
    # Local counters, not a `ReconcileOut` under construction: `ApiModel` is `frozen=True`, so
    # `summary.created += 1` raises `frozen_instance` and this route answered 500 on every call —
    # including an idle one, because the trailing `summary.orphans = [...]` is unconditional.
    created_count = updated_count = unchanged_count = retired_count = 0
    owned: set[str] = set()

    for playbook in playbooks:
        name = _rule_name(playbook)
        owned.add(name)
        wanted = _rule_wanted(playbook, name)
        # Prefer the pairing already recorded on the playbook; fall back to the deterministic name.
        # Adopting by name first is what stops a crash between the two writes from duplicating a rule.
        rule = by_id.get(str(playbook["rule_id"])) if playbook.get("rule_id") else None
        rule = rule or by_name.get(name)
        if rule is None:
            created = await repo.insert_rule(wanted)
            await repo.set_playbook_rule(str(playbook["id"]), str(created["id"]))
            by_name[name] = created
            created_count += 1
            continue
        drift = {key: value for key, value in wanted.items()
                 if key != "name" and rule.get(key) != value}
        if drift:
            changed = await repo.update_rule(str(rule["id"]), drift)
            if changed:
                by_name[name] = changed
            updated_count += 1
        else:
            unchanged_count += 1
        if str(rule.get("name")) != name or str(playbook.get("rule_id") or "") != str(rule["id"]):
            # The pairing is the proof. Repair it whether we adopted this row by name or by id.
            await repo.set_playbook_rule(str(playbook["id"]), str(rule["id"]))

    for rule in rules:
        if not str(rule["name"]).startswith(RULE_PREFIX) or str(rule["name"]) in owned:
            continue
        if rule.get("enabled"):
            # The playbook is gone, so the switch is off — but the row and its signals survive:
            # history is never the thing a config edit should be able to delete.
            await repo.update_rule(str(rule["id"]), {"enabled": False})
            retired_count += 1

    # A rule this lane did not make is somebody's deliberate act: surfaced, never respected or removed.
    orphans = [_orphan(r) for r in rules if not str(r["name"]).startswith(RULE_PREFIX)]
    summary = ReconcileOut(playbooks=len(playbooks), rules=len(rules) + created_count,
                           created=created_count, updated=updated_count, unchanged=unchanged_count,
                           retired=retired_count, orphans=orphans)
    await request.app.state.svc.audit.record(request, action="industry.playbooks_reconcile",
                                             target=pack_code or "all", actor=principal.user_id,
                                             org8=repo.org8,
                                             meta={"playbooks": summary.playbooks, "created": summary.created,
                                                   "updated": summary.updated, "retired": summary.retired,
                                                   "orphans": len(summary.orphans)})
    return summary


# ---- crm field definitions ------------------------------------------------------------------------


@router.get("/org/fields", response_model=list[FieldDefOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_fields(request: Request, principal: Any = Depends(identity),
                      repo: TenantRepo = Depends(tenant_repo)) -> list[FieldDefOut]:
    """What a lead row means in this vertical: the columns the CRM carries that are ours to name."""
    return [FieldDefOut.model_validate(r) for r in await repo.list_field_defs()]


@router.put("/org/fields", response_model=list[FieldDefOut], openapi_extra=profile(PROFILE_SESSION_CSRF))
async def put_fields(request: Request, body: FieldsPut,
                     principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                     repo: TenantRepo = Depends(tenant_repo)) -> list[FieldDefOut]:
    """Upsert field definitions by `code`, then answer with the authoritative list.

    `PUT` of a whole set, not a patch of one row, because the set *is* the definition of the form a
    client sees — and because a definition is never deleted, only disabled. Values live in
    `osint_entities.custom_fields` under the code, so dropping a definition would orphan real data
    with nothing left to render it: `prune_missing` disables, and an omitted code left alone by default.
    """
    codes = [field.code for field in body.fields]
    if len(codes) != len(set(codes)):
        raise ApiError(422, ErrorCode.INVALID_BODY, "Each field code may appear once per request.",
                       details={"field": "fields"})
    changed: list[str] = []
    for field in body.fields:
        existing = await repo.get_field_def(field.code)
        payload = field.model_dump()
        if existing is None:
            await repo.insert_field_def({"id": new_id(), **payload})
            changed.append(field.code)
            continue
        patch = {key: value for key, value in payload.items() if key != "code" and existing.get(key) != value}
        # `PUT` is the whole definition, so a code this payload names comes back enabled and one it
        # drops is handled by `prune_missing` below — a field is never removed, only switched off.
        if patch:
            await repo.update_field_def(str(existing["id"]), patch)
            changed.append(field.code)
    if body.prune_missing:
        wanted = set(codes)
        for existing in await repo.list_field_defs():
            if str(existing["code"]) in wanted or not existing.get("enabled"):
                continue
            await repo.update_field_def(str(existing["id"]), {"enabled": False})
            changed.append(str(existing["code"]))
    await request.app.state.svc.audit.record(request, action="industry.fields_put",
                                             target=f"{len(body.fields)} field(s)", actor=principal.user_id,
                                             org8=repo.org8,
                                             meta={"changed": sorted(set(changed))[:40],
                                                   "prune_missing": bool(body.prune_missing)})
    return [FieldDefOut.model_validate(r) for r in await repo.list_field_defs()]


# ---- footprint targets ------------------------------------------------------------------------


@router.get("/footprints", response_model=list[FootprintOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_footprints(
        request: Request, principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
        platform: str | None = Query(default=None, min_length=1, max_length=32),
        watch_state: str | None = Query(default=None, max_length=16),
        target_kind: str | None = Query(default=None, max_length=16),
        entity_id: str | None = Query(default=None, max_length=64),
        q: str | None = Query(default=None, max_length=80),
        limit: int = Query(default=200, ge=1, le=_MAX_ROWS),
        offset: int = Query(default=0, ge=0, le=100_000)) -> list[FootprintOut]:
    """The accounts worth watching.

    §6: a target is an *account on a platform*, not a person. The same rival on three platforms is
    three rows, because each one has its own capture state, its own failure history and its own
    reason to be paused.
    """
    filters = {"platform": (platform or "").lower() or None, "watch_state": watch_state,
               "target_kind": target_kind, "entity_id": entity_id, "q": q, "limit": limit, "offset": offset}
    return [FootprintOut.model_validate(r) for r in await repo.list_footprints(filters)]


@router.post("/footprints", response_model=FootprintOut, status_code=201,
             openapi_extra=profile(PROFILE_SESSION_CSRF), dependencies=[Depends(enforce_idempotency)])
async def add_footprint(request: Request, body: FootprintPost,
                        principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                        repo: TenantRepo = Depends(tenant_repo)) -> FootprintOut:
    """Declare one account worth watching. No fetch happens here, and none is queued.

    The collector picks the row up on its own pass, at the cadence the pack's playbooks allow, so the
    only thing this write changes is what the next pass considers interesting.
    """
    platform = body.platform.lower()
    handle = _normalise_handle(body.handle)
    if not handle:
        raise ApiError(422, ErrorCode.INVALID_BODY, "A handle is the account itself; this one is empty once normalised.",
                       details={"field": "handle"})
    if body.entity_id and await repo.get_entity(body.entity_id) is None:
        # A foreign entity belongs to nobody visible here, and the answer must not say which.
        raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found for this organisation.",
                       details={"field": "entity_id"})
    for existing in await repo.list_footprints({"platform": platform, "limit": _MAX_ROWS}):
        if str(existing["handle"]).lower() == handle.lower():
            raise ApiError(409, ErrorCode.CONFLICT, "That account is already watched on this platform.",
                           details={"field": "handle", "constraint": "uq_target_handle"})
    row = {"id": new_id(), "platform": platform, "handle": handle, "entity_id": body.entity_id,
           "profile_url": body.profile_url, "display_name": body.display_name,
           "target_kind": body.target_kind, "capture_tier": body.capture_tier,
           "watch_state": body.watch_state, "priority": body.priority,
           "next_capture_at": body.next_capture_at, "added_by": principal.user_id}
    if body.watch_state == "watching" and not body.next_capture_at:
        # `chk_target_due` refuses a watching row with no plan to look. "Due now" is the only honest
        # default: this lane has no cadence column of its own and must not invent a schedule.
        row["next_capture_at"] = int(time.time())
    stored = await repo.insert_footprint(row)
    await request.app.state.svc.audit.record(request, action="industry.footprint_add", target=str(row["id"]),
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"platform": platform, "handle": handle[:80],
                                                   "target_kind": body.target_kind})
    return FootprintOut.model_validate(stored)


@router.patch("/footprints/{target_id}", response_model=FootprintOut,
              openapi_extra=profile(PROFILE_SESSION_CSRF))
async def patch_footprint(request: Request, target_id: str, body: FootprintPatch,
                          principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                          repo: TenantRepo = Depends(tenant_repo)) -> FootprintOut:
    """The state machine: watch, pause, block, archive — plus priority, tier and the next look."""
    target = await repo.get_footprint(target_id)
    if target is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Footprint target not found.")
    patch = body.model_dump(exclude_unset=True)
    if not patch:
        return FootprintOut.model_validate(target)
    if "entity_id" in patch and patch["entity_id"]:
        # Same rule as the create path: a lead from another tenant resolves to nothing here, and a
        # dangling id must be refused by the read rather than by `fk_target_entity` naming `handle`.
        if await repo.get_entity(str(patch["entity_id"])) is None:
            raise ApiError(404, ErrorCode.NOT_FOUND, "Lead not found for this organisation.",
                           details={"field": "entity_id"})
    state = str(patch.get("watch_state") or target.get("watch_state") or "")
    due = patch.get("next_capture_at", target.get("next_capture_at"))
    if state == "watching" and not due:
        patch["next_capture_at"] = int(time.time())
    updated = await repo.update_footprint(target_id, patch) or await repo.get_footprint(target_id)
    if updated is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Footprint target not found.")
    await request.app.state.svc.audit.record(request, action="industry.footprint_edit", target=target_id,
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"fields": sorted(patch),
                                                   "watch_state": str(updated.get("watch_state") or "")})
    return FootprintOut.model_validate(updated)


@router.delete("/footprints/{target_id}", response_model=dict, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def remove_footprint(request: Request, target_id: str,
                           principal: Any = Depends(require_roles(*_WRITE_ROLES)),
                           repo: TenantRepo = Depends(tenant_repo)) -> dict[str, bool]:
    """Stop watching an account.

    The row's `footprint_metrics` go with it (`fk_metric_target` is ON DELETE CASCADE) and the signals
    already collected do not: `osint_signals.target_id` is set to NULL by `fk_signal_target`, so
    history outlives the declaration. A foreign tenant's id and a nonsense id get the same 404.
    """
    gone = await repo.get_footprint(target_id)
    if not await repo.delete_footprint(target_id):
        raise ApiError(404, ErrorCode.NOT_FOUND, "Footprint target not found.")
    await request.app.state.svc.audit.record(request, action="industry.footprint_remove", target=target_id,
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"platform": str((gone or {}).get("platform") or ""),
                                                   "handle": str((gone or {}).get("handle") or "")[:80]})
    return {"ok": True}


@router.get("/footprints/{target_id}/metrics", response_model=FootprintMetricsOut,
            openapi_extra=profile(PROFILE_SESSION_READ))
async def footprint_metrics(request: Request, target_id: str,
                            principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                            days: int = Query(default=30, ge=1, le=366)) -> FootprintMetricsOut:
    """The time series behind the chart, from the two places a real point can come from.

    `footprint_metrics` is the intentional one (a captured follower count, a listing rating) and
    `osint_signals.collected_at` is the incidental one (how much this account generated). Both are
    queried as they are; nothing is interpolated, carried forward, or padded to make a line look
    healthy. Where a series is empty, `gaps` says why in terms of the column that holds nothing —
    an honest empty series beats a plausible fake, and a fake here would be read as "the rival is flat".
    """
    target = await repo.get_footprint(target_id)
    if target is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Footprint target not found.")
    now = int(time.time())
    since = now - days * 86_400
    points = await repo.metric_points(target_id, since)
    signal_days = await repo.signal_days(target_id, since)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for point in points:
        grouped.setdefault(str(point["metric"]), []).append(point)
    series = [
        MetricSeriesOut(
            metric=metric, source="footprint_metrics",
            unit=next((str(p["unit"]) for p in rows if p.get("unit")), None),
            points=[MetricPointOut(at=int(p["at"]), value=p["value"], text=p["text"], unit=p["unit"],
                                   source_tier=str(p["source_tier"]), confidence=int(p["confidence"]))
                    for p in sorted(rows, key=lambda p: int(p["at"]))])
        for metric, rows in sorted(grouped.items())]
    if signal_days:
        series.append(MetricSeriesOut(
            metric="signals_collected", source="osint_signals", unit="signals",
            points=[MetricPointOut(at=int(day["at"]), value=float(day["hits"]), unit="signals",
                                   source_tier="platform_primary", confidence=100)
                    for day in sorted(signal_days, key=lambda d: int(d["at"]))]))

    gaps: list[str] = []
    if not points:
        gaps.append("footprint_metrics has no rows for this target: no collector writes that table yet, "
                    "so a captured-metric series does not exist rather than being zero.")
    if not signal_days:
        gaps.append("osint_signals has no rows with this target_id in the window: the worker attributes "
                    "a signal to a footprint only when the collector records the target, so this series "
                    "starts empty for every new account.")
    if not target.get("last_captured_at"):
        gaps.append("last_captured_at is null: nothing has ever been read from this account, so every "
                    "series above is empty by construction.")
    if str(target.get("watch_state")) != "watching":
        gaps.append(f"watch_state is {target.get('watch_state')}: the collector skips this account, so no "
                    "new points will arrive until it is watched again.")

    return FootprintMetricsOut(
        target_id=target_id, platform=str(target["platform"]), handle=str(target["handle"]),
        watch_state=str(target["watch_state"]), days=days, from_at=since, to_at=now,
        last_captured_at=int(target.get("last_captured_at") or 0),
        next_capture_at=int(target.get("next_capture_at") or 0),
        consecutive_failures=int(target.get("consecutive_failures") or 0),
        last_status=target.get("last_status"), last_error_code=target.get("last_error_code"),
        series=series, gaps=gaps)


# ---- helpers -----------------------------------------------------------------------------------


def _rule_name(playbook: dict[str, Any]) -> str:
    """The deterministic derived-rule name: same playbook row, same name, forever.

    It must be stable across processes and reorders, because it is the join key `reconcile` uses to
    adopt a rule it lost the pairing for. `pack_code` is hashed rather than embedded so the result
    stays inside `chk_rule_name` for any pair of platform and signal kind the columns can hold.
    """
    digest = hashlib.sha256(str(playbook.get("pack_code") or playbook.get("pack_id") or "")
                            .encode("utf-8")).hexdigest()[:RULE_NAME_HASH]
    return f"{RULE_PREFIX}{str(playbook['platform'])[:32]}|{str(playbook['signal_kind'])[:48]}|{digest}"


def _rule_wanted(playbook: dict[str, Any], name: str) -> dict[str, Any]:
    """The `signal_rules` shape a playbook dictates.

    `signal_rules` has no weight, cap or tier column, so those ride in `criteria` (a JSON column whose
    only CHECK is JSON_VALID) and the collector reads them from there. Cadence is the one bound the
    two tables share — 15..10080 minutes on both — so it is copied as a real column and the pair
    cannot drift apart.
    """
    enabled = bool(playbook.get("enabled", True)) and str(playbook.get("review_state") or "active") != "retired"
    criteria = {
        "pack_id": str(playbook.get("pack_id") or ""),
        "pack_code": str(playbook.get("pack_code") or ""),
        "playbook_id": str(playbook.get("id") or ""),
        "weight": int(playbook.get("weight") or 0),
        "daily_entity_cap": int(playbook.get("daily_entity_cap") or 0),
        "tier_policy": str(playbook.get("tier_policy") or "auto"),
        "selector_text": playbook.get("selector_text"),
        "params": playbook.get("params"),
    }
    return {"name": name, "platform": str(playbook["platform"])[:32],
            "signal_kind": str(playbook["signal_kind"])[:48],
            "query_text": playbook.get("selector_text"), "criteria": criteria, "enabled": enabled,
            "poll_interval_minutes": int(playbook.get("poll_interval_minutes") or 240)}


def _normalise_handle(handle: str) -> str:
    """`footprint_targets` says the handle is kept in the form used for matching: no leading `@`, no
    trailing slash. Case is left alone here because the column is `ascii_bin` — uniqueness is
    case-insensitive through the generated `handle_hash`, so lowercasing the stored value would only
    destroy the way the account spells its own name."""
    return handle.strip().lstrip("@").rstrip("/")


def _orphan(rule: dict[str, Any]) -> DerivedRuleOut:
    return DerivedRuleOut(id=str(rule["id"]), name=str(rule["name"]), platform=str(rule.get("platform") or ""),
                          signal_kind=str(rule.get("signal_kind") or ""))


def _refuse_second_default(packs: list[dict[str, Any]], *, keep: str = "") -> None:
    """`uq_pack_default` is a generated-column unique index, so the second default is a duplicate key.

    Saying it here turns that into a 409 that names `is_default` before a write is attempted; the
    constraint itself stays the authority for the race between two writers.
    """
    for pack in packs:
        if str(pack["id"]) == keep:
            continue
        if pack.get("is_default") and pack.get("enabled"):
            raise ApiError(409, ErrorCode.CONFLICT,
                           f"Pack '{pack['code']}' is already this organisation's default.",
                           details={"field": "is_default", "constraint": "uq_pack_default"})
