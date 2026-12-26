"""The ARQ job table the api submits into.

Ten functions, one per thing the console can ask for. Each obeys the same four
rules, which is what makes the layer reviewable:

1. **Budget before work.** An org ticket (``worker.tenancy``) and a Redis cap
   (``worker.redis_keys``) are checked before a packet leaves or a process starts.
2. **Provenance before write.** Every ``osint_*`` insert goes through ``worker.db``,
   which asserts the evidence class and confidence first. A tier that produced a fact
   without lineage produces a refusal, not a row.
3. **Degrade, never crash.** A missing runtime, a dead session, an OOM, a 429 — each is
   an outcome on a :class:`~collectors.base.CollectResult` that moves the job down the
   waterfall or re-queues it. No collector failure escapes a job as an exception.
4. **Nothing sends.** There is no import of, and no SQL touching, ``outbox`` or
   ``message_log`` anywhere in this package. ``crm_sync_reconcile`` reads leads and
   writes ``crm_mirror`` — a mirror is a report, not a message. The Tap Law lives above
   this layer (CONTRACT §8.1), and ``collectors/tests/test_no_send_path`` enforces it.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from collectors import enrich as enrich_mod
from collectors import tier0 as tier0_mod
from collectors import tier1 as tier1_mod
from collectors import tier2 as tier2_mod
from collectors import tier3 as tier3_mod
from collectors import validate
from collectors.archive import DuckArchiver, R2Uploader, rows_to_ledger
from collectors.base import (
    TIER0,
    TIER1,
    TIER2,
    TIER3,
    CollectedItem,
    CollectContext,
    CollectRequest,
    CollectResult,
    Outcome,
    redact_text,
)
from collectors.gate import ConsumerGate, Verdict
from collectors.memory import MemoryFloorRefused, ToolRunner
from collectors.provenance import SourceTier, build as build_provenance, signal_digest
from worker import clock, db, redis_keys, tenancy

#: Waterfall order. Tier2 sits in the ladder but self-refuses until two switches are on,
#: so the sequence stays uniform and the opt-in stays where it belongs.
WATERFALL: tuple[tuple[int, Any], ...] = (
    (TIER0, tier0_mod.TIER0_COLLECTOR),
    (TIER1, tier1_mod.TIER1_COLLECTOR),
    (TIER2, tier2_mod.TIER2_COLLECTOR),
    (TIER3, tier3_mod.TIER3_COLLECTOR),
)

#: Not a real tenant. Fairness/canary bookkeeping keys are prefixed with it and nothing
#: else is, so an org's quota can never be charged by a tenancy write.
_CONTROL_ORG = "kalki000"


@dataclass(slots=True)
class Runtime:
    """Everything the jobs need, assembled once at worker startup and injected.

    No job here reaches for a module-level connection: that is what makes the whole
    table testable with fakes, and what keeps a test from writing to a real schema.
    """

    control: db.Conn
    pool_for: Callable[[str], db.Pool]
    keyspace: Callable[[str, Mapping[str, Any]], redis_keys.Keyspace]
    gate: ConsumerGate
    runner: ToolRunner
    http_for: Callable[[redis_keys.Keyspace, Mapping[str, Any]], Any]
    pin_index: Any = None
    node_b: Any = None
    credentials: tenancy.CredentialResolver | None = None
    archiver: DuckArchiver = field(default_factory=DuckArchiver)
    uploader: R2Uploader = field(default_factory=R2Uploader)
    budget: tenancy.TickBudget = field(default_factory=tenancy.TickBudget)
    clock_fn: Callable[[], float] = time.monotonic
    started: float = field(default_factory=time.time)
    ticks: int = 0
    #: org8 -> orgs.id uuid, filled by ``_tenant``. See there for why the two are not interchangeable.
    org_ids: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# plumbing
# --------------------------------------------------------------------------- #


def _rt(ctx: Mapping[str, Any]) -> Runtime:
    rt = ctx.get("rt")
    if not isinstance(rt, Runtime):
        raise RuntimeError("worker runtime not initialised (on_startup did not run)")
    return rt


def _org(ctx: Mapping[str, Any], org8: Any) -> str:
    """Resolve the org for a job from the *job envelope*, never from a request body."""
    return validate.org8(org8 if org8 else ctx.get("org8", ""))


def _org_uuid(rt: Runtime, org8: str) -> str:
    """The ``orgs.id`` uuid behind an org8, resolved once per runtime.

    Both the control-plane settings row and every tenant row key on the uuid, while the org8 is only
    ever a name (schema, MariaDB user, Redis prefix, object key). Handing org8 to something that binds
    ``org_id`` does not degrade — ``validate.uuid4`` refuses it — so the resolution belongs in one seam
    that every job uses, not at each call site.
    """
    org = validate.org8(org8)
    if org not in rt.org_ids:
        rt.org_ids[org] = db.org_uuid(rt.control, org)
    return rt.org_ids[org]


def _settings_for(rt: Runtime, org8: str) -> Mapping[str, Any]:
    return db.org_settings(rt.control, _org_uuid(rt, org8))


def _tenant(rt: Runtime, org8: str) -> db.TenantHandle:
    """Open a tenant handle bound to the uuid its rows are keyed by.

    ``org8`` names the schema, the MariaDB user and the Redis prefix; ``org_id`` is the value every
    tenant row stores in its ``org_id`` column, and it is the ``orgs.id`` uuid. They are not
    interchangeable: binding org8 writes eight characters into a CHAR(36) key, the worker's own reads
    still match it, and the console's reads -- which use the uuid -- find an empty grid. That is the
    "link is live but there is no data" failure, and it is invisible to every test that uses one handle
    for both.

    Resolved once per org and cached on the runtime, because a tick opens the same tenant at every job
    and the mapping cannot change under a running worker. ``db.org_uuid`` raises for an org that is not
    active, which is the right refusal: a suspended tenant should not be written to by a queued job.
    """
    org = validate.org8(org8)
    return db.TenantHandle.open(org, rt.pool_for(org), org_id=_org_uuid(rt, org))


def _collect_context(
    rt: Runtime, org8: str, keyspace: redis_keys.Keyspace, settings: Mapping[str, Any], pool: db.Pool | None
) -> CollectContext:
    """The one place a :class:`CollectContext` is built, so no tier can be under-furnished.

    ``tier2_enabled`` is the *host* switch and ``tier2_org_optin`` the client's; a tier
    needs both. Keeping that wiring here means a future job cannot forget one.
    """
    merged = dict(settings)
    merged.update(
        {
            "node_b": rt.node_b,
            "pin_index": rt.pin_index,
            "gate": rt.gate,
            "pool": pool,
            "crawl_service_url": settings.get("crawl_service_url", ""),
            "tier2_enabled": bool(settings.get("tier2_enabled", False)),
            "tier2_org_optin": bool(settings.get("tier2_optin", False)),
            "render_timeout_ms": int(settings.get("render_timeout_ms", 15000)),
            "render_timeout_s": float(settings.get("render_timeout_s", 40)),
        }
    )
    return CollectContext(
        org8=org8,
        limiter=keyspace,
        http=rt.http_for(keyspace, settings),
        tools=rt.runner,
        now=clock.now_ist().timestamp(),
        settings=merged,
        state={"browser_slot": BrowserSlotBridge(keyspace)},
    )


class BrowserSlotBridge:
    """Adapts :class:`worker.redis_keys.Keyspace` to the acquire/release Tier2 expects.

    Tier2 must not know Redis exists — a collector that talks to a cache directly is a
    collector that cannot be tested without one. This is the one seam where the browser
    lock meets a tier, and it exists so the lock is *always* wired: the tier refuses
    outright if a caller forgets to pass it.
    """

    __slots__ = ("_ks",)

    def __init__(self, keyspace: redis_keys.Keyspace) -> None:
        self._ks = keyspace

    def acquire(self, org8: str, *, ttl_s: int = redis_keys.TTL_BROWSER_SLOT) -> str:
        token = uuid.uuid4().hex[:32]
        return self._ks.acquire_browser_slot(org8, token, ttl_s) or ""

    def release(self, org8: str, token: str) -> bool:
        return self._ks.release_browser_slot(org8, token)


# --------------------------------------------------------------------------- #
# the waterfall
# --------------------------------------------------------------------------- #


def run_waterfall(
    cctx: CollectContext,
    req: CollectRequest,
    *,
    max_tier: int = TIER1,
) -> tuple[CollectResult, list[dict[str, Any]]]:
    """Try tiers cheap-first until one returns rows.

    Tier2 is entered only when ``max_tier`` already allows it — the caller decides that
    from the org's opt-in plus the memory floor, never this function, so the ladder has
    one place where cost is judged. Tier3 is only reached when the caller explicitly
    raises the ceiling: a crawl farm is a surge tool, not a fallback for a 404.
    """
    trail: list[dict[str, Any]] = []
    stop_reason: CollectResult | None = None
    for tier, collector in WATERFALL:
        if tier > max_tier:
            break
        result = collector.collect(req, cctx)
        trail.append(
            {
                "tier": tier,
                "outcome": result.outcome.value,
                "reason": redact_text(result.reason)[:120],
                "items": len(result.items),
                "elapsed_ms": result.cost.elapsed_ms,
                "ram_peak_mb": result.cost.ram_peak_mb,
            }
        )
        if result.usable:
            return result, trail
        if result.outcome is Outcome.DENIED and "cap" in (result.reason or ""):
            # A spent cap is a reason to stop, not to escalate: the next tier would pay
            # the same counter and cost more.
            stop_reason = stop_reason or result
            break
        if result.outcome is Outcome.THROTTLED:
            stop_reason = stop_reason or result
            break
    if stop_reason is not None:
        return stop_reason, trail
    return _no_result(req, trail), trail


def _no_result(req: CollectRequest, trail: Sequence[Mapping[str, Any]]) -> CollectResult:
    last = trail[-1] if trail else {}
    try:
        outcome = Outcome(str(last.get("outcome", "unavailable")))
    except ValueError:
        outcome = Outcome.UNAVAILABLE
    return CollectResult(
        org8=req.org8,
        tier=int(last.get("tier", TIER0)),
        platform=req.platform,
        source_kind="direct",
        outcome=outcome,
        reason=str(last.get("reason", "no_tier_produced_rows"))[:200],
        degrade_to=TIER0,
    )


def idempotency_key(job: str, org8: str, suffix: str | None = None) -> str:
    """``discover:<org8>:<yyyymmdd>`` — org-prefixed, always.

    Without the org segment two tenants' identical daily runs share one key. The unique
    index lives in the *tenant* schema so the collision would be invisible until a row
    went missing; one builder used by every job is how that stays impossible.
    """
    return f"{validate.argv_value(job, field='job')}:{validate.org8(org8)}:{suffix or clock.ist_day_compact()}"


def _stable_entity_id(org8: str, platform: str, handle: str) -> str:
    """Deterministic uuid5 over (org, platform, handle).

    Determinism *is* the idempotency mechanism for the pipeline: the same person found by
    two tiers lands on one row, so ``ON DUPLICATE KEY`` merges instead of creating the
    duplicate-lead problem the nightly dedupe would then have to undo.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"kalki:entity:{org8}:{platform}:{validate.handle(handle)}"))


