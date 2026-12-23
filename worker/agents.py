"""The six autonomous agents, as ARQ jobs over the jobs that already exist.

The owner blueprint asks for six agents. This module is the worker's whole side of
that: one registry (:data:`AGENTS`), one run function per agent, and one structured
result shape. It is deliberately a thin layer, not a second pipeline:

* an agent that has a job to call calls it (sentinel -> ``gate_batch``,
  detective -> ``enrich_bulk``, scout -> the existing poll path);
* an agent with nothing to call says so (``skipped: not_wired``) rather than
  inventing work or data;
* no agent sends anything to a human. The worker has no send path at all, and a
  strategist or concierge that could draft and dispatch a message would be the
  first one.

Every run returns the same five fields::

    {"agent": "scout", "org8": "aa11bb22",
     "actions": ["due:hyper_hot=2", "poll_signals:polled=3"],
     "skipped": [{"what": "poll_signals", "reason": "no_due_watch_rows"}],
     "errors":  [{"where": "competitor_watchlist", "error": "OperationalError"}]}

``actions`` are things that happened, ``skipped`` are things deliberately not done
with the reason, ``errors`` are things that failed. A run that did nothing is not a
success and is not dressed as one.

Time budget
-----------
The scheduler bounds every per-org call with ``asyncio.wait_for`` (settings.fanout).
That is the outer line of defence. Each agent also carries its own deadline
(:class:`RunBudget`, a few seconds; an org's ``agent_budget_s`` setting can lower
it) and checks it between steps, so a slow dependency inside an agent is stopped
before the tick timeout has to be. The budget cannot kill a thread that
``asyncio.to_thread`` already started -- cancelling the await does not stop the
subprocess -- which is exactly why the work is also chunked small.

Idempotency
-----------
Where a repeated fire would duplicate work, the existing Redis key helper is used:
scout claims ``k:<org8>:idem:agent_scout:<day>:<6h bucket>`` before triggering a
poll. Agents that call a job with its own lease or dedupe (``enrich_bulk`` claims
rows, ``gate_batch`` only selects undecided ones) do not add a second lock: two
locks over one resource is how the first one gets ignored.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from collectors import validate
from worker import clock, db, jobs, redis_keys

logger = logging.getLogger("kalki.agent")

#: Fairness/bookkeeping pseudo-org, the same one settings.fanout uses for the beat.
CONTROL_ORG: str = "kalki000"

#: Matches settings.probe: three missed 90 s passes before the loop is called dead.
TICK_STALE_S: int = 300

#: Internal per-run deadline. A few seconds, well under the 90 s tick budget.
DEFAULT_BUDGET_S: float = 5.0
MIN_BUDGET_S: float = 0.5
MAX_BUDGET_S: float = 15.0

#: At most this many watchlist rows are examined per org per scout run.
SCOUT_MAX_ROWS: int = 50

#: At most this many enrichment jobs are claimed per detective run.
DETECTIVE_MAX_JOBS: int = 10


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class AgentSpec:
    """One agent, described as data so the registry and the tests read the same thing.

    ``trigger`` is ``cron`` (settings.CRON_SPECS has exactly one entry) or ``event``
    (registered as a JOB_FUNCTION only, submitted by whatever raises the event).
    ``wires`` names the existing job the agent calls, or ``no-op`` when there is
    nothing honest to call yet.
    """

    name: str
    role: str
    trigger: str
    schedule: str
    wires: str
    global_tick: bool = False


#: All six, in blueprint order. The names are ARQ-visible: ``fanout_<name>`` for a
#: cron agent, the function name itself for an event agent.
AGENTS: tuple[AgentSpec, ...] = (
    AgentSpec(
        name="scout",
        role="competitor discovery",
        trigger="cron",
        schedule="every 6h",
        wires="poll_signals (competitor_watchlist due rows)",
    ),
    AgentSpec(
        name="sentinel",
        role="real-time signal judge",
        trigger="cron",
        schedule="every 2 min",
        wires="gate_batch",
    ),
    AgentSpec(
        name="detective",
        role="enrichment orchestrator",
        trigger="event",
        schedule="",
        wires="enrich_bulk",
    ),
    AgentSpec(
        name="strategist",
        role="outreach decision engine",
        trigger="event",
        schedule="",
        wires="no-op",
    ),
    AgentSpec(
        name="concierge",
        role="reply assistant (webhook)",
        trigger="event",
        schedule="",
        wires="no-op",
    ),
    AgentSpec(
        name="guardian",
        role="self-healing ops watchdog",
        trigger="cron",
        schedule="every 10 min",
        wires="probe-equivalent health reads",
        global_tick=True,
    ),
)

REGISTRY: dict[str, AgentSpec] = {spec.name: spec for spec in AGENTS}


# --------------------------------------------------------------------------- #
# result shape, budget, small helpers
# --------------------------------------------------------------------------- #


def result(
    name: str,
    org8: str = "",
    *,
    actions: list[str] | None = None,
    skipped: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The one shape every agent returns. Never a bare True/False."""
    return {
        "agent": name,
        "org8": org8 or "",
        "actions": list(actions or ()),
        "skipped": list(skipped or ()),
        "errors": list(errors or ()),
    }


