"""Platform-session policy: canary, caps, warm-up, single flight, egress, backoff.

Every external boundary is a local fake: the clock, the store, the proxy
resolver and the canary probe. Nothing here opens a socket, and the tier2
wiring tests use the same assembled runtime as the rest of the suite.
"""

from __future__ import annotations

import ast
import json
import random
from dataclasses import dataclass

import pytest

from collectors.base import Outcome
from collectors.sessions import (
    DEFAULT_LABEL,
    DEFAULT_POLICY,
    MAX_CHALLENGE_BACKOFF_S,
    MAX_LABEL_LEN,
    PLATFORM_POLICIES,
    AccountBudget,
    CanaryResponse,
    HandoverRejected,
    HumanPacer,
    HttpCanaryProbe,
    MemoryBindingStore,
    MemoryLockStore,
    MemorySessionStore,
    PlatformPolicy,
    PlatformSession,
    PlatformSessions,
    Preflight,
    ProxyBinder,
    ProxyBindingError,
    SingleFlight,
    account_id,
    inspect_canary,
    normalize_handover,
    normalize_label,
    policy_for,
    record_challenge,
)
from collectors.tests.conftest import (
    ORG_A,
    burst_body,
    collect_context,
    make_settings,
    repo_root,
    request,
)
from collectors.tier2 import TIER2_COLLECTOR


# --------------------------------------------------------------------------- #
# local fakes: clock, resolver, probe, guard
# --------------------------------------------------------------------------- #


class StepClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class StaticResolver:
    def __init__(self, proxy: str | None = "proxy-a") -> None:
        self.proxy = proxy
        self.asked: list[str] = []

    def resolve(self, session_id: str) -> str | None:
        self.asked.append(session_id)
        return self.proxy


class MappingResolver:
    """Proxy resolver keyed by the session id the binder asks about."""

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping = dict(mapping or {})
        self.asked: list[str] = []

    def resolve(self, session_id: str) -> str | None:
        self.asked.append(session_id)
        return self.mapping.get(session_id, f"proxy-{session_id}")


CLEAN_ROBOTS = CanaryResponse(
    status=200,
    url="https://www.instagram.com/robots.txt",
    body="User-agent: *\nDisallow: /private\n",
)


class Probe:
    """A canary probe whose answer the test chooses, recording every call."""

    def __init__(self, response: CanaryResponse | None = None, error: Exception | None = None) -> None:
        self.response = response or CLEAN_ROBOTS
        self.error = error
        self.calls: list[str] = []

    def get(self, url: str) -> CanaryResponse:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        return self.response


def _policy(*, warmup_runs: int = 0, **kw: object) -> PlatformPolicy:
    base: dict[str, object] = {
        "platform": "instagram",
        "per_hour": 10,
        "per_day": 50,
        "min_gap_s": 0.0,
        "gap_jitter_s": 0.0,
        "max_burst": 3,
        "challenge_cooldown_s": 600,
        "warmup_runs": warmup_runs,
        "canary_url": "https://www.instagram.com/robots.txt",
    }
    base.update(kw)
    return PlatformPolicy(**base)  # type: ignore[arg-type]


@dataclass
class Rig:
    clock: StepClock
    store: MemorySessionStore
    budget: AccountBudget
    binder: ProxyBinder
    flights: SingleFlight
    session: PlatformSession
    probe: Probe
    policy: PlatformPolicy


def rig(
    *,
    policy: PlatformPolicy | None = None,
    probe: Probe | None = None,
    resolver: StaticResolver | None = None,
    lock_store: object | None = None,
    clock: StepClock | None = None,
) -> Rig:
    clock = clock or StepClock()
    store = MemorySessionStore(clock)
    binder = ProxyBinder(resolver or StaticResolver(), MemoryBindingStore())
    flights = SingleFlight(lock_store or MemoryLockStore(clock))  # type: ignore[arg-type]
    budget = AccountBudget(store, clock)
    policy = policy or _policy()
    session = PlatformSession(
        org8=ORG_A,
        platform="instagram",
        store=store,
        budget=budget,
        binder=binder,
        flights=flights,
        policy=policy,
        clock=clock,
    )
    return Rig(clock, store, budget, binder, flights, session, probe or Probe(), policy)


