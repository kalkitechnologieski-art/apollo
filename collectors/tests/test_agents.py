"""The six agents: registry uniqueness, priority maths, honest reports.

No network, no Redis, no database -- the same FakeConn/FakeRedis/RuntimeBuilder
the persistence tests use. What is asserted is behaviour the blueprint claims and
the tenant schema can support; for what it cannot (a watchlist with no
next_poll_at or priority_score), that the agent says so instead of inventing it.

The last group is the guard: an agent that could send to a human would be the
first send path in the worker, so the source and the run transcripts are both
checked for one.
"""

from __future__ import annotations

import ast
import datetime as _dt
import inspect
import time

import pytest

from collectors import memory as memory_mod
from collectors.tests.conftest import (
    FIXED_IST,
    ORG_A,
    FakeClock,
    ctx_for,
    run_job,
    write_meminfo,
)
from worker import agents, clock, redis_keys, settings

NAIVE_UTC = _dt.timezone.utc


# --------------------------------------------------------------------------- #
# registry and wiring
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_registry_is_six_unique_agents() -> None:
    names = [spec.name for spec in agents.AGENTS]
    assert len(names) == 6
    assert len(set(names)) == 6
    assert set(agents.REGISTRY) == set(names)
    assert set(agents.AGENT_RUNNERS) == set(names)
    for spec in agents.AGENTS:
        assert spec.trigger in {"cron", "event"}
        marked = bool(getattr(agents.AGENT_RUNNERS[spec.name], "global_tick", False))
        assert marked is spec.global_tick, f"{spec.name} global_tick flag disagrees with the registry"


@pytest.mark.unit
def test_cron_and_job_tables_register_each_agent_once() -> None:
    cron_names = [spec.job.split(":", 1)[1] for spec in settings.CRON_SPECS if spec.job.startswith("agents:")]
    assert len(cron_names) == len(set(cron_names)), "one cron entry per scheduled agent"
    assert set(cron_names) == set(agents.CRON_AGENT_NAMES)
    for name in cron_names:
        assert name in settings._JOB_BY_NAME

    event_names = {spec.name for spec in agents.AGENTS if spec.trigger == "event"}
    assert event_names == {"detective", "strategist", "concierge"}
    assert not (set(cron_names) & event_names), "event agents must not also be on the cron table"

    registered = {fn.__name__ for fn in settings.JOB_FUNCTIONS}
    assert {fn.__name__ for fn in agents.EVENT_AGENT_FUNCTIONS} <= registered
    fanouts = {fn.__name__ for fn in settings.FANOUT_JOBS}
    assert {f"fanout_{name}" for name in cron_names} <= fanouts


@pytest.mark.unit
def test_cron_schedule_matches_the_blueprint() -> None:
    by_name = {spec.job.split(":", 1)[1]: spec for spec in settings.CRON_SPECS if spec.job.startswith("agents:")}
    assert list(by_name["scout"].hour) == [0, 6, 12, 18], "scout every 6 h"
    assert list(by_name["guardian"].minute) == [8, 18, 28, 38, 48, 58], "guardian every 10 min"
    sentinel_minutes = list(by_name["sentinel"].minute)
    assert sentinel_minutes[:3] == [1, 3, 5] and len(sentinel_minutes) == 30, "sentinel every 2 min"


# --------------------------------------------------------------------------- #
# priority tiers
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_priority_tiers_stay_inside_the_blueprint_bands() -> None:
    for score in range(0, 101):
        tier = agents.tier_for_score(score)
        lo, hi = agents.TIER_BANDS_S[tier]
        assert lo <= agents.poll_interval_s(score) <= hi
    assert agents.tier_for_score(100) == agents.HYPER_HOT
    assert agents.tier_for_score(70) == agents.HYPER_HOT
    assert agents.tier_for_score(69) == agents.WARM
    assert agents.tier_for_score(40) == agents.WARM
    assert agents.tier_for_score(39) == agents.COLD
    # hotter score, sooner poll -- inside a tier and across the boundary
    assert agents.poll_interval_s(100) < agents.poll_interval_s(70)
    assert agents.poll_interval_s(70) < agents.poll_interval_s(69)