class RunBudget:
    """A monotonic deadline for one agent run.

    Deliberately tiny: the point is that every loop can ask ``expired()`` and every
    long call can be wrapped with ``remaining()``. It is not a scheduler.
    """

    __slots__ = ("_clock", "_deadline")

    def __init__(self, clock_fn: Callable[[], float], seconds: float) -> None:
        self._clock = clock_fn
        self._deadline = float(clock_fn()) + max(0.0, float(seconds))

    def remaining(self) -> float:
        return max(0.0, self._deadline - float(self._clock()))

    def expired(self) -> bool:
        return self.remaining() <= 0.0


def budget_seconds(settings: Mapping[str, Any] | None = None) -> float:
    """The per-run budget, clamped: an org setting can lower it, never remove it."""
    raw = (settings or {}).get("agent_budget_s", DEFAULT_BUDGET_S)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_BUDGET_S
    return max(MIN_BUDGET_S, min(MAX_BUDGET_S, value))


def _rt(ctx: Mapping[str, Any]) -> jobs.Runtime:
    rt = ctx.get("rt") if isinstance(ctx, Mapping) else None
    if not isinstance(rt, jobs.Runtime):
        raise RuntimeError("worker runtime not initialised (on_startup did not run)")
    return rt


def _org(ctx: Mapping[str, Any], org8: Any) -> str:
    return validate.org8(org8 or ctx.get("org8", ""))


def _label_org(ctx: Mapping[str, Any], org8: Any) -> str:
    """For a no-op: name the org when there is one, stay quiet when there is not."""
    raw = str(org8 or (ctx.get("org8") if isinstance(ctx, Mapping) else "") or "")
    return validate.org8(raw) if raw else ""


def _org_id(rt: jobs.Runtime, org8: str) -> str:
    """``orgs.id`` for an org8, cached on the runtime like jobs._org_uuid does."""
    org = validate.org8(org8)
    if org not in rt.org_ids:
        rt.org_ids[org] = db.org_uuid(rt.control, org)
    return rt.org_ids[org]


def _tenant(rt: jobs.Runtime, org8: str) -> db.TenantHandle:
    org = validate.org8(org8)
    return db.TenantHandle.open(org, rt.pool_for(org), org_id=_org_id(rt, org))


def _settings_for(rt: jobs.Runtime, org8: str) -> Mapping[str, Any]:
    return db.org_settings(rt.control, _org_id(rt, org8))


async def _bounded(
    work: Any,
    budget: RunBudget,
    *,
    where: str,
    errors: list[dict[str, Any]],
) -> Any:
    """Await one step under what is left of the budget, recording instead of raising.

    The caller gets ``None`` on timeout or failure, with the reason in ``errors`` --
    the same degrade-never-crash rule the jobs follow.
    """
    left = budget.remaining()
    if left <= 0.0:
        errors.append({"where": where, "error": "budget_exhausted"})
        return None
    try:
        return await asyncio.wait_for(work, timeout=left)
    except TimeoutError:
        errors.append({"where": where, "error": "timeout"})
        return None
    except Exception as exc:  # noqa: BLE001 - an agent reports, it does not crash the tick
        errors.append({"where": where, "error": type(exc).__name__})
        return None


async def _call(
    fn: Callable[..., Any],
    *args: Any,
    budget: RunBudget,
    where: str,
    errors: list[dict[str, Any]],
) -> Any:
    """Run one synchronous call in a worker thread under what is left of the budget.

    The DB and Redis clients are synchronous. Called straight from an agent coroutine
    they block the event loop, and ``asyncio.wait_for`` cannot cancel a synchronous
    call -- it only regains control when the call returns. ``asyncio.to_thread`` makes
    the deadline real again: the loop keeps turning even when the call does not.
    """
    return await _bounded(asyncio.to_thread(fn, *args), budget, where=where, errors=errors)