def _stable_signal_id(digest: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"kalki:signal:{validate.sha256_hex(digest)}"))


def _evidence_class(result: CollectResult) -> SourceTier:
    """Waterfall tier -> evidence class.

    A platform's own document endpoint describing its own user is ``platform_primary``.
    Anything we rendered, crawled, or read through a logged-in burst is *our* observation,
    not the platform's assertion, so it is ``cross_match``. No collection path may mint
    ``official_gov``: only the registry hop reads a state register, and that is hop 4.
    """
    if result.source_kind == "direct":
        return SourceTier.PLATFORM_PRIMARY
    if result.source_kind in ("rendered", "attested", "crawled"):
        return SourceTier.CROSS_MATCH
    return SourceTier.INFERRED


# --------------------------------------------------------------------------- #
# persistence
# --------------------------------------------------------------------------- #


def persist_results(
    tenant: db.TenantHandle,
    cctx: CollectContext,
    keyspace: redis_keys.Keyspace,
    org8: str,
    req: CollectRequest,
    result: CollectResult,
    *,
    rule_id: str,
) -> dict[str, int]:
    """Gate, dedupe, write, enqueue. Returns counters, never the data.

    The order is the cost order: sha256 dedupe (free) -> rival blacklist (free) -> gate
    score (local model) -> audit lane (metered) -> write. A competitor therefore never
    reaches the enrichment queue, and an item we already stored never reaches the gate.
    """
    counters = {"seen": len(result.items), "deduped": 0, "killed": 0, "discarded": 0, "stored": 0, "queued": 0}
    if not result.items:
        return counters
    gate = cctx.settings.get("gate")
    if gate is None:
        cctx.note("persist_skipped", why="gate_absent")
        return counters
    source_tier = _evidence_class(result)
    for item in result.items:
        digest = signal_digest(
            platform=item.platform, entity_key=item.handle, source_url=item.source_url, body=item.text
        )
        if not keyspace.note_signal(org8, digest):
            counters["deduped"] += 1
            cctx.note("dedupe_hit", platform=item.platform)
            continue
        decision = gate.classify(item)
        if decision.hard_kill:
            counters["killed"] += 1
            cctx.note("rival_killed", platform=item.platform, rule=decision.rule)
            continue
        if decision.verdict in (Verdict.BOT, Verdict.NOISE, Verdict.SUPPRESSED):
            counters["discarded"] += 1
            cctx.note("gate_held", verdict=decision.verdict.value, rule=decision.rule)
            continue
        fields = decision.to_entity_fields()
        prov = build_provenance(
            org8=org8,
            source_tier=source_tier,
            collected_tier=result.tier,
            platform=item.platform,
            entity_role=fields["entity_role"],
            role_reason=decision.rule,
            source_url=item.source_url,
            corroborations=int(item.meta.get("corroborations", 0) or 0),
            gate_score=decision.score,
            rule_id=rule_id[:64],
            signal_sha256=digest,
            observed_at=str(item.posted_at or "")[:32],
        )
        entity = {
            "id": _stable_entity_id(org8, item.platform, item.handle),
            "platform": item.platform,
            "handle": item.handle,
            "display_name": item.display_name,
            "enrichment_stage": 0,
            "pin_code": item.meta.get("pin_code"),
            # The contact values ride into the entity row, not only into osint_identifiers.
            # dedupe_hash is sha256(phone_e164 | email_lc | domain), so an entity written without them
            # has a NULL hash, never collides on uq_entity_dedupe, and every re-poll of the same shop
            # from a second platform becomes a new lead with its own score and its own place in the
            # owner's daily cap.
            "phone": item.secure.get("phone"),
            "email": item.secure.get("email"),
            "website": item.meta.get("website"),
            "domain": item.meta.get("domain"),
            "company": item.meta.get("company"),
            "city": item.meta.get("city"),
            "state": item.meta.get("state"),
        }
        # The row that holds the lead after the write is not necessarily the uuid minted above;
        # insert_entity returns whichever one uq_entity_dedupe settled on. Using the pre-write id for
        # the signal, the identifiers and the enrichment job is how a child row ends up pointing at an
        # entity that never landed.
        entity_id = db.insert_entity(tenant, entity, prov)
        counters["stored"] += 1
        stored = db.insert_signal(
            tenant,
            {
                "id": _stable_signal_id(digest),
                "entity_id": entity_id,
                "platform": item.platform,
                "kind": req.kind,
                "source_url": item.source_url,
                "headline": item.text,
                "body": item.text,
                "rule_id": rule_id,
            },
            prov,
        )
        if stored:
            keyspace.publish(org8, "new_consumer", {"platform": item.platform, "score": decision.score})
        for id_type, value in item.secure.items():
            db.upsert_identifier(
                tenant, entity_id=entity_id, id_type=id_type, value=value, platform=item.platform
            )
        if decision.verdict is Verdict.CONSUMER:
            db.queue_job(
                tenant,
                entity_id=entity_id,
                tier=min(result.tier, TIER1),
                priority=50,
                idempotency_key=idempotency_key("enrich", org8, digest[:12]),
            )
            counters["queued"] += 1
    return counters