@pytest.mark.unit
def test_watch_kind_is_the_documented_stand_in_for_priority_score() -> None:
    assert agents.tier_for_watch_kind("direct") == agents.HYPER_HOT
    assert agents.tier_for_watch_kind("adjacent") == agents.WARM
    assert agents.tier_for_watch_kind("aspiring") == agents.COLD
    assert agents.tier_for_watch_kind("archived") == agents.COLD
    assert agents.tier_for_watch_kind(None) == agents.COLD, "an unknown kind is never treated as hot"
    assert agents.tier_for_watch_kind("bogus") == agents.COLD


@pytest.mark.unit
def test_is_due_reads_naive_datetimes_as_utc() -> None:
    now = FIXED_IST
    assert agents.is_due(None, 300, now=now), "never seen means due"
    assert agents.is_due(now - _dt.timedelta(minutes=10), 300, now=now)
    assert not agents.is_due(now - _dt.timedelta(minutes=1), 300, now=now)
    naive_utc = (now - _dt.timedelta(minutes=10)).astimezone(NAIVE_UTC).replace(tzinfo=None)
    assert agents.is_due(naive_utc, 300, now=now)
    assert agents.is_due("not-a-date", 300, now=now), "unreadable is looked at, not hidden forever"


@pytest.mark.unit
def test_run_budget_expires_and_is_clamped() -> None:
    fake = FakeClock()
    budget = agents.RunBudget(fake, 5.0)
    assert not budget.expired()
    fake.advance(4.5)
    assert 0.0 < budget.remaining() <= 0.5
    fake.advance(1.0)
    assert budget.expired()
    assert agents.budget_seconds({"agent_budget_s": "nonsense"}) == agents.DEFAULT_BUDGET_S
    assert agents.budget_seconds({"agent_budget_s": 0.01}) == agents.MIN_BUDGET_S
    assert agents.budget_seconds({"agent_budget_s": 9999}) == agents.MAX_BUDGET_S


# --------------------------------------------------------------------------- #
# behaviour against the existing jobs
# --------------------------------------------------------------------------- #


@pytest.mark.tenancy
def test_scout_polls_once_per_bucket_and_never_writes_the_watchlist(
    builder, runtime, frozen_day
) -> None:
    tenant = builder.tenant(ORG_A)
    tenant.tables["competitor_watchlist"] = [
        {"id": "w1", "name": "Rival One", "watch_kind": "direct",
         "last_seen_at": FIXED_IST - _dt.timedelta(minutes=30), "active": 1},
        {"id": "w2", "name": "Rival Two", "watch_kind": "adjacent",
         "last_seen_at": FIXED_IST - _dt.timedelta(minutes=5), "active": 1},
        {"id": "w3", "name": "Rival Three", "watch_kind": "aspiring",
         "last_seen_at": None, "active": 1},
    ]
    first = run_job(agents.scout(ctx_for(runtime)))
    assert first["agent"] == "scout" and first["org8"] == ORG_A
    assert first["errors"] == []
    assert "due:hyper_hot=1" in first["actions"]
    assert "due:cold=1" in first["actions"]
    assert not any(action.startswith("due:warm") for action in first["actions"]), "5 min is inside the warm band"
    assert any(action.startswith("poll_signals:") for action in first["actions"])
    assert tenant.writes_to("competitor_watchlist") == [], "no invented next_poll_at / last_seen_at write"

    second = run_job(agents.scout(ctx_for(runtime)))
    assert any(skip.get("reason") == "already_ran_bucket" for skip in second["skipped"])
    assert not any(action.startswith("poll_signals:") for action in second["actions"])


@pytest.mark.tenancy
def test_sentinel_runs_the_existing_gate(runtime) -> None:
    report = run_job(agents.sentinel(ctx_for(runtime)))
    assert report["agent"] == "sentinel" and report["org8"] == ORG_A
    assert report["errors"] == []
    assert any(action.startswith("gate_batch:gated=") for action in report["actions"])


@pytest.mark.tenancy
def test_detective_runs_the_existing_enrichment_queue(runtime) -> None:
    report = run_job(agents.detective(ctx_for(runtime)))
    assert report["agent"] == "detective" and report["org8"] == ORG_A
    assert report["errors"] == []
    assert any(action.startswith("enrich_bulk:claimed=") for action in report["actions"])
    assert any(skip.get("reason") == "empty_claim_queue" for skip in report["skipped"])