# --------------------------------------------------------------------------- #
# priority tiers -- the maths the watchlist will use once it has the columns
# --------------------------------------------------------------------------- #

HYPER_HOT = "hyper_hot"
WARM = "warm"
COLD = "cold"

#: (min, max) seconds per tier, straight from the owner blueprint.
TIER_BANDS_S: Mapping[str, tuple[int, int]] = {
    HYPER_HOT: (3 * 60, 8 * 60),        # 3-8 min
    WARM: (25 * 60, 45 * 60),           # 25-45 min
    COLD: (12 * 3600, 24 * 3600),       # 12-24 h
}

_TIER_SCORE_FLOOR: Mapping[str, int] = {HYPER_HOT: 70, WARM: 40, COLD: 0}
_TIER_SCORE_CEIL: Mapping[str, int] = {HYPER_HOT: 100, WARM: 69, COLD: 39}

#: Stand-in for competitor_watchlist.priority_score, which 001 does not have.
#: watch_kind is the only priority-ish column the table does declare; the mapping
#: is documented here so it is one decision to replace, not a rule buried in SQL.
_WATCH_KIND_SCORE: Mapping[str, int] = {"direct": 85, "adjacent": 55, "aspiring": 15, "archived": 5}
_WATCH_KIND_DEFAULT_SCORE: int = 15


def _score(priority_score: Any) -> int:
    try:
        return max(0, min(100, int(priority_score)))
    except (TypeError, ValueError):
        return 0


def tier_for_score(priority_score: Any) -> str:
    """3-tier priority from a 0-100 score. Higher score -> hotter tier."""
    score = _score(priority_score)
    if score >= _TIER_SCORE_FLOOR[HYPER_HOT]:
        return HYPER_HOT
    if score >= _TIER_SCORE_FLOOR[WARM]:
        return WARM
    return COLD


def poll_interval_s(priority_score: Any) -> int:
    """Seconds until the next poll, inside the tier's band and shorter for a hotter score.

    Clamped to the band's own score range first, so a warm 69 can never poll faster
    than a hyper_hot 70 -- the tier is the promise, the score only positions within it.
    """
    score = _score(priority_score)
    tier = tier_for_score(score)
    lo, hi = TIER_BANDS_S[tier]
    floor, ceil = _TIER_SCORE_FLOOR[tier], _TIER_SCORE_CEIL[tier]
    position = (score - floor) / max(1, ceil - floor)
    return int(round(hi - (hi - lo) * position))


def tier_for_watch_kind(watch_kind: Any) -> str:
    return tier_for_score(_WATCH_KIND_SCORE.get(str(watch_kind or "").strip().lower(), _WATCH_KIND_DEFAULT_SCORE))


def watch_interval_s(watch_kind: Any) -> int:
    return poll_interval_s(
        _WATCH_KIND_SCORE.get(str(watch_kind or "").strip().lower(), _WATCH_KIND_DEFAULT_SCORE)
    )


def _as_utc(value: Any) -> _dt.datetime | None:
    """A DATETIME column as aware UTC. Naive values are UTC (the session's offset)."""
    if isinstance(value, _dt.datetime):
        stamp = value
    elif isinstance(value, str) and value.strip():
        try:
            stamp = _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_dt.timezone.utc)
    return stamp.astimezone(_dt.timezone.utc)


def is_due(last_seen_at: Any, interval_s: int, *, now: _dt.datetime | None = None) -> bool:
    """Is this watch row due for a poll?

    ``last_seen_at`` is the only timestamp competitor_watchlist declares -- there is
    no ``next_poll_at`` -- so due-ness is recomputed from it on every run. A row
    that was never seen is due; an unreadable timestamp is treated as due rather
    than hidden forever.
    """
    seen = _as_utc(last_seen_at)
    if seen is None:
        return True
    current = (now or clock.now_ist()).astimezone(_dt.timezone.utc)
    return (current - seen).total_seconds() >= max(0, int(interval_s))


# --------------------------------------------------------------------------- #
# agents
# --------------------------------------------------------------------------- #