@dataclass
class Fleet:
    """Several labeled logins of one platform: shared stores, disjoint state."""

    clock: StepClock
    store: MemorySessionStore
    budget: AccountBudget
    binder: ProxyBinder
    flights: SingleFlight
    registry: PlatformSessions
    resolver: MappingResolver
    probe: Probe

    def session(self, label: str) -> PlatformSession:
        found = self.registry.get(ORG_A, "instagram", label)
        assert found is not None, f"no session registered for {label}"
        return found


def fleet(*labels: str, policy: PlatformPolicy | None = None) -> Fleet:
    clock = StepClock()
    store = MemorySessionStore(clock)
    resolver = MappingResolver()
    binder = ProxyBinder(resolver, MemoryBindingStore())
    flights = SingleFlight(MemoryLockStore(clock))
    budget = AccountBudget(store, clock)
    registry = PlatformSessions()
    chosen = policy or _policy()
    for label in labels:
        session = PlatformSession(
            org8=ORG_A,
            platform="instagram",
            label=label,
            store=store,
            budget=budget,
            binder=binder,
            flights=flights,
            policy=chosen,
            clock=clock,
        )
        registry.register(session)
        # The binder asks the resolver with the store-safe id (':' -> '_').
        resolver.mapping[session.account.replace(":", "_")] = f"proxy-{session.label}"
    return Fleet(clock, store, budget, binder, flights, registry, resolver, Probe())


# --------------------------------------------------------------------------- #
# policy table
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", sorted(PLATFORM_POLICIES))
def test_every_platform_policy_is_conservative(name: str) -> None:
    policy = PLATFORM_POLICIES[name]
    assert 0 < policy.per_hour <= policy.per_day
    assert policy.min_gap_s > 0
    assert policy.max_burst >= 1
    assert policy.challenge_cooldown_s >= 900
    assert policy.warmup_runs >= 1
    assert policy.canary_url.startswith("https://")


def test_unknown_platform_falls_back_to_the_default() -> None:
    policy = policy_for("threads")
    assert policy.per_hour == DEFAULT_POLICY.per_hour
    assert policy.per_day == DEFAULT_POLICY.per_day
    assert policy.platform == "threads"


def test_warmup_ramp_lowers_caps_then_restores_them() -> None:
    policy = PLATFORM_POLICIES["instagram"]
    assert policy.hour_cap(0) < policy.per_hour
    assert policy.hour_cap(policy.warmup_runs - 1) < policy.per_hour
    assert policy.hour_cap(policy.warmup_runs) == policy.per_hour
    assert policy.day_cap(0) <= policy.per_day
    assert policy.burst_cap(0) == 1
    assert policy.burst_cap(policy.warmup_runs) == policy.max_burst


def test_policy_refuses_an_inverted_cap() -> None:
    with pytest.raises(ValueError):
        PlatformPolicy("x", per_hour=50, per_day=10, min_gap_s=1, gap_jitter_s=1,
                       max_burst=1, challenge_cooldown_s=600)


# --------------------------------------------------------------------------- #
# canary challenge detection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (CanaryResponse(status=429), "status:429"),
        (CanaryResponse(status=999), "status:999"),
        (CanaryResponse(status=401), "status:401"),
        (CanaryResponse(status=403), "status:403"),
        (CanaryResponse(status=200, body="<h1>Please verify you are human</h1>"), "marker:captcha"),
        (CanaryResponse(status=200, body="<div data-page='auth_wall'>"), "marker:auth_wall"),
        (CanaryResponse(status=200, body="<title>Checkpoint</title>"), "marker:checkpoint"),
        (CanaryResponse(status=200, body="login_required"), "marker:login_required"),
        (CanaryResponse(status=200, url="https://www.instagram.com/accounts/login/?next=/"), "login_redirect"),
        (
            CanaryResponse(status=302, url="https://www.instagram.com/", headers={"Location": "/challenge/"}),
            "login_redirect",
        ),
    ],
)
def test_canary_flags_challenges(response: CanaryResponse, expected: str) -> None:
    verdict = inspect_canary(response)
    assert not verdict.ok
    assert verdict.reason == expected


def test_canary_accepts_a_clean_public_page() -> None:
    assert inspect_canary(CLEAN_ROBOTS).ok