# --------------------------------------------------------------------------- #
# job: discover
# --------------------------------------------------------------------------- #


async def discover(ctx: Mapping[str, Any], org8: str | None = None) -> dict[str, Any]:
    """One discovery pass. With an org it serves that org; without, it fans out."""
    return await asyncio.to_thread(_discover_sync, ctx, org8)


def _discover_sync(ctx: Mapping[str, Any], org8: str | None) -> dict[str, Any]:
    rt = _rt(ctx)
    rt.ticks += 1
    if org8:
        return _discover_org(rt, _org(ctx, org8))
    shared = rt.keyspace(_CONTROL_ORG, {})
    targets = list(tenancy.active_orgs(rt.control))
    cursor = tenancy.read_cursor(shared)
    ordered = list(tenancy.rotate(targets, cursor))
    totals = {"stored": 0, "queued": 0, "deduped": 0, "killed": 0}
    served = 0
    for org in ordered:
        outcome = _discover_org(rt, org)
        served += 1
        for key in totals:
            totals[key] += outcome.get(key, 0)
        if served >= _FANOUT_PER_TICK:
            break
    tenancy.write_cursor(shared, tenancy.next_cursor(cursor, served, max(1, len(ordered))), 86400)
    return {"orgs": served, "day": clock.ist_day(), "idempotent": True, **totals}


#: Orgs served by one unscheduled fan-out. Sized so a tick cannot outlive its cron slot
#: on a 2-core box even if every org is backlogged.
_FANOUT_PER_TICK = 12


def _discover_org(rt: Runtime, org8: str) -> dict[str, Any]:
    settings = _settings_for(rt, org8)
    keyspace = rt.keyspace(org8, settings)
    pool = rt.pool_for(org8)
    tenant = _tenant(rt, org8)
    # The claim is held for the whole day (TTL 25 h): a second cron fire must not start a
    # parallel crawl of the same org. Re-runs are additionally safe because signal dedupe
    # and the deterministic entity id make the whole path idempotent anyway.
    if not keyspace.claim_idempotent(org8, "discover", clock.ist_day_compact()):
        return {"org8": org8, "skipped": "already_ran_today", "stored": 0, "queued": 0,
                "deduped": 0, "killed": 0}
    cctx = _collect_context(rt, org8, keyspace, settings, pool)
    ticket = tenancy.OrgTicket(org8=org8, budget=rt.budget, settings=settings, started_at=rt.clock_fn())
    totals = {"stored": 0, "queued": 0, "deduped": 0, "killed": 0, "seen": 0}
    # An org's ceiling is the highest tier it consented to *and* the host supports.
    ceiling = max(_allowed_tiers(settings)) if tenancy.tier2_opted_in(settings) else TIER1
    for rule in _discover_rules(settings):
        tier2_requested = bool(rule.get("tier2"))
        if not ticket.may_start(cost_s=1.0, tier2=tier2_requested):
            break
        try:
            req = CollectRequest(
                org8=org8,
                platform=validate.platform(rule["platform"]),
                kind="discover",
                target=validate.free_text(rule["target"], max_len=120),
                seed_url=validate.http_url(rule["url"]) if rule.get("url") else None,
                limits={"max_items": validate.bounded_int(rule.get("max_items", 25), lo=1, hi=100)},
            )
        except validate.UnsafeInput as exc:
            cctx.note("rule_refused", field=exc.field, rule=exc.rule)
            continue
        started = rt.clock_fn()
        result, trail = run_waterfall(cctx, req, max_tier=ceiling if tier2_requested else TIER1)
        took = rt.clock_fn() - started
        ticket.spend(took, tier2=result.tier == TIER2)
        if result.cost.ram_peak_mb:
            keyspace.record_ram_peak(org8, result.cost.ram_peak_mb)
        counters = persist_results(tenant, cctx, keyspace, org8, req, result, rule_id=str(rule.get("id", "rule")))
        for key in totals:
            totals[key] += counters.get(key, 0)
        db.record_daily_counter(tenant, kind="collected", platform=req.platform, amount=max(1, counters["stored"]))
    return {"org8": org8, "rules": len(_discover_rules(settings)), "waterfall": [t["outcome"] for t in trail],
            **totals}


def _allowed_tiers(settings: Mapping[str, Any]) -> set[int]:
    out = {TIER0, TIER1}
    if settings.get("tier2_optin"):
        out.add(TIER2)
    if settings.get("crawl_service_url") or settings.get("tier3_enabled"):
        out.add(TIER3)
    return out