#: The only columns 001 gives competitor_watchlist that this agent reads. No
#: next_poll_at, no priority_score -- see scout() for what that costs.
_SCOUT_SQL = (
    "SELECT id, name, domain, platform, handle, watch_kind, last_seen_at "
    "FROM {schema}.competitor_watchlist "
    "WHERE org_id = %s AND active = 1 "
    "ORDER BY last_seen_at IS NULL DESC, last_seen_at ASC LIMIT %s"
)


async def scout(ctx: Mapping[str, Any], org8: str | None = None) -> dict[str, Any]:
    """Competitor discovery: find due watchlist rows and trigger a poll.

    GAP, reported rather than papered over: ``competitor_watchlist`` (001) has no
    ``next_poll_at`` and no ``priority_score``, and no collector consumes its
    handle/domain yet. So this agent:

    * derives the tier from ``watch_kind`` (the mapping above) instead of a score;
    * treats ``last_seen_at`` as the last-poll marker and recomputes due-ness;
    * triggers the existing per-org poll path (``jobs.poll_signals``) when anything
      is due -- it does not pretend the watch row itself was polled;
    * writes nothing back to the watchlist. Updating ``last_seen_at`` on a poll we
      did not perform for that competitor would be a lie, and the schema may not be
      altered from here.

    Once 001 gains the two columns (or a watch-aware collector lands), only
    :func:`tier_for_watch_kind` and the SQL above change.
    """
    rt = _rt(ctx)
    org = _org(ctx, org8)
    actions: list[str] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    budget = RunBudget(rt.clock_fn, budget_seconds())
    if budget.expired():
        return result("scout", org, skipped=[{"what": "scout", "reason": "budget"}])

    tenant = await _call(_tenant, rt, org, budget=budget, where="tenant", errors=errors)
    if tenant is None:
        return result("scout", org, errors=errors)
    rows = await _call(
        tenant.query,
        _SCOUT_SQL.format(schema=tenant.schema),
        (tenant.org_id, validate.bounded_int(SCOUT_MAX_ROWS, lo=1, hi=200, field="scout_limit")),
        budget=budget,
        where="competitor_watchlist",
        errors=errors,
    )
    if rows is None:
        return result("scout", org, errors=errors)

    now = clock.now_ist()
    due: Counter[str] = Counter()
    for row in rows:
        if budget.expired():
            skipped.append({"what": "watch_scan", "reason": "budget", "examined": sum(due.values())})
            break
        kind = row.get("watch_kind")
        if is_due(row.get("last_seen_at"), watch_interval_s(kind), now=now):
            due[tier_for_watch_kind(kind)] += 1

    for tier in (HYPER_HOT, WARM, COLD):
        if due[tier]:
            actions.append(f"due:{tier}={due[tier]}")

    if not due:
        skipped.append({"what": "poll_signals", "reason": "no_due_watch_rows"})
        return result("scout", org, actions=actions, skipped=skipped, errors=errors)

    keyspace = rt.keyspace(org, {})
    token = f"{clock.ist_day()}:{clock.ist_hour() // 6}"
    claimed = await _call(
        keyspace.claim_idempotent, org, "agent_scout", token, budget=budget, where="claim", errors=errors
    )
    if claimed is None:
        return result("scout", org, actions=actions, skipped=skipped, errors=errors)
    if not claimed:
        skipped.append({"what": "poll_signals", "reason": "already_ran_bucket", "token": token})
        return result("scout", org, actions=actions, skipped=skipped, errors=errors)

    payload = await _bounded(jobs.poll_signals(ctx, org), budget, where="poll_signals", errors=errors)
    if payload is not None:
        counters = ",".join(
            f"{key}={payload.get(key, 0)}" for key in ("polled", "deltas", "stored", "queued") if key in payload
        )
        actions.append(f"poll_signals:{counters}")
    return result("scout", org, actions=actions, skipped=skipped, errors=errors)