def test_canary_does_not_fire_on_a_logged_out_nav_link() -> None:
    """Every public page says "Log in" somewhere. A canary that fired would pause
    a healthy session forever, so the detector matches walls, not words."""
    page = CanaryResponse(
        status=200,
        url="https://www.instagram.com/",
        body="<nav><a href='/accounts/login/'>Log in</a> <a>Sign up</a></nav><main>Recent posts</main>",
    )
    assert inspect_canary(page).ok


def test_canary_flags_a_non_login_redirect_as_unhealthy() -> None:
    verdict = inspect_canary(CanaryResponse(status=302, headers={"Location": "/consent/"}))
    assert not verdict.ok
    assert verdict.reason == "redirect:302"


def test_canary_header_lookup_is_case_insensitive() -> None:
    response = CanaryResponse(status=200, headers={"Retry-After": "30"})
    assert response.header("retry-after") == "30"


# --------------------------------------------------------------------------- #
# budget accounting
# --------------------------------------------------------------------------- #


def test_hour_cap_refuses_the_third_run() -> None:
    r = rig(policy=_policy(per_hour=2, per_day=10))
    policy = r.policy
    assert r.budget.admit("acct", policy).allowed
    assert r.budget.admit("acct", policy).allowed
    verdict = r.budget.admit("acct", policy)
    assert not verdict.allowed
    assert verdict.reason == "hour_cap"
    assert verdict.retry_after_s > 0


def test_day_cap_refuses_when_the_day_is_spent() -> None:
    r = rig(policy=_policy(per_hour=2, per_day=2))
    policy = r.policy
    assert r.budget.admit("acct", policy).allowed
    assert r.budget.admit("acct", policy).allowed
    r.clock.advance(3601)  # the hour window slides, the day window does not
    verdict = r.budget.admit("acct", policy)
    assert not verdict.allowed
    assert verdict.reason == "day_cap"


def test_min_gap_refuses_an_immediate_second_run() -> None:
    r = rig(policy=_policy(min_gap_s=30))
    policy = r.policy
    assert r.budget.admit("acct", policy).allowed
    verdict = r.budget.admit("acct", policy)
    assert not verdict.allowed
    assert verdict.reason == "min_gap"
    assert verdict.retry_after_s == 30.0
    r.clock.advance(30)
    assert r.budget.admit("acct", policy).allowed


def test_the_window_slides_instead_of_resetting_on_the_hour() -> None:
    r = rig(policy=_policy(per_hour=2, per_day=10))
    policy = r.policy
    r.budget.admit("acct", policy)
    r.budget.admit("acct", policy)
    assert r.budget.admit("acct", policy).reason == "hour_cap"
    r.clock.advance(3601)
    assert r.budget.admit("acct", policy).allowed


def test_a_refused_run_is_not_charged() -> None:
    r = rig(policy=_policy(per_hour=1))
    policy = r.policy
    r.budget.admit("acct", policy)
    for _ in range(5):
        assert not r.budget.admit("acct", policy).allowed
    assert r.budget.runs("acct") == 1
    assert len(r.store.events("sess:acct:req")) == 1


def test_runs_advance_the_warmup_counter() -> None:
    r = rig(policy=_policy(warmup_runs=3))
    policy = r.policy
    for _ in range(2):
        r.budget.admit("acct", policy)
        r.clock.advance(3600)
    assert r.budget.runs("acct") == 2
    assert r.budget.peek("acct", policy).warmup is True
    r.budget.admit("acct", policy)
    assert r.budget.peek("acct", policy).warmup is False


# --------------------------------------------------------------------------- #
# preflight: warm-up, single flight, proxy, canary
# --------------------------------------------------------------------------- #


def test_preflight_uses_the_warmup_ramp_end_to_end() -> None:
    r = rig(policy=_policy(per_hour=4, per_day=20, warmup_runs=2))
    first = r.session.preflight(r.probe)
    assert first.allowed and first.warmup
    assert first.max_pages == 1
    first.lease.release()

    second = r.session.preflight(r.probe)
    assert not second.allowed
    assert second.reason == "hour_cap"  # warm-up cap is max(1, int(4*0.34)) == 1

    r.clock.advance(3601)
    third = r.session.preflight(r.probe)
    assert third.allowed and third.warmup  # run 2 of the ramp
    third.lease.release()

    fourth = r.session.preflight(r.probe)
    assert fourth.allowed and not fourth.warmup
    assert fourth.max_pages == r.policy.max_burst
    fourth.lease.release()