def _discover_rules(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The org's watch rules, with a deliberately small default set.

    Rules come from ``organization_settings`` so the owner tunes collection without a
    deploy. 25 items per rule against a 150/day cap means a handful of rules is all one
    tick can service, which is the intended shape rather than an accident.
    """
    rules: list[dict[str, Any]] = []
    for item in list(settings.get("discover_rules") or [])[:40]:
        if isinstance(item, Mapping) and item.get("platform") and item.get("target"):
            rules.append(dict(item))
    if rules:
        return rules
    return [{"id": "default_placeholder", "platform": "web", "target": "no-rules-configured", "max_items": 0}]


# --------------------------------------------------------------------------- #
# job: poll_signals
# --------------------------------------------------------------------------- #


async def poll_signals(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    """Poll known sources for *changes*.

    This is where Tier1's comment-count delta earns its keep: a thread we have seen
    before is only a signal when the count moved. Without that rule one popular thread is
    a permanent stream of duplicate "consumer" events on a cap-limited box.
    """
    return await asyncio.to_thread(_poll_sync, ctx, org8)


def _poll_sync(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    settings = _settings_for(rt, org)
    keyspace = rt.keyspace(org, settings)
    pool = rt.pool_for(org)
    tenant = _tenant(rt, org)
    cctx = _collect_context(rt, org, keyspace, settings, pool)
    rows = tenant.query(
        f"SELECT id, entity_id, platform, source_url, collected_at, rule_id "
        f"FROM {tenant.schema}.osint_signals "
        "WHERE org_id = %s ORDER BY collected_at ASC LIMIT %s",
        (tenant.org_id,
         validate.bounded_int(settings.get("poll_limit", 40), lo=1, hi=400, field="poll_limit")),
    )
    ticket = tenancy.OrgTicket(org8=org, budget=rt.budget, settings=settings, started_at=rt.clock_fn())
    totals = {"polled": 0, "deltas": 0, "stored": 0, "queued": 0, "deduped": 0, "killed": 0}
    for row in rows:
        if not ticket.may_start(cost_s=1.0):
            break
        source_url = str(row.get("source_url") or "")
        if not source_url:
            continue
        prior = cctx.state.get(f"c:{row['id']}")
        req = CollectRequest(
            org8=org,
            platform=validate.platform(str(row.get("platform") or "web")),
            kind="poll",
            target=source_url,
            seed_url=source_url,
            prior={"comment_count": prior} if prior is not None else {},
        )
        started = rt.clock_fn()
        result, _trail = run_waterfall(cctx, req, max_tier=TIER1)
        ticket.spend(rt.clock_fn() - started)
        totals["polled"] += 1
        if result.items and result.items[0].comment_count is not None:
            cctx.state[f"c:{row['id']}"] = result.items[0].comment_count
        if result.usable and result.items[0].meta.get("has_conversation"):
            totals["deltas"] += 1
            # The rule that matched the thread we are re-polling, not the signal row's own id:
            # osint_signals.rule_id is a FOREIGN KEY into signal_rules, so anything else is either
            # refused or — because the insert is INSERT IGNORE — dropped without a word.
            counters = persist_results(
                tenant, cctx, keyspace, org, req, result, rule_id=str(row.get("rule_id") or "")
            )
            for key in ("stored", "queued", "deduped", "killed"):
                totals[key] += counters.get(key, 0)
    return {"org8": org, **totals}


# --------------------------------------------------------------------------- #
# job: enrich
# --------------------------------------------------------------------------- #


async def enrich_one(ctx: Mapping[str, Any], org8: str, job_id: str) -> dict[str, Any]:
    """Claim, gate, and walk the five public hops for one job.

    The claim is ``FOR UPDATE SKIP LOCKED`` and commits immediately. Holding a row lock
    across a budgeted public fetch would block the *next* worker on the same org, which
    is the exact failure SKIP LOCKED was chosen to avoid. Enrichment reads public
    pages and writes evidence; it never sends anything (Tap Law).
    """
    return await asyncio.to_thread(_enrich_sync, ctx, org8, job_id)


def _enrich_subject(tenant: db.TenantHandle, row: Mapping[str, Any]) -> dict[str, Any]:
    """The collector's view of a lead, built from the columns 001 actually has.

    ``collectors.enrich`` asks for ``handle``, ``business_name``, ``contact_value``, ``district``,
    ``gstin`` — collector vocabulary, not table columns. 001 gives ``osint_entities`` no ``handle``
    column on purpose (the join keys live in ``osint_identifiers`` so one person on three platforms
    stays one entity), so the handle is read from there and the rest is renamed here.

    The mapping happens in python rather than with ``AS`` because both names have to stay readable: the
    SQL keeps the DDL's, so ``scripts/verify-schema-drift.py`` can reconcile it against the schema, and
    the dict handed to the enricher keeps the enricher's.

    The public chain additionally needs a *public URL to start from* (Hop 0
    extracts the immutable UID from it), and ``osint_entities`` has no URL
    column — the newest signal URLs are that starting point. Identifier
    ``url`` rows are honoured too, newest first.
    """
    idents = tenant.query(
        f"SELECT id_type, id_value, platform FROM {tenant.schema}.osint_identifiers "
        "WHERE org_id = %s AND entity_id = %s ORDER BY last_seen_at DESC",
        (tenant.org_id, str(row["id"])),
    )

    def first(*kinds: str) -> str:
        for kind in kinds:
            for rec in idents:
                if str(rec.get("id_type")) == kind and rec.get("id_value"):
                    return str(rec["id_value"])
        return ""

    signals = tenant.query(
        f"SELECT source_url FROM {tenant.schema}.osint_signals "
        "WHERE org_id = %s AND entity_id = %s ORDER BY collected_at DESC LIMIT 5",
        (tenant.org_id, str(row["id"])),
    )
    source_urls = [str(s["source_url"]) for s in signals if s.get("source_url")]
    url_ident = first("url")
    if url_ident and url_ident not in source_urls:
        source_urls = [url_ident, *source_urls]

    age_days: int | None = None
    first_seen = row.get("first_seen_at")
    if isinstance(first_seen, _dt.datetime):
        seen = first_seen if first_seen.tzinfo else first_seen.replace(tzinfo=_dt.timezone.utc)
        age_days = max(0, (clock.now_ist() - seen).days)

    subject = {
        "id": str(row["id"]),
        "handle": first("handle", "im_id"),
        "business_name": row.get("company") or row.get("legal_name") or row.get("name") or "",
        "company": row.get("company") or "",
        "contact_value": str(row.get("phone") or row.get("email") or first("phone", "email")),
        "district": row.get("city") or row.get("state") or "",
        "city": row.get("city") or "",
        "state": row.get("state") or "",
        "pin_code": row.get("pin_code") or "",
        "gstin": first("gstin"),
        "cin": first("registry_id"),
        "platform": row.get("source_platform") or "web",
        "entity_role": row.get("entity_role") or "consumer",
        "name": row.get("name") or "",
        "display_name": row.get("name") or "",
        "website": row.get("website") or "",
        "domain": row.get("domain") or "",
        "phone": row.get("phone") or "",
        "phone_e164": row.get("phone_e164") or "",
        "email": row.get("email") or "",
        "source_url": source_urls[0] if source_urls else "",
        "source_urls": source_urls,
        "is_business": bool(row.get("company") or row.get("website")
                            or (row.get("source_platform") or "") == "gmb"),
    }
    if age_days is not None:
        subject["age_days"] = age_days
    return subject


def _enrich_searcher(settings: Mapping[str, Any]) -> Any:
    """The SearXNG pivot seam for one job, or ``None`` (hop degrades honestly).

    Precedence: an injected searcher (tests), an org-settings base URL, then
    the worker environment (``SEARXNG_BASE_URL``). There is deliberately no
    hard-coded docker-DNS default: an unconfigured pivot must record
    ``searxng_not_configured``, not quietly spend a tick discovering that
    ``searxng:8080`` does not resolve here.
    """
    injected = settings.get("searxng_searcher")
    if injected is not None:
        return injected
    base = settings.get("searxng_base_url") or settings.get("searxng_url")
    if base:
        return enrich_mod.SearxPublicSearcher(str(base))
    return enrich_mod.SearxPublicSearcher.from_env()


def _bounded_or(value: Any, default: int, *, lo: int, hi: int) -> int:
    try:
        return validate.bounded_int(value, lo=lo, hi=hi)
    except (validate.UnsafeInput, TypeError, ValueError):
        return default


def _persist_enrich_findings(
    tenant: db.TenantHandle,
    cctx: CollectContext,
    org: str,
    entity_id: str,
    row: Mapping[str, Any],
    subject: Mapping[str, Any],
    result: enrich_mod.EnrichResult,
) -> int:
    """Write observed hop findings: provenance rows, NULL-only entity fills,
    and contact identifiers. Returns the provenance count written.

    Fills are ``COALESCE``-only: enrichment never overwrites a value the
    collector already held. When the chain found a different email than the
    row holds, both facts survive — the stored one on the entity, the found
    one in its provenance row — which is the honest record.
    """
    fields = result.fields
    written = 0
    try:
        platform = validate.platform(str(subject.get("platform") or row.get("source_platform") or "web"))
    except validate.UnsafeInput:
        platform = "web"
    role = str(subject.get("entity_role") or "consumer")
    if role not in ("consumer", "competitor", "bot", "suppressed"):
        role = "consumer"

    # -- entity NULL-fills (values only; contact values never logged) ------- #
    updates: dict[str, Any] = {}

    def _set(column: str, value: Any) -> None:
        if value not in (None, ""):
            updates[column] = value

    email = str(fields.get("email") or "")
    if email:
        try:
            _set("email", validate.email(email))
        except validate.UnsafeInput:
            pass
    phone_e164 = ""
    raw_phone = str(fields.get("phone_e164") or fields.get("phone") or "")
    if raw_phone:
        found = enrich_mod.validate_indian_mobile(raw_phone)
        if found:
            phone_e164 = found
            _set("phone_e164", found)
            _set("phone", found)
    website = str(fields.get("website") or "")
    if website:
        try:
            _set("website", validate.http_url(website)[:500])
        except validate.UnsafeInput:
            pass
    domain = db.domain_of(str(fields.get("domain") or updates.get("website") or ""))
    if domain:
        _set("domain", domain)
    _set("city", validate.free_text(str(fields.get("city") or fields.get("district") or ""), max_len=120) or None)
    _set("state", validate.free_text(str(fields.get("state") or ""), max_len=120) or None)
    pin = str(fields.get("pin_code") or "")
    if pin:
        try:
            _set("pin_code", validate.pin_code(pin))
        except validate.UnsafeInput:
            pass
    _set("company", validate.free_text(str(fields.get("company") or fields.get("business_name") or ""),
                                        max_len=200) or None)
    for column in ("lat", "lng"):
        value = fields.get(column)
        if isinstance(value, (int, float)) and -180 <= float(value) <= 180:
            _set(column, round(float(value), 6))
    if updates:
        assignments = ", ".join(f"{column} = COALESCE({column}, %s)" for column in updates)
        try:
            tenant.execute(
                f"UPDATE {tenant.schema}.osint_entities SET {assignments} "
                f"WHERE id = %s AND org_id = %s",
                (*updates.values(), entity_id, tenant.org_id),
            )
        except Exception as exc:  # noqa: BLE001 - findings persistence must not fail the job
            cctx.note("enrich_entity_update_failed", kind=type(exc).__name__)

    # -- identifiers (natural join keys; validated at the db boundary) ------ #
    for id_type, value in (("email", updates.get("email")), ("phone", phone_e164 or None),
                           ("domain", domain or None)):
        if not value:
            continue
        try:
            db.upsert_identifier(tenant, entity_id=entity_id, id_type=id_type,
                                 value=str(value), platform=platform)
        except Exception as exc:  # noqa: BLE001
            cctx.note("enrich_identifier_failed", kind=type(exc).__name__)

    # -- one provenance row per hop that actually observed something -------- #
    for hop in result.hops:
        if hop.outcome is not Outcome.OK or not hop.findings:
            continue
        source_url = str(hop.findings.get("source_url") or hop.source_url or "") or None
        rows_to_write: list[tuple[str, SourceTier, str | None]] = [
            (enrich_mod.HOP_FIELD_NAME.get(hop.hop, "identity"), hop.source_tier, source_url)
        ]
        if hop.hop == 4 and fields.get("email_candidates"):
            best = fields["email_candidates"][0]
            if isinstance(best, Mapping):
                try:
                    tier = SourceTier(str(best.get("source_tier") or "cross_match"))
                except ValueError:
                    tier = SourceTier.CROSS_MATCH
                rows_to_write.append(("email", tier, str(best.get("source_url") or "") or None))
        if hop.hop == 5 and phone_e164:
            rows_to_write.append(("phone", hop.source_tier, source_url))
        for field_name, tier, url in rows_to_write:
            try:
                prov = build_provenance(
                    org8=org, source_tier=tier, collected_tier=TIER0, platform=platform,
                    entity_role=role, role_reason=f"enrich_hop{hop.hop}:{hop.name}"[:120],
                    source_url=url, observed_at="",
                )
                db.add_provenance(tenant, entity_id=entity_id, prov=prov, field_name=field_name)
                written += 1
            except Exception as exc:  # noqa: BLE001 - a bad row never sinks the whole job
                cctx.note("enrich_provenance_failed", hop=hop.name, kind=type(exc).__name__)
    return written


def _enrich_sync(ctx: Mapping[str, Any], org8: str, job_id: str) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    jid = validate.uuid4(job_id, "job_id")
    settings = _settings_for(rt, org)
    keyspace = rt.keyspace(org, settings)
    if not keyspace.claim_job_lock(org, jid):
        return {"job_id": jid, "status": "already_running"}
    tenant = _tenant(rt, org)
    cctx = _collect_context(rt, org, keyspace, settings, rt.pool_for(org))
    try:
        rows = tenant.query(
            f"SELECT id, entity_id, tier, hop, status, attempt, cursor_json FROM {tenant.schema}.enrichment_jobs "
            "WHERE id = %s AND org_id = %s LIMIT 1",
            (jid, tenant.org_id),
        )
        if not rows:
            return {"job_id": jid, "status": "not_found"}
        job = rows[0]
        # mark_running IS the lease. 0 means another worker holds a live one, and skipping quietly is the
        # right answer: the row is being enriched by someone else right now, and two workers walking the
        # same five hops would double the tool spend the ticket exists to cap.
        if not db.mark_running(tenant, jid):
            return {"job_id": jid, "status": "already_running"}
        entities = tenant.query(
            f"SELECT id, name, legal_name, company, source_platform, phone, phone_e164, email, "
            "website, domain, pin_code, city, state, entity_role, enrichment_stage, first_seen_at "
            f"FROM {tenant.schema}.osint_entities WHERE id = %s AND org_id = %s LIMIT 1",
            (str(job["entity_id"]), tenant.org_id),
        )
        if not entities:
            db.fail_job(tenant, jid, reason="entity_missing", attempts=int(job.get("attempt") or 0))
            return {"job_id": jid, "status": "entity_missing"}
        # A ``sniped_oom`` row arrives with a *lower* tier already written by
        # mark_sniped_oom; honouring it is what makes "retry cheaper" real instead of
        # theoretical, and re-asking for the browser that just got us killed is the bug.
        ceiling = validate.bounded_int(job.get("tier", TIER0), lo=0, hi=3, field="tier")
        cursor = enrich_mod.EnrichCursor.from_json(job.get("cursor_json"))
        # The DB hop column is written per completed hop; cursor_json can lag
        # a kill by one hop. Resume from the *further* of the two so a killed
        # job restarts at its hop, never back at hop 1.
        cursor.resume_floor(_bounded_or(job.get("hop"), 1, lo=1, hi=5))
        enricher = enrich_mod.Enricher(
            consent={"contact_reverse": tenancy.contact_lookup_opted_in(settings)},
            clock=rt.clock_fn,
            searcher=_enrich_searcher(settings),
            hop_budget_ms=_bounded_or(settings.get("enrich_hop_budget_ms"),
                                      enrich_mod.HOP_BUDGET_MS, lo=1000, hi=300_000),
            max_search_queries=_bounded_or(settings.get("enrich_max_search_queries"), 2, lo=0, hi=4),
        )
        subject = _enrich_subject(tenant, entities[0])
        result = enricher.run(subject, cctx, cursor, max_tier=ceiling)
        peak = max((h.cost.ram_peak_mb for h in result.hops), default=0)
        if result.outcome is Outcome.MEMORY:
            reported = peak or int(rt.runner.mem_max_tier2_mb)
            # Persist the cursor *on* the hop it died on before re-queueing:
            # mark_sniped_oom has no cursor parameter, and without this the
            # retry restarts at hop 1 and re-pays every upstream fetch.
            try:
                tenant.execute(
                    f"UPDATE {tenant.schema}.enrichment_jobs SET cursor_json = %s, hop = %s "
                    "WHERE id = %s AND org_id = %s",
                    (result.cursor.to_json(),
                     max(1, min(enrich_mod.HOP_COUNT, result.cursor.hop)), jid, tenant.org_id),
                )
            except Exception as exc:  # noqa: BLE001 - the re-queue below still matters more
                cctx.note("enrich_cursor_persist_failed", kind=type(exc).__name__)
            db.mark_sniped_oom(
                tenant,
                jid,
                ram_peak_mb=reported,
                fallback_tier=max(TIER0, ceiling - 1),
                retry_in_s=db.RETRY_LADDER[min(int(job.get("attempt") or 0), len(db.RETRY_LADDER) - 1)],
            )
            keyspace.record_ram_peak(org, reported)
            cctx.note("sniped_oom", job=jid, peak_mb=reported, fallback=max(TIER0, ceiling - 1))
            return {"job_id": jid, "status": "sniped_oom", "retried_at_tier": max(TIER0, ceiling - 1)}
        for hop in result.hops:
            tenant.execute(
                f"INSERT INTO {tenant.schema}.enrichment_hop_costs "
                "(org_id, job_id, hop, hop_name, status, reason, elapsed_ms, tool_calls, ram_peak_mb, source_tier) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE elapsed_ms = VALUES(elapsed_ms), status = VALUES(status)",
                (tenant.org_id, jid, hop.hop, hop.name, hop.outcome.value, hop.reason[:200],
                 hop.cost.elapsed_ms, hop.cost.tool_calls, hop.cost.ram_peak_mb, hop.source_tier.value),
            )
        lead_score = _bounded_or(result.fields.get("lead_score"), 0, lo=0, hi=100)
        provenance_written = 0
        try:
            provenance_written = _persist_enrich_findings(
                tenant, cctx, org, str(job["entity_id"]), entities[0], subject, result
            )
        except Exception as exc:  # noqa: BLE001 - persistence failure must not strand the job
            cctx.note("enrich_persist_failed", kind=type(exc).__name__)
        db.finish_job(tenant, jid, entity_id=str(job["entity_id"]), stage=result.stage,
                      cursor_json=result.cursor.to_json(), ram_peak_mb=peak)
        # Record where the chain stopped and how contactable the lead now is.
        # priority is the job-row home for the 0-100 lead score: consumer_score
        # stays the gate's number and must not be overwritten by enrichment.
        try:
            tenant.execute(
                f"UPDATE {tenant.schema}.enrichment_jobs SET hop = %s, priority = %s "
                "WHERE id = %s AND org_id = %s",
                (max(1, min(enrich_mod.HOP_COUNT, result.cursor.hop)), lead_score, jid, tenant.org_id),
            )
        except Exception as exc:  # noqa: BLE001
            cctx.note("enrich_hop_persist_failed", kind=type(exc).__name__)
        return {
            "job_id": jid,
            "status": result.outcome.value,
            "stage": result.stage,
            "hops": [h.name for h in result.hops],
            "ram_peak_mb": peak,
            "lead_score": lead_score,
            "lead_band": str(result.fields.get("lead_band") or ""),
            "provenance_written": provenance_written,
            "found": {
                "email": bool(result.fields.get("email")),
                "phone": bool(result.fields.get("phone_e164")),
                "website": bool(result.fields.get("website")),
            },
        }
    finally:
        keyspace.release_job_lock(org, jid)


async def enrich_bulk(ctx: Mapping[str, Any], org8: str, limit: int = db.CLAIM_BATCH) -> dict[str, Any]:
    """Drain an org's queue up to its ticket, then stop so the next org runs."""
    return await asyncio.to_thread(_enrich_bulk_sync, ctx, org8, limit)


def _enrich_bulk_sync(ctx: Mapping[str, Any], org8: str, limit: int) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    tenant = _tenant(rt, org)
    jobs = db.claim_jobs(tenant, min(int(limit), rt.budget.jobs))
    sniped = 0
    for job in jobs:
        outcome = _enrich_sync(ctx, org, str(job["id"]))
        sniped += 1 if outcome.get("status") == "sniped_oom" else 0
    return {"org8": org, "claimed": len(jobs), "processed": len(jobs), "sniped_oom": sniped}


# --------------------------------------------------------------------------- #
# job: verify / gate
# --------------------------------------------------------------------------- #


async def verify_leads(ctx: Mapping[str, Any], org8: str, entity_ids: Sequence[str] | None = None) -> dict[str, Any]:
    """Re-check identifiers against a second source and record it as a cross-match.

    Verification writes a *new* provenance row. It never edits the old one and never
    promotes an ``inferred`` value: two rows of differing evidence class is the honest
    record of how our confidence moved, and overwriting it destroys the trail the console
    exists to show.
    """
    return await asyncio.to_thread(_verify_sync, ctx, org8, entity_ids)


def _verify_sync(ctx: Mapping[str, Any], org8: str, entity_ids: Sequence[str] | None) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    settings = _settings_for(rt, org)
    keyspace = rt.keyspace(org, settings)
    tenant = _tenant(rt, org)
    ids = [validate.uuid4(e, "entity_id") for e in list(entity_ids or [])[:50]]
    if not ids:
        rows = tenant.query(
            f"SELECT id FROM {tenant.schema}.osint_entities WHERE org_id = %s AND entity_role = 'consumer' "
            "AND enrichment_stage < 4 ORDER BY created_at ASC LIMIT %s",
            (tenant.org_id,
             validate.bounded_int(settings.get("verify_limit", 25), lo=1, hi=200, field="verify_limit")),
        )
        ids = [str(r["id"]) for r in rows]
    checked = 0
    corroborated = 0
    for entity_id in ids:
        links = tenant.query(
            f"SELECT id_type, platform, id_value FROM {tenant.schema}.osint_identifiers "
            "WHERE org_id = %s AND entity_id = %s",
            (tenant.org_id, entity_id),
        )
        if not links:
            continue
        checked += 1
        # Contact values are counted, never re-emitted. A log line or provenance note
        # built from this list would be a PII leak by construction.
        distinct = len({(str(l.get("id_type")), str(l.get("platform"))) for l in links})
        if distinct >= 2:
            corroborated += 1
            platform = str(links[0].get("platform") or "web")
            prov = build_provenance(
                org8=org,
                source_tier=SourceTier.CROSS_MATCH,
                collected_tier=TIER0,
                platform=validate.platform(platform),
                entity_role="consumer",
                role_reason=f"verify_multi_source:{distinct}",
                corroborations=distinct,
            )
            # A corroborating read adds evidence; it does not re-collect the person, so it writes a
            # provenance row and nothing else. insert_entity here would rewrite the lead from a dict of
            # NULLs and mint an identifier out of a value the verifier never fetched.
            db.add_provenance(tenant, entity_id=entity_id, prov=prov, field_name="contact")
    keyspace.publish(org, "job_update", {"job": "verify_leads", "checked": checked})
    return {"org8": org, "checked": checked, "corroborated": corroborated}


async def gate_batch(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    """Run the consumer gate over entities written without a decision."""
    return await asyncio.to_thread(_gate_batch_sync, ctx, org8)


def _gate_batch_sync(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    settings = _settings_for(rt, org)
    tenant = _tenant(rt, org)
    # "never gated" cannot be entity_role IS NULL: 001 makes that column NOT NULL DEFAULT 'consumer',
    # so the predicate matches zero rows forever and the job silently does nothing. The rows that have
    # not been decided are the ones still sitting on the DDL default — score 0 with the default role —
    # which is also exactly what idx_entity_role_score (org_id, entity_role, consumer_score) is for.
    rows = tenant.query(
        f"SELECT e.id, e.source_platform, e.name, "
        f"  (SELECT i.id_value FROM {tenant.schema}.osint_identifiers i "
        "    WHERE i.org_id = e.org_id AND i.entity_id = e.id AND i.id_type = 'handle' "
        "    ORDER BY i.first_seen_at ASC LIMIT 1) AS handle, "
        f"  (SELECT s.headline FROM {tenant.schema}.osint_signals s "
        "    WHERE s.org_id = e.org_id AND s.entity_id = e.id "
        "    ORDER BY s.collected_at DESC LIMIT 1) AS headline "
        f"FROM {tenant.schema}.osint_entities e "
        "WHERE e.org_id = %s AND e.entity_role = 'consumer' AND e.consumer_score = 0 "
        "ORDER BY e.created_at ASC LIMIT %s",
        (tenant.org_id,
         validate.bounded_int(settings.get("gate_batch_limit", 100), lo=1, hi=1000, field="gate_limit")),
    )
    rt.gate.reset_budget()
    by_role: dict[str, int] = {}
    for row in rows:
        try:
            item = CollectedItem(
                platform=validate.platform(str(row.get("source_platform") or "web")),
                handle=validate.handle(str(row.get("handle") or "unknown")),
                display_name=validate.free_text(str(row.get("name") or ""), max_len=120),
                # The gate scores the *text*, so a batch fed empty strings would give every stored lead
                # the same score regardless of what was collected about it. The newest headline is the
                # closest thing to the original post that survives in the tenant's own rows.
                text=validate.free_text(str(row.get("headline") or ""), max_len=1000),
            )
        except validate.UnsafeInput as exc:
            by_role[f"refused:{exc.field}"] = by_role.get(f"refused:{exc.field}", 0) + 1
            continue
        decision = rt.gate.classify(item)
        fields = decision.to_entity_fields()
        by_role[fields["entity_role"]] = by_role.get(fields["entity_role"], 0) + 1
        tenant.execute(
            f"UPDATE {tenant.schema}.osint_entities SET entity_role = %s, consumer_score = %s "
            "WHERE id = %s AND org_id = %s",
            (fields["entity_role"], fields["consumer_score"], str(row["id"]), tenant.org_id),
        )
    return {"org8": org, "gated": len(rows), "by_role": by_role}


# --------------------------------------------------------------------------- #
# job: crm
# --------------------------------------------------------------------------- #


async def crm_sync_reconcile(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    """Compare tenant leads against ``crm_mirror`` and record the drift.

    Read-only with respect to outreach: the only table written is ``crm_mirror``. A
    reconcile that could touch an outbox row would put a queue-draining process on the
    same code path as a send — the one architectural mistake this layer cannot make twice.
    """
    return await asyncio.to_thread(_reconcile_sync, ctx, org8)


def _reconcile_sync(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    settings = _settings_for(rt, org)
    tenant = _tenant(rt, org)
    leads = tenant.query(
        f"SELECT e.id, e.entity_role, e.consumer_score, e.espo_lead_id, e.updated_at, "
        "  m.external_id, m.synced_at, m.stale "
        f"FROM {tenant.schema}.osint_entities e "
        f"LEFT JOIN {tenant.schema}.crm_mirror m ON m.org_id = e.org_id AND m.entity_id = e.id "
        "WHERE e.org_id = %s AND e.entity_role = 'consumer' ORDER BY e.created_at DESC LIMIT %s",
        (tenant.org_id,
         validate.bounded_int(settings.get("crm_page_size", 200), lo=1, hi=2000, field="crm_page")),
    )
    unsynced = sum(1 for r in leads if not r.get("espo_lead_id"))
    drifted = 0
    for row in leads:
        # Drift is "the entity moved after the mirror was written". espo_lead_id lives on
        # osint_entities (CONTRACT §6), not on crm_mirror, so the join above is what tells us a lead has
        # a CRM record at all; the mirror's own external_id is the CRM's id.
        if not row.get("espo_lead_id") or not row.get("external_id"):
            continue
        synced, updated = row.get("synced_at"), row.get("updated_at")
        if synced is not None and updated is not None and updated > synced:
            drifted += 1
            # Marking the mirror stale is the only write here, and it is a fact about the mirror rather
            # than a claim about a sync: inserting a crm_mirror row for a lead we never pushed would make
            # the console report a CRM record that does not exist, and the next outreach pass would trust
            # it. The push path (api crm sync) owns that row.
            tenant.execute(
                f"UPDATE {tenant.schema}.crm_mirror SET stale = 1 "
                "WHERE org_id = %s AND entity_type = 'lead' AND external_id = %s",
                (tenant.org_id, str(row["external_id"])[:64]),
            )
    return {"org8": org, "compared": len(leads), "unsynced": unsynced, "drifted": drifted}


# --------------------------------------------------------------------------- #
# job: archive / dedupe / canary
# --------------------------------------------------------------------------- #


async def archive_monthly(ctx: Mapping[str, Any], org8: str, dt: str | None = None) -> dict[str, Any]:
    """Export one org-month to ZSTD Parquet and push it to cold storage."""
    return await asyncio.to_thread(_archive_sync, ctx, org8, dt)


def _archive_sync(ctx: Mapping[str, Any], org8: str, dt: str | None) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    month = dt or _last_month()
    tenant = _tenant(rt, org)
    outcomes: dict[str, str] = {}
    for table in ("osint_signals", "osint_provenance", "osint_entities"):
        ok, reason, plan = rt.archiver.attach(org).export(org, month, table)
        if not ok or plan is None:
            outcomes[table] = f"skipped:{reason}"
            continue
        uploaded, upload_reason = rt.uploader.upload_plan(plan)
        outcomes[table] = "archived" if uploaded else f"staged:{upload_reason}"
        if not uploaded:
            continue
        count_rows = tenant.query(
            f"SELECT COUNT(*) AS n FROM {tenant.schema}.{table} WHERE org_id = %s",
            (tenant.org_id,),
        )
        ledger = rows_to_ledger(plan, int(count_rows[0]["n"]) if count_rows else 0,
                                org_id=tenant.org_id)
        tenant.execute(
            f"INSERT INTO {tenant.schema}.archive_ledger "
            "(org_id, dt, table_name, object_key, row_count, sha256, compression) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE row_count = VALUES(row_count), sha256 = VALUES(sha256)",
            (ledger["org_id"], ledger["dt"], ledger["table_name"], ledger["object_key"],
             ledger["row_count"], ledger["sha256"], ledger["compression"]),
        )
    return {"org8": org, "dt": month, "result": outcomes}


def _last_month(now: _dt.datetime | None = None) -> str:
    first = clock.now_ist(now).date().replace(day=1)
    return (first - _dt.timedelta(days=1)).strftime("%Y-%m")


async def dedupe_nightly(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    """Merge entities that share a normalised identifier.

    Nightly rather than inline: a merge rewrites child rows, and doing that inside a
    collection tick turns a data-quality job into a lock storm on the busiest table.
    """
    return await asyncio.to_thread(_dedupe_sync, ctx, org8)


def _dedupe_sync(ctx: Mapping[str, Any], org8: str) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8)
    tenant = _tenant(rt, org)
    dupes = tenant.query(
        # The survivor is chosen, not inherited. MIN(entity_id) over a uuid picks a record at random,
        # and a random one can be a bot or an already-merged tombstone — which would bury the good lead
        # under it and lose the consumer a scored row the console had already shown the owner.
        "SELECT d.entity_id AS entity_id, d.survivor_id AS survivor_id FROM ("
        "  SELECT DISTINCT i.entity_id AS entity_id, "
        f"    (SELECT i2.entity_id FROM {tenant.schema}.osint_identifiers i2 "
        f"     JOIN {tenant.schema}.osint_entities e2 ON e2.org_id = i2.org_id AND e2.id = i2.entity_id "
        "      WHERE i2.org_id = i.org_id AND i2.id_type = i.id_type AND i2.id_value = i.id_value "
        "        AND e2.merged_into_id IS NULL AND e2.entity_role <> 'suppressed' "
        "      ORDER BY e2.consumer_score DESC, e2.first_seen_at ASC, i2.entity_id ASC LIMIT 1"
        "    ) AS survivor_id "
        f"  FROM {tenant.schema}.osint_identifiers i "
        f"  JOIN {tenant.schema}.osint_entities e ON e.org_id = i.org_id AND e.id = i.entity_id "
        "    AND e.merged_into_id IS NULL "
        "  WHERE i.org_id = %s"
        ") d WHERE d.survivor_id IS NOT NULL AND d.entity_id <> d.survivor_id LIMIT %s",
        (tenant.org_id,
         validate.bounded_int(rt.budget.jobs * 25, lo=1, hi=5000, field="dedupe_limit")),
    )
    merged = 0
    for row in dupes:
        loser = validate.uuid4(row["entity_id"], "entity_id")
        winner = validate.uuid4(row["survivor_id"], "survivor_id")
        if loser == winner:
            continue
        tenant.conn.begin()
        try:
            # Evidence accumulates on the survivor. Both tables can already hold the loser's row on
            # the winner — uq_identifier is unique across the table, uq_signal_origin across
            # (platform, entity_id, url) — so the copy that cannot move goes before the move.
            tenant.execute(
                f"DELETE d FROM {tenant.schema}.osint_identifiers d "
                f"JOIN {tenant.schema}.osint_identifiers w ON w.org_id = d.org_id "
                "  AND w.id_type = d.id_type AND w.platform = d.platform AND w.id_value = d.id_value "
                "  AND w.entity_id = %s "
                "WHERE d.org_id = %s AND d.entity_id = %s",
                (winner, tenant.org_id, loser),
            )
            tenant.execute(
                f"UPDATE {tenant.schema}.osint_identifiers SET entity_id = %s "
                "WHERE org_id = %s AND entity_id = %s",
                (winner, tenant.org_id, loser),
            )
            tenant.execute(
                f"DELETE s FROM {tenant.schema}.osint_signals s "
                f"JOIN {tenant.schema}.osint_signals w ON w.org_id = s.org_id "
                "  AND w.platform = s.platform AND w.source_url = s.source_url AND w.entity_id = %s "
                "WHERE s.org_id = %s AND s.entity_id = %s",
                (winner, tenant.org_id, loser),
            )
            for table in ("osint_signals", "osint_provenance"):
                tenant.execute(
                    f"UPDATE {tenant.schema}.{table} SET entity_id = %s WHERE org_id = %s AND entity_id = %s",
                    (winner, tenant.org_id, loser),
                )
            # The loser becomes a tombstone rather than going away. DELETE is what the schema is
            # shaped to survive — fk_tap_entity is ON DELETE SET NULL, so deleting a merged lead would
            # sever the owner's proof-of-approval from the person it approved, and provenance would
            # cascade too. chk_entity_merged_suppressed requires the role change, and
            # chk_entity_suppression_reason requires the reason.
            tenant.execute(
                f"UPDATE {tenant.schema}.osint_entities SET merged_into_id = %s, entity_role = 'suppressed', "
                "suppression_reason = %s, dedupe_hash = NULL WHERE id = %s AND org_id = %s",
                (winner, f"merged:{winner[:8]}", loser, tenant.org_id),
            )
            # A mirror row for a tombstone is not a live CRM record. EspoCRM keeps the duplicate until
            # the push path closes it; the mirror must not keep asserting one side of that lie.
            tenant.execute(
                f"DELETE FROM {tenant.schema}.crm_mirror WHERE org_id = %s AND entity_id = %s",
                (tenant.org_id, loser),
            )
            tenant.conn.commit()
            merged += 1
        except Exception:  # noqa: BLE001 - one bad pair must not stop the sweep
            tenant.conn.rollback()
    return {"org8": org, "candidates": len(dupes), "merged": merged}


async def canary_probe(ctx: Mapping[str, Any], org8: str | None = None) -> dict[str, Any]:
    """Cheap, non-scraping health check for the console and the verify scripts.

    Touches each dependency exactly once, with a bound, and never a real target URL: a
    canary that scrapes is a canary that gets us rate-limited by its own monitoring.
    """
    return await asyncio.to_thread(_canary_sync, ctx, org8)


def _canary_sync(ctx: Mapping[str, Any], org8: str | None) -> dict[str, Any]:
    rt = _rt(ctx)
    org = _org(ctx, org8) if (org8 or ctx.get("org8")) else _CONTROL_ORG
    report: dict[str, Any] = {"ok": True, "ist_day": clock.ist_day(), "send_window": tenancy.window_state()}
    try:
        report["control"] = bool(rt.control.query("SELECT 1 AS ping", ()))
    except Exception as exc:  # noqa: BLE001
        report["control"] = f"error:{type(exc).__name__}"
        report["ok"] = False
    keyspace = rt.keyspace(org, {})
    probe_key = f"{redis_keys.PREFIX}:{org}:canary"
    try:
        keyspace.redis.set(probe_key, "1", ex=30, nx=False)
        report["redis"] = str(keyspace.redis.get(probe_key)) == "1"
    except Exception as exc:  # noqa: BLE001
        report["redis"] = f"error:{type(exc).__name__}"
        report["ok"] = False
    report["memory_available_mb"] = rt.runner.available_memory_mb()
    try:
        rt.runner.assert_tier2_admissible()
        report["tier2_admissible"] = True
    except MemoryFloorRefused as exc:
        # Not an outage: the box is too tight for a burst right now and Tier0/1 carry on.
        report["tier2_admissible"] = False
        report["tier2_refused"] = f"available={exc.available_mb} floor={exc.floor_mb}"
    report["scope_mechanism"] = rt.runner.has_scope_mechanism()
    report["tools"] = {tool: rt.runner.available(tool) for tool in ("render", "attest", "farm", "harvest")}
    report["geocoder"] = rt.pin_index.health() if hasattr(rt.pin_index, "health") else "absent"
    report["gate_thresholds"] = {"accept": rt.gate.thresholds.accept, "drop": rt.gate.thresholds.drop}
    return report


#: What ``settings.py`` registers with ARQ. These names are the api's contract.
JOB_FUNCTIONS: tuple[Callable[..., Any], ...] = (
    discover,
    poll_signals,
    enrich_one,
    enrich_bulk,
    verify_leads,
    gate_batch,
    crm_sync_reconcile,
    archive_monthly,
    dedupe_nightly,
    canary_probe,
)

#: Ops-screen view of the waterfall: what runs where and what it may cost.
TIER_TABLE: tuple[dict[str, Any], ...] = enrich_mod.TIER_TABLE