async def sentinel(ctx: Mapping[str, Any], org8: str | None = None) -> dict[str, Any]:
    """Real-time signal judge: run the existing gate over undecided entities.

    The gate *is* the judge (consumer / bot / noise / rival), and ``gate_batch`` is
    already the bounded, local-only way to apply it. ``poll_signals`` is the network
    path and keeps its own 15-minute cron slot; running it every two minutes from
    here would double-poll every source for no extra judgement.
    """
    rt = _rt(ctx)
    org = _org(ctx, org8)
    actions: list[str] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    # The settings row is a sync DB read: fetch it off the loop under a bootstrap
    # deadline, then size the run budget from what it returned.
    boot = RunBudget(rt.clock_fn, DEFAULT_BUDGET_S)
    settings = await _call(_settings_for, rt, org, budget=boot, where="settings", errors=errors)
    if settings is None:
        return result("sentinel", org, errors=errors)
    budget = RunBudget(rt.clock_fn, budget_seconds(settings))
    payload = await _bounded(jobs.gate_batch(ctx, org), budget, where="gate_batch", errors=errors)
    if payload is not None:
        gated = int(payload.get("gated", 0) or 0)
        actions.append(f"gate_batch:gated={gated}")
        roles = payload.get("by_role") or {}
        if roles:
            actions.append("roles:" + ",".join(f"{key}={roles[key]}" for key in sorted(roles)))
        if not gated:
            skipped.append({"what": "gate_batch", "reason": "no_undecided_rows"})
    return result("sentinel", org, actions=actions, skipped=skipped, errors=errors)


async def detective(ctx: Mapping[str, Any], org8: str | None = None, limit: int = 0) -> dict[str, Any]:
    """Enrichment orchestrator: drain a small slice of an org's claim queue.

    Event-triggered, so it is registered as a job function and never on the cron
    table. The queue's own lease (``enrichment_jobs`` claim + Redis job lock) is the
    idempotency; a second detective on the same org simply finds nothing to claim.
    """
    rt = _rt(ctx)
    org = _org(ctx, org8)
    actions: list[str] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    boot = RunBudget(rt.clock_fn, DEFAULT_BUDGET_S)
    settings = await _call(_settings_for, rt, org, budget=boot, where="settings", errors=errors)
    if settings is None:
        return result("detective", org, errors=errors)
    budget = RunBudget(rt.clock_fn, budget_seconds(settings))
    cap = validate.bounded_int(int(limit or db.CLAIM_BATCH), lo=1, hi=DETECTIVE_MAX_JOBS, field="detective_limit")
    payload = await _bounded(jobs.enrich_bulk(ctx, org, cap), budget, where="enrich_bulk", errors=errors)
    if payload is not None:
        actions.append(f"enrich_bulk:claimed={payload.get('claimed', 0)},processed={payload.get('processed', 0)}")
        if not payload.get("claimed"):
            skipped.append({"what": "enrich_bulk", "reason": "empty_claim_queue"})
    return result("detective", org, actions=actions, skipped=skipped, errors=errors)


async def strategist(ctx: Mapping[str, Any], org8: str | None = None) -> dict[str, Any]:
    """Outreach decision engine -- not wired, and it does not improvise.

    There is no outreach-decision job in the worker, and there must not be a send
    one: the Tap Law keeps dispatch above this layer. When the api grows a decision
    job, this function calls it; until then the honest answer is that it skipped.
    """
    return result(
        "strategist",
        _label_org(ctx, org8),
        skipped=[
            {
                "what": "strategist",
                "reason": "not_wired",
                "detail": "no outreach-decision job exists; dispatch is above the worker",
            }
        ],
    )


async def concierge(ctx: Mapping[str, Any], org8: str | None = None) -> dict[str, Any]:
    """Reply assistant on webhook -- not wired: the worker has no reply path.

    A webhook handler would live in the api, and any reply it drafts would leave
    through the same dispatch layer as outreach. Inventing a reply here would put
    a second message path in the one process that must never have one.
    """
    return result(
        "concierge",
        _label_org(ctx, org8),
        skipped=[
            {
                "what": "concierge",
                "reason": "not_wired",
                "detail": "no reply/webhook job exists in the worker",
            }
        ],
    )