def test_second_preflight_is_refused_while_the_first_holds_the_account() -> None:
    r = rig()
    first = r.session.preflight(r.probe)
    assert first.allowed
    second = r.session.preflight(r.probe)
    assert not second.allowed
    assert second.reason == "single_flight"
    assert len(r.probe.calls) == 1, "a refused second flight must not probe"


def test_releasing_the_lease_allows_the_next_flight() -> None:
    r = rig()
    first = r.session.preflight(r.probe)
    first.lease.release()
    second = r.session.preflight(r.probe)
    assert second.allowed
    second.lease.release()
    assert len(r.probe.calls) == 2


def test_the_flight_lock_expires_with_its_ttl() -> None:
    r = rig()
    first = r.session.preflight(r.probe)
    assert first.allowed
    r.clock.advance(r.session.lock_ttl_s + 1)
    second = r.session.preflight(r.probe)
    assert second.allowed
    assert r.flights.release("aa11bb22:instagram", first.lease._token) is False


def test_two_session_objects_cannot_share_one_account() -> None:
    r = rig()
    twin = PlatformSession(
        org8=ORG_A,
        platform="instagram",
        store=r.store,
        budget=r.budget,
        binder=r.binder,
        flights=r.flights,
        policy=r.policy,
        clock=r.clock,
    )
    assert r.session.preflight(r.probe).allowed
    refused = twin.preflight(r.probe)
    assert not refused.allowed
    assert refused.reason == "single_flight"


def test_proxy_binding_is_sticky_and_immutable() -> None:
    resolver = StaticResolver("proxy-a")
    store = MemoryBindingStore()
    binder = ProxyBinder(resolver, store)
    twin = ProxyBinder(resolver, store)
    assert binder.bind("acct") == "proxy-a"
    resolver.proxy = "proxy-b"  # the provider moved us; the binding must not follow
    assert binder.bind("acct") == "proxy-a"
    assert twin.bind("acct") == "proxy-a"
    assert resolver.asked == ["acct"], "the resolver is consulted exactly once"


def test_a_binding_race_keeps_the_first_winner() -> None:
    store = MemoryBindingStore()
    first = ProxyBinder(StaticResolver("proxy-a"), store)
    second = ProxyBinder(StaticResolver("proxy-b"), store)
    winner = first.bind("acct")
    assert second.bind("acct") == winner == "proxy-a"


def test_an_unavailable_proxy_refuses_the_binding() -> None:
    binder = ProxyBinder(StaticResolver(None), MemoryBindingStore())
    with pytest.raises(ProxyBindingError) as exc:
        binder.bind("acct")
    assert exc.value.reason == "proxy_unavailable"


def test_assert_egress_rejects_a_second_ip() -> None:
    binder = ProxyBinder(StaticResolver("proxy-a"), MemoryBindingStore())
    binder.bind("acct")
    assert binder.assert_egress("acct", "proxy-a") == "proxy-a"
    with pytest.raises(ProxyBindingError) as exc:
        binder.assert_egress("acct", "proxy-b")
    assert exc.value.reason == "proxy_egress_changed"


def test_preflight_records_the_bound_proxy_on_the_lease() -> None:
    r = rig()
    decision = r.session.preflight(r.probe)
    assert decision.allowed
    assert decision.proxy_id == "proxy-a"
    assert decision.lease.proxy_id == "proxy-a"
    decision.lease.release()


# --------------------------------------------------------------------------- #
# challenge backoff
# --------------------------------------------------------------------------- #


def test_a_challenge_pauses_and_stops_further_probes() -> None:
    r = rig(probe=Probe(CanaryResponse(status=429)))
    first = r.session.preflight(r.probe)
    assert not first.allowed
    assert first.reason == "status:429"
    assert first.retry_after_s == 600
    second = r.session.preflight(r.probe)
    assert not second.allowed
    assert second.reason == "paused:status:429"
    assert len(r.probe.calls) == 1, "a paused session is never probed"


def test_repeated_challenges_double_the_backoff() -> None:
    r = rig(probe=Probe(CanaryResponse(status=429)))
    first = r.session.preflight(r.probe)
    r.clock.advance(first.retry_after_s + 1)
    second = r.session.preflight(r.probe)
    assert second.retry_after_s == first.retry_after_s * 2