@pytest.mark.unit
@pytest.mark.parametrize("fn,name", [(agents.strategist, "strategist"), (agents.concierge, "concierge")])
def test_unwired_agents_say_so_instead_of_acting(fn, name, builder, runtime) -> None:
    tenant = builder.tenant(ORG_A)
    report = run_job(fn(ctx_for(runtime)))
    assert report["agent"] == name
    assert report["actions"] == []
    assert report["errors"] == []
    assert any(skip.get("reason") == "not_wired" for skip in report["skipped"])
    assert tenant.statements == [], "a no-op must not open a tenant connection to look busy"


# --------------------------------------------------------------------------- #
# guardian
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_guardian_reports_healthy_ops(runtime) -> None:
    keyspace = runtime.keyspace(agents.CONTROL_ORG, {})
    keyspace.redis.set(redis_keys.WORKER_TICK, str(time.time()))
    report = run_job(agents.guardian(ctx_for(runtime)))
    assert report["agent"] == "guardian"
    assert report["errors"] == []
    assert "control:up" in report["actions"]
    assert "redis:up" in report["actions"]
    assert keyspace.redis.published == [], "a healthy run does not raise an event"


def test_guardian_reports_degraded_state(builder, spawn, tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    write_meminfo(str(meminfo), 100)  # below any configured floor
    runner = memory_mod.ToolRunner(meminfo_path=str(meminfo), spawn=spawn, clock=FakeClock())
    rt = builder.build(runner=runner)
    rt.control.responder = (
        lambda sql, params: (_ for _ in ()).throw(RuntimeError("db down")) if "SELECT 1" in sql else None
    )
    keyspace = rt.keyspace(agents.CONTROL_ORG, {})
    keyspace.redis.set(redis_keys.WORKER_TICK, str(time.time() - 1000))
    report = run_job(agents.guardian(ctx_for(rt)))
    where = {entry["where"] for entry in report["errors"]}
    assert {"control", "memory", "tick"} <= where
    assert any("ops_health" in message for _channel, message in keyspace.redis.published)
    assert rt.control.writes == [], "guardian reports, it does not write the control plane"


@pytest.mark.tenancy
def test_guardian_fanout_runs_once_not_per_org(runtime) -> None:
    tick = settings.fanout("guardian")
    payload = run_job(tick(ctx_for(runtime)))
    assert payload["orgs"] == 1, "a global agent is one run per tick, not one per tenant"
    assert len(payload["results"]) == 1
    assert payload["results"][0]["agent"] == "guardian"


# --------------------------------------------------------------------------- #
# the guard: no agent may send anything to a human
# --------------------------------------------------------------------------- #

_FORBIDDEN_MODULES = {
    "smtplib", "imaplib", "poplib", "twilio", "websocket", "socket", "requests", "httpx", "urllib",
}
_FORBIDDEN_ATTRS = {"send", "sendmail", "send_message", "send_whatsapp", "dispatch"}
_FORBIDDEN_TEXT = ("outbox", "message_log", "smtp", "twilio", "whatsapp")


def _non_docstring_strings(tree: ast.AST) -> list[str]:
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None:
                docstrings.add(doc)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value not in docstrings
    ]


@pytest.mark.guard
def test_agents_source_has_no_send_path() -> None:
    tree = ast.parse(inspect.getsource(agents))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & _FORBIDDEN_MODULES)
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not (attrs & _FORBIDDEN_ATTRS)
    for text in _non_docstring_strings(tree):
        lowered = text.lower()
        for needle in _FORBIDDEN_TEXT:
            assert needle not in lowered, f"agent source mentions {needle!r}"


@pytest.mark.guard
def test_no_agent_run_touches_an_outreach_table(builder, runtime, frozen_day) -> None:
    async def run_all() -> list[dict]:
        reports = [await agents.guardian(ctx_for(runtime))]
        for fn in (agents.scout, agents.sentinel, agents.detective, agents.strategist, agents.concierge):
            reports.append(await fn(ctx_for(runtime), ORG_A))
        return reports

    reports = run_job(run_all())
    assert len(reports) == 6
    for report in reports:
        assert set(report) == {"agent", "org8", "actions", "skipped", "errors"}
    for tenant in builder.tenant_conns.values():
        sql = tenant.all_sql().lower()
        assert "outbox" not in sql
        assert "message_log" not in sql