async def guardian(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Ops watchdog: the same facts ``settings.probe`` checks, read through the runtime.

    It reports; it does not "heal" by restarting anything -- a worker that can
    restart itself from inside a job is a worker that can mask the failure the
    container healthcheck exists to see. The one write is an SSE event on the
    control org's existing channel (only when degraded), plus the warning log.
    No control-plane row is written: the worker's control handle is for reads,
    and the audit ledger is the api's to append.
    """
    rt = _rt(ctx)
    actions: list[str] = []
    errors: list[dict[str, Any]] = []
    keyspace = rt.keyspace(CONTROL_ORG, {})
    budget = RunBudget(rt.clock_fn, DEFAULT_BUDGET_S)

    rows = await _call(rt.control.query, "SELECT 1 AS ping", (), budget=budget, where="control", errors=errors)
    if rows is None:
        control = "down"
    elif rows:
        control = "up"
    else:
        control = "silent"
    actions.append(f"control:{control}")

    pong = await _call(keyspace.redis.ping, budget=budget, where="redis", errors=errors)
    if pong is None:
        redis_state = "down"
    else:
        redis_state = "up" if pong else "silent"
    actions.append(f"redis:{redis_state}")

    mem_mb = await _call(rt.runner.available_memory_mb, budget=budget, where="memory", errors=errors)
    floor_mb = int(getattr(rt.runner, "mem_floor_mb", 0) or 0)
    if mem_mb is None:
        actions.append("mem:unknown")
    elif floor_mb and mem_mb < floor_mb:
        errors.append({"where": "memory", "error": "below_floor", "available_mb": mem_mb, "floor_mb": floor_mb})
        actions.append(f"mem:{mem_mb}mb")
    else:
        actions.append(f"mem:{mem_mb}mb")

    tick_age: float | None = None
    if redis_state == "up":
        # Wall clock, matching the beat that settings.fanout writes (redis_keys.beat's
        # default), not the runtime's monotonic budget clock.
        tick_age = await _call(redis_keys.tick_age_s, keyspace.redis, budget=budget, where="tick", errors=errors)
        if tick_age is None or tick_age > TICK_STALE_S:
            errors.append(
                {
                    "where": "tick",
                    "error": "stale" if tick_age is not None else "never",
                    "age_s": None if tick_age is None else int(tick_age),
                }
            )
        actions.append("tick:never" if tick_age is None else f"tick:{int(tick_age)}s")

    if errors:
        summary = ", ".join(f"{entry.get('where')}:{entry.get('error')}" for entry in errors)
        logger.warning("GUARDIAN-AGENT degraded: %s", summary)
        reported = await _call(
            keyspace.publish,
            CONTROL_ORG,
            "ops_health",
            {
                "agent": "guardian",
                "degraded": [f"{entry.get('where')}:{entry.get('error')}" for entry in errors],
                "mem_mb": -1 if mem_mb is None else int(mem_mb),
                "tick_age_s": -1 if tick_age is None else int(tick_age),
            },
            budget=budget,
            where="publish",
            errors=errors,
        )
        if reported is not None:
            actions.append("reported:ops_health")
    return result("guardian", "", actions=actions, errors=errors)


# --------------------------------------------------------------------------- #
# wiring
# --------------------------------------------------------------------------- #


def _global_tick(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Mark a runner for settings.fanout: call once per tick, not once per org."""
    fn.global_tick = True  # type: ignore[attr-defined]
    return fn


# guardian is the only global agent
_global_tick(guardian)

#: name -> the function the cron/fanout table and the event queue address.
AGENT_RUNNERS: dict[str, Callable[..., Any]] = {
    "scout": scout,
    "sentinel": sentinel,
    "detective": detective,
    "strategist": strategist,
    "concierge": concierge,
    "guardian": guardian,
}

#: Event-triggered agents are registered with ARQ directly (no cron entry).
EVENT_AGENT_FUNCTIONS: tuple[Callable[..., Any], ...] = tuple(
    AGENT_RUNNERS[spec.name] for spec in AGENTS if spec.trigger == "event"
)

#: Cron agents are reached through settings.fanout, so only their names are needed.
CRON_AGENT_NAMES: tuple[str, ...] = tuple(spec.name for spec in AGENTS if spec.trigger == "cron")

__all__ = [
    "AGENTS",
    "AGENT_RUNNERS",
    "AgentSpec",
    "COLD",
    "CONTROL_ORG",
    "CRON_AGENT_NAMES",
    "DEFAULT_BUDGET_S",
    "EVENT_AGENT_FUNCTIONS",
    "HYPER_HOT",
    "REGISTRY",
    "RunBudget",
    "TICK_STALE_S",
    "TIER_BANDS_S",
    "WARM",
    "budget_seconds",
    "concierge",
    "detective",
    "guardian",
    "is_due",
    "poll_interval_s",
    "result",
    "scout",
    "sentinel",
    "strategist",
    "tier_for_score",
    "tier_for_watch_kind",
    "watch_interval_s",
]