def test_backoff_is_capped_and_bounded() -> None:
    r = rig()
    last = 0.0
    for _ in range(12):
        last = record_challenge(r.store, "acct", r.policy, r.clock(), "status:429")
        r.clock.advance(last + 1)
    assert last == MAX_CHALLENGE_BACKOFF_S


def test_a_clean_canary_resets_the_challenge_streak() -> None:
    probe = Probe(CanaryResponse(status=429))
    r = rig(probe=probe)
    first = r.session.preflight(probe)
    r.clock.advance(first.retry_after_s + 1)
    probe.response = CLEAN_ROBOTS
    clean = r.session.preflight(probe)
    assert clean.allowed
    clean.lease.release()
    r.clock.advance(1)
    probe.response = CanaryResponse(status=429)
    again = r.session.preflight(probe)
    assert again.retry_after_s == 600, "a success must reset the exponential streak"


def test_a_throttled_burst_notes_a_challenge_and_releases_the_lease() -> None:
    r = rig()
    decision = r.session.preflight(r.probe)
    backoff = decision.lease.note_challenge("http_429")
    assert backoff == 600
    assert decision.lease.released
    assert not r.session.preflight(r.probe).allowed


def test_an_unreachable_canary_refuses_without_pausing() -> None:
    r = rig(probe=Probe(error=TimeoutError("no route")))
    decision = r.session.preflight(r.probe)
    assert not decision.allowed
    assert decision.reason == "canary_unreachable:timeouterror"
    assert r.store.get("sess:aa11bb22_instagram:pause") is None


def test_a_missing_probe_refuses_rather_than_running_blind() -> None:
    r = rig()
    decision = r.session.preflight(None)
    assert not decision.allowed
    assert decision.reason == "canary_unwired"


def test_a_session_for_an_unknown_platform_without_a_canary_refuses() -> None:
    r = rig(policy=_policy(canary_url=""))
    decision = r.session.preflight(r.probe)
    assert not decision.allowed
    assert decision.reason == "canary_url_unset"


# --------------------------------------------------------------------------- #
# pacing
# --------------------------------------------------------------------------- #


def test_pacing_is_deterministic_for_a_seed() -> None:
    policy = PLATFORM_POLICIES["instagram"]
    a = HumanPacer(random.Random(42)).gap_s(policy)
    b = HumanPacer(random.Random(42)).gap_s(policy)
    assert a == b
    assert HumanPacer(random.Random(43)).gap_s(policy) != a


def test_pacing_stays_inside_the_policy_envelope() -> None:
    policy = PLATFORM_POLICIES["instagram"]
    floor = policy.min_gap_s
    ceiling = policy.min_gap_s + policy.gap_jitter_s + 3 * policy.min_gap_s
    for seed in range(100):
        gap = HumanPacer(random.Random(seed)).gap_s(policy)
        assert floor <= gap <= ceiling


def test_wait_uses_the_injected_sleep() -> None:
    slept: list[float] = []
    pacer = HumanPacer(random.Random(7), sleep=slept.append)
    wait = pacer.wait(PLATFORM_POLICIES["instagram"])
    assert slept == [wait]


# --------------------------------------------------------------------------- #
# handover format
# --------------------------------------------------------------------------- #


def test_handover_keeps_only_browser_fields() -> None:
    raw = json.dumps(
        {
            "cookies": [
                {
                    "name": "sessionid",
                    "value": "opaque",
                    "domain": ".instagram.com",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                    "comment": "not stored",
                    "hostOnly": True,
                }
            ]
        }
    )
    cookies = json.loads(normalize_handover(raw))["cookies"]
    assert cookies == [
        {
            "name": "sessionid",
            "value": "opaque",
            "domain": ".instagram.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        }
    ]


def test_handover_accepts_a_bare_cookie_list() -> None:
    compact = normalize_handover(json.dumps([{"name": "a", "value": "b"}]))
    assert json.loads(compact) == {"cookies": [{"name": "a", "value": "b"}]}


def test_handover_from_storage_state_keeps_local_storage() -> None:
    raw = json.dumps(
        {
            "cookies": [{"name": "a", "value": "b"}],
            "origins": [
                {"origin": "https://www.instagram.com", "localStorage": [{"name": "k", "value": "v"}]}
            ],
        }
    )
    data = json.loads(normalize_handover(raw))
    assert data["origins"] == [
        {"origin": "https://www.instagram.com", "localStorage": [{"name": "k", "value": "v"}]}
    ]


@pytest.mark.parametrize("raw", ["", "not json", json.dumps({"cookies": []}), json.dumps([1, 2])])
def test_handover_rejects_junk(raw: str) -> None:
    with pytest.raises(HandoverRejected):
        normalize_handover(raw)


def test_handover_refusal_never_echoes_a_cookie_value() -> None:
    huge = {"cookies": [{"name": f"c{i}", "value": "SUPERSECRETVALUE" + "x" * 200} for i in range(40)]}
    with pytest.raises(HandoverRejected) as exc:
        normalize_handover(json.dumps(huge))
    assert "SUPERSECRETVALUE" not in str(exc.value)
    assert "vault limit" in str(exc.value)


# --------------------------------------------------------------------------- #
# static guards: read-only by construction
# --------------------------------------------------------------------------- #


def _sessions_tree() -> ast.Module:
    source = (repo_root() / "collectors" / "sessions.py").read_text(encoding="utf-8")
    return ast.parse(source)


def test_sessions_module_cannot_send() -> None:
    verbs = {"post", "put", "patch", "send", "publish", "upload", "submit"}
    called = {
        node.func.attr.lower()
        for node in ast.walk(_sessions_tree())
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not (called & verbs), f"the session layer grew a write verb: {sorted(called & verbs)}"


def test_sessions_module_has_no_network_imports() -> None:
    banned = {"socket", "requests", "aiohttp", "httpx", "http.client", "urllib.request"}
    imported: set[str] = set()
    for node in ast.walk(_sessions_tree()):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not (imported & banned), f"network client imported: {sorted(imported & banned)}"


# --------------------------------------------------------------------------- #
# guard-removal checks: the tests above are load-bearing
# --------------------------------------------------------------------------- #


class _AlwaysGrantLock:
    """A lock store with the NX removed: every acquire succeeds."""

    def acquire(self, key: str, token: str, ttl_s: int) -> bool:
        return True

    def release(self, key: str, token: str) -> bool:
        return True


def _second_flight_refused(flights: SingleFlight) -> bool:
    first = flights.acquire("acct")
    second = flights.acquire("acct")
    return first is not None and second is None


def test_single_flight_assertion_is_load_bearing() -> None:
    clock = StepClock()
    assert _second_flight_refused(SingleFlight(MemoryLockStore(clock)))
    # Remove the NX and the same assertion flips: that is what the test above catches.
    assert not _second_flight_refused(SingleFlight(_AlwaysGrantLock()))


def test_canary_marker_assertion_is_load_bearing() -> None:
    wall = CanaryResponse(status=200, body="<h1>auth_wall</h1>")
    assert 200 <= wall.status < 300  # a status-only guard would call this healthy
    assert not inspect_canary(wall).ok  # the marker guard is what refuses it


# --------------------------------------------------------------------------- #
# tier2 wiring: optional, off unless the worker injects a guard
# --------------------------------------------------------------------------- #


class _Lease:
    def __init__(self) -> None:
        self.released = False
        self.challenges: list[str] = []

    def release(self) -> None:
        self.released = True

    def note_challenge(self, reason: str) -> float:
        self.challenges.append(reason)
        self.released = True
        return 600.0


class _Guard:
    def __init__(self, verdict: Preflight) -> None:
        self.verdict = verdict
        self.calls: list[dict] = []

    def preflight(self, org8: str, platform: str, probe: object = None) -> Preflight:
        self.calls.append({"org8": org8, "platform": platform, "probe": probe})
        return self.verdict


def _tier2_ctx(runtime) -> object:
    settings = make_settings(ORG_A, tier2_enabled=True, tier2_org_optin=True, node_b=runtime.node_b)
    runtime.node_b.body = burst_body()
    return collect_context(runtime, ORG_A, settings=settings)


def test_tier2_without_a_guard_behaves_as_before(runtime) -> None:
    result = TIER2_COLLECTOR.collect(request(), _tier2_ctx(runtime))
    assert result.outcome is Outcome.OK
    assert result.items


def test_tier2_refuses_before_dispatch_when_the_session_guard_refuses(runtime) -> None:
    guard = _Guard(Preflight(False, "paused:status:429", retry_after_s=3600))
    cctx = _tier2_ctx(runtime)
    cctx.state["platform_sessions"] = guard
    result = TIER2_COLLECTOR.collect(request(), cctx)
    assert result.outcome is Outcome.DENIED
    assert result.reason == "session_paused:status:429"
    assert runtime.node_b.calls == [], "no burst may run after a refused preflight"
    assert isinstance(guard.calls[0]["probe"], HttpCanaryProbe)
    assert any(note["event"] == "tier2_session_refused" for note in cctx.audit)


def test_tier2_releases_the_lease_after_a_burst(runtime) -> None:
    lease = _Lease()
    guard = _Guard(Preflight(True, proxy_id="p", warmup=True, max_pages=1, lease=lease))
    cctx = _tier2_ctx(runtime)
    cctx.state["platform_sessions"] = guard
    result = TIER2_COLLECTOR.collect(request(), cctx)
    assert result.outcome is Outcome.OK
    assert lease.released is True
    assert len(runtime.node_b.calls) == 1


def test_tier2_notes_a_challenge_when_the_burst_is_throttled(runtime) -> None:
    lease = _Lease()
    guard = _Guard(Preflight(True, proxy_id="p", lease=lease))
    cctx = _tier2_ctx(runtime)
    cctx.state["platform_sessions"] = guard
    runtime.node_b.status = 429
    result = TIER2_COLLECTOR.collect(request(), cctx)
    assert result.outcome is Outcome.THROTTLED
    assert lease.challenges == ["http_429"]
    assert lease.released is True


def test_platform_sessions_registry_refuses_a_duplicate_account() -> None:
    r = rig()
    registry = PlatformSessions()
    registry.register(r.session)
    registry.register(r.session)  # same object: idempotent
    twin = PlatformSession(
        org8=ORG_A, platform="instagram", store=r.store, budget=r.budget,
        binder=r.binder, flights=r.flights, policy=r.policy, clock=r.clock,
    )
    with pytest.raises(ValueError):
        registry.register(twin)


def test_platform_sessions_without_a_registered_account_allows_the_run() -> None:
    registry = PlatformSessions()
    decision = registry.preflight(ORG_A, "reddit", Probe())
    assert decision.allowed
    assert decision.reason == "no_session"
    assert decision.lease is None


# --------------------------------------------------------------------------- #
# labeled accounts: several handovers on one platform
# --------------------------------------------------------------------------- #


def test_labels_are_normalized_to_one_canonical_form() -> None:
    assert normalize_label("IG-A") == "ig-a"
    assert normalize_label("  ig a  ") == "ig-a"
    assert normalize_label("ig--b") == "ig-b"
    assert normalize_label("") == DEFAULT_LABEL
    assert normalize_label(None) == DEFAULT_LABEL


def test_labels_are_bounded() -> None:
    assert normalize_label("x" * 200) == "x" * MAX_LABEL_LEN


def test_a_label_with_no_usable_characters_is_refused() -> None:
    with pytest.raises(ValueError):
        normalize_label("---")


def test_the_default_label_keeps_the_legacy_account_id() -> None:
    assert account_id(ORG_A, "instagram") == "aa11bb22:instagram"
    assert account_id(ORG_A, "instagram", "default") == "aa11bb22:instagram"
    assert account_id(ORG_A, "instagram", "IG-A") == "aa11bb22:instagram:ig-a"
    assert account_id(ORG_A, "Instagram") == "aa11bb22:instagram"


def test_two_accounts_of_one_platform_run_independently() -> None:
    f = fleet("ig-a", "ig-b", policy=_policy(per_hour=2))
    a, b = f.session("ig-a"), f.session("ig-b")

    for _ in range(2):
        decision = a.preflight(f.probe)
        assert decision.allowed
        decision.lease.release()
    assert not a.preflight(f.probe).allowed  # A's hour is spent ...

    allowed = b.preflight(f.probe)  # ... and B has its own window
    assert allowed.allowed
    allowed.lease.release()

    assert len(f.store.events("sess:aa11bb22_instagram_ig-a:req")) == 2
    assert len(f.store.events("sess:aa11bb22_instagram_ig-b:req")) == 1


def test_one_paused_account_does_not_pause_the_other() -> None:
    f = fleet("ig-a", "ig-b")
    f.probe.response = CanaryResponse(status=429)
    challenged = f.session("ig-a").preflight(f.probe)
    assert not challenged.allowed
    assert challenged.retry_after_s > 0

    f.probe.response = CLEAN_ROBOTS
    healthy = f.session("ig-b").preflight(f.probe)
    assert healthy.allowed
    healthy.lease.release()

    again = f.session("ig-a").preflight(f.probe)
    assert again.reason.startswith("paused:")
    assert f.store.get("sess:aa11bb22_instagram_ig-b:pause") is None
    assert len(f.probe.calls) == 2, "the paused account is not probed again"


def test_proxy_binding_of_one_account_never_leaks_to_another() -> None:
    f = fleet("ig-a", "ig-b")
    a, b = f.session("ig-a"), f.session("ig-b")
    proxy_a = a.binder.bind(a.account)
    proxy_b = b.binder.bind(b.account)
    assert proxy_a == "proxy-ig-a"
    assert proxy_b == "proxy-ig-b"

    f.resolver.mapping[a.account.replace(":", "_")] = "proxy-rotated"
    assert f.binder.bind(a.account) == proxy_a  # a lying resolver cannot move A
    assert f.binder.bind(b.account) == proxy_b


def test_legacy_unlabeled_session_keeps_its_key_and_state() -> None:
    clock = StepClock()
    store = MemorySessionStore(clock)
    binder = ProxyBinder(StaticResolver("proxy-a"), MemoryBindingStore())
    flights = SingleFlight(MemoryLockStore(clock))
    budget = AccountBudget(store, clock)
    legacy = PlatformSession(
        org8=ORG_A, platform="instagram", store=store, budget=budget,
        binder=binder, flights=flights, policy=_policy(), clock=clock,
    )
    assert legacy.label == DEFAULT_LABEL
    assert legacy.account == "aa11bb22:instagram"
    assert binder.bind(legacy.account) == "proxy-a"

    registry = PlatformSessions()
    registry.register(legacy)
    assert registry.get(ORG_A, "instagram") is legacy
    assert registry.get(ORG_A, "instagram", "default") is legacy

    # State written before labels existed is exactly the state this session reads.
    store.set("sess:aa11bb22_instagram:pause", f"{clock.now + 500:.3f}", ttl_s=600)
    store.set("sess:aa11bb22_instagram:pause_reason", "status:429", ttl_s=600)
    refused = legacy.preflight(Probe())
    assert not refused.allowed
    assert refused.reason == "paused:status:429"


def test_default_and_labeled_accounts_are_separate_slots() -> None:
    f = fleet("ig-a")
    legacy = PlatformSession(
        org8=ORG_A, platform="instagram", store=f.store, budget=f.budget,
        binder=f.binder, flights=f.flights, policy=f.session("ig-a").policy, clock=f.clock,
    )
    f.registry.register(legacy)
    assert legacy.account == "aa11bb22:instagram"
    assert f.session("ig-a").account == "aa11bb22:instagram:ig-a"
    assert f.registry.get(ORG_A, "instagram", "default") is legacy
    assert f.registry.labels(ORG_A, "instagram") == ("default", "ig-a")

    decision = legacy.preflight(f.probe)
    assert decision.allowed
    decision.lease.release()
    assert len(f.store.events("sess:aa11bb22_instagram:req")) == 1
    assert f.store.events("sess:aa11bb22_instagram_ig-a:req") == ()


def test_two_labels_that_normalize_alike_cannot_share_a_slot() -> None:
    f = fleet("ig-a")
    twin = PlatformSession(
        org8=ORG_A, platform="instagram", label="IG A", store=f.store,
        budget=f.budget, binder=f.binder, flights=f.flights,
        policy=f.session("ig-a").policy, clock=f.clock,
    )
    with pytest.raises(ValueError):
        f.registry.register(twin)


def test_an_unknown_label_is_refused_instead_of_falling_back() -> None:
    f = fleet("ig-a")
    decision = f.registry.preflight(ORG_A, "instagram", f.probe, label="ig-b")
    assert not decision.allowed
    assert decision.reason == "no_session"
    # The legacy lookup without a label still runs unguarded, as before.
    legacy = f.registry.preflight(ORG_A, "instagram", f.probe)
    assert legacy.allowed
    assert legacy.reason == "no_session"
