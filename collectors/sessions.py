"""Platform sessions: pacing, budgets, one egress and one burst at a time.

This is the policy layer between *the owner handing us a logged-in session* and
Tier2 spending it. It holds no cookie, opens no socket and logs no session
material: the canary probe, the clock, the counters, the proxy resolver and the
locks are all injected, so every rule below is testable without a network and
the production wiring lives at the edge (see docs/PLATFORM_SESSIONS.md).

Read this before enabling anything here. A session is a client's business
identity: a ban takes away their ability to answer their own customers, and no
lead volume repays that. The defaults are therefore deliberately slower than
what a human could do, and every one of them is a *ceiling*, not a target.

The rules, in the order a run meets them:

1. **Pause first.** A session that has been challenged stays paused for an
   exponentially growing cooldown. Nothing probes a paused session, so a bad
   night cannot turn into a locked account.
2. **One flight per account.** A single-flight lock spans the whole burst, not
   just the probe. Two overlapping bursts on one account are the behavioural
   signature abuse detection looks for, so the second one is refused, never
   queued.
3. **One egress per account, forever.** The first proxy a session binds to is
   the only one it may ever use. A session that appears from two IPs is an
   account-takeover signal, whatever our intentions were.
4. **A budget with a sliding window.** Per-account counters for the last hour
   and the last day, plus a minimum gap between runs. A fresh session starts
   on a warm-up ramp with a fraction of the steady-state cap.
5. **A canary before the burst.** One cheap public GET must succeed and must
   not look like a login wall, a checkpoint, a captcha or a 429/999. If it
   does, the session is paused and the reason is recorded (never the page).

Nothing in this module can post, send, upload or publish anything: the only
external call it makes is the caller-supplied ``CanaryProbe.get`` and the only
verb it ever uses is GET. There is no outbox import, and the static guard in
``collectors/tests/test_sessions.py`` enforces that.

An *account* is one login: ``org8:platform:label`` (the unlabeled legacy form
is ``org8:platform``, which ``default`` maps onto). Two logins of the same
platform share the platform's policy and nothing else - each has its own proxy
binding, budget, warm-up counter, single-flight lock and pause state.
"""

from __future__ import annotations

import json
import random
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Protocol, Sequence

# --------------------------------------------------------------------------- #
# windows and limits
# --------------------------------------------------------------------------- #

HOUR_S: float = 3600.0
DAY_S: float = 86400.0

#: Ceiling for the exponential challenge backoff. Six hours matches the worker's
#: throttle ceiling (``TTL_BACKOFF_MAX``): one malformed answer cannot blackhole a
#: session for a month, and a genuinely locked account is not retried all night.
MAX_CHALLENGE_BACKOFF_S: float = 6 * 3600.0

#: A burst is ~90 s and the browser slot is 260 s, so 300 s outlives any healthy
#: run and a crashed worker frees the account instead of holding it hostage.
DEFAULT_LOCK_TTL_S: int = 300

#: ``CredentialVault.seal_credential`` refuses a secret longer than 4096 chars.
#: A handover is normalised and compacted to fit; see :func:`normalize_handover`.
MAX_HANDOVER_CHARS: int = 4096

#: The vault ``kind`` a platform session is sealed under. ``label`` is the
#: platform name (plus the account label when there is more than one account),
#: so the AAD binds the ciphertext to (org, kind, id, label).
KIND_PLATFORM_SESSION: str = "platform_session"

#: An account registered without a label is the legacy/default account. Its
#: state key keeps the pre-label shape (``org8:platform``), so an existing
#: handover keeps its budget, proxy binding, lock and pause across the upgrade.
DEFAULT_LABEL: str = "default"

#: Long enough for ``ig-a`` or ``client-2026``, short enough that an account id
#: stays a bounded store key.
MAX_LABEL_LEN: int = 24


# --------------------------------------------------------------------------- #
# per-platform policy
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class PlatformPolicy:
    """Conservative ceiling for one platform's session.

    ``per_hour``/``per_day`` count *runs* (one canary + one burst), not pages:
    a page count is the browser's business, and the account only sees one human
    session either way. ``min_gap_s`` is the bare floor the budget enforces;
    ``gap_jitter_s`` is how much a human pacer may add on top, so two workers on
    different orgs do not move in lockstep.

    ``warmup_runs`` with ``warmup_fraction`` is the fresh-session ramp: the first
    N runs get a fraction of the steady cap and a burst length of one page. A
    brand-new session that immediately behaves like a veteran is the anomaly.
    """

    platform: str
    per_hour: int
    per_day: int
    min_gap_s: float
    gap_jitter_s: float
    max_burst: int
    challenge_cooldown_s: int
    warmup_runs: int = 3
    warmup_fraction: float = 0.34
    canary_url: str = ""

    def __post_init__(self) -> None:
        if not (0 < self.per_hour <= self.per_day):
            raise ValueError("policy needs 0 < per_hour <= per_day")
        if self.min_gap_s < 0 or self.gap_jitter_s < 0:
            raise ValueError("gaps cannot be negative")
        if self.max_burst < 1:
            raise ValueError("a burst is at least one page")
        if self.challenge_cooldown_s < 60:
            raise ValueError("a challenge cooldown under a minute is not a cooldown")
        if self.warmup_runs < 0:
            raise ValueError("warmup_runs cannot be negative")
        if not (0 < self.warmup_fraction <= 1):
            raise ValueError("warmup_fraction must be in (0, 1]")
        if self.canary_url and not self.canary_url.startswith(("http://", "https://")):
            raise ValueError("canary_url must be http(s) or empty")

    # -- warm-up ramp ------------------------------------------------------ #

    def warmup_active(self, runs_done: int) -> bool:
        return int(runs_done) < self.warmup_runs

    def _ramped(self, cap: int, runs_done: int) -> int:
        if not self.warmup_active(runs_done):
            return cap
        return max(1, int(cap * self.warmup_fraction))

    def hour_cap(self, runs_done: int = 0) -> int:
        return self._ramped(self.per_hour, runs_done)

    def day_cap(self, runs_done: int = 0) -> int:
        return self._ramped(self.per_day, runs_done)

    def burst_cap(self, runs_done: int = 0) -> int:
        """Pages allowed in one burst. Warm-up is one page, not a full crawl."""
        return 1 if self.warmup_active(runs_done) else self.max_burst


#: One row per platform we expect a handover for. Numbers are deliberately low:
#: a client's account is worth more than a faster tick, and these are ceilings a
#: healthy burst never approaches. ``canary_url`` is a cheap, public, never
#: login-walled page on the same origin; a cookie-carrying probe can be pointed
#: at a richer URL later without changing the detector.
PLATFORM_POLICIES: dict[str, PlatformPolicy] = {
    "instagram": PlatformPolicy(
        "instagram", per_hour=30, per_day=180, min_gap_s=90, gap_jitter_s=60,
        max_burst=6, challenge_cooldown_s=3600,
        canary_url="https://www.instagram.com/robots.txt",
    ),
    "linkedin": PlatformPolicy(
        "linkedin", per_hour=20, per_day=120, min_gap_s=120, gap_jitter_s=90,
        max_burst=4, challenge_cooldown_s=3600,
        canary_url="https://www.linkedin.com/robots.txt",
    ),
    "x": PlatformPolicy(
        "x", per_hour=40, per_day=240, min_gap_s=60, gap_jitter_s=45,
        max_burst=8, challenge_cooldown_s=1800,
        canary_url="https://x.com/robots.txt",
    ),
    "reddit": PlatformPolicy(
        "reddit", per_hour=60, per_day=300, min_gap_s=45, gap_jitter_s=30,
        max_burst=10, challenge_cooldown_s=1800,
        canary_url="https://www.reddit.com/robots.txt",
    ),
    "telegram": PlatformPolicy(
        "telegram", per_hour=60, per_day=300, min_gap_s=30, gap_jitter_s=20,
        max_burst=12, challenge_cooldown_s=900,
        canary_url="https://telegram.org/robots.txt",
    ),
    "youtube": PlatformPolicy(
        "youtube", per_hour=20, per_day=100, min_gap_s=120, gap_jitter_s=60,
        max_burst=3, challenge_cooldown_s=3600,
        canary_url="https://www.youtube.com/robots.txt",
    ),
    "facebook": PlatformPolicy(
        "facebook", per_hour=25, per_day=150, min_gap_s=90, gap_jitter_s=60,
        max_burst=5, challenge_cooldown_s=3600,
        canary_url="https://www.facebook.com/robots.txt",
    ),
    "github": PlatformPolicy(
        "github", per_hour=30, per_day=150, min_gap_s=60, gap_jitter_s=30,
        max_burst=5, challenge_cooldown_s=1800,
        canary_url="https://github.com/robots.txt",
    ),
    "discord": PlatformPolicy(
        "discord", per_hour=30, per_day=150, min_gap_s=60, gap_jitter_s=30,
        max_burst=5, challenge_cooldown_s=1800,
        canary_url="https://discord.com/robots.txt",
    ),
}

#: Anything not named above. No canary URL: a session registered for an unknown
#: platform must supply one explicitly, because guessing a URL is how a probe ends
#: up hitting a login wall and pausing a healthy session forever.
DEFAULT_POLICY: PlatformPolicy = PlatformPolicy(
    "default", per_hour=12, per_day=60, min_gap_s=180, gap_jitter_s=120,
    max_burst=2, challenge_cooldown_s=7200,
)


def policy_for(platform: str) -> PlatformPolicy:
    """Policy for a platform label, falling back to the conservative default."""
    name = str(platform or "").strip().lower()
    return PLATFORM_POLICIES.get(name, replace(DEFAULT_POLICY, platform=name or "default"))


# --------------------------------------------------------------------------- #
# key hygiene
# --------------------------------------------------------------------------- #


def _session_key(value: str) -> str:
    """A store key fragment: no separators a key layout could collide on.

    Account ids are org8:platform[:label] or a uuid; nothing secret belongs
    here, and a value that tries to smuggle a colon-star pattern is flattened
    rather than trusted.
    """
    text = re.sub(r"[^A-Za-z0-9_.@-]+", "_", str(value or "")).strip("_")
    return text[:120] or "anon"


def normalize_label(value: Any) -> str:
    """Canonical account label: lowercase ``[a-z0-9_-]``, bounded, default when empty.

    Sanitising (rather than rejecting) is deliberate: the label comes from an
    operator, and one canonical form is what keeps ``IG-A``, ``ig a`` and
    ``ig-a`` on the same account instead of three half-empty ones. A label that
    normalises to nothing is refused rather than silently becoming ``default``:
    that would put a second login on the first one's state.
    """
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_LABEL
    text = re.sub(r"[^a-z0-9_-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-_")
    bounded = text[:MAX_LABEL_LEN].strip("-_")
    if not bounded:
        raise ValueError("label has no usable characters")
    return bounded


def account_id(org8: str, platform: str, label: str = DEFAULT_LABEL) -> str:
    """State identity for one account: ``org8:platform`` or ``org8:platform:label``.

    The unlabeled form is the legacy key, and ``default`` maps onto it, so a
    session registered before labels existed keeps exactly the state it had.
    Two logins of the same platform are two ids and share nothing.
    """
    base = f"{_session_key(org8)}:{_session_key(str(platform or '').strip().lower())}"
    name = normalize_label(label)
    return base if name == DEFAULT_LABEL else f"{base}:{name}"


def _events_key(account: str) -> str:
    return f"sess:{_session_key(account)}:req"


def _runs_key(account: str) -> str:
    return f"sess:{_session_key(account)}:runs"


def _lock_key(account: str) -> str:
    return f"sess:{_session_key(account)}:flight"


def _pause_until_key(account: str) -> str:
    return f"sess:{_session_key(account)}:pause"


def _pause_reason_key(account: str) -> str:
    return f"sess:{_session_key(account)}:pause_reason"


def _streak_key(account: str) -> str:
    return f"sess:{_session_key(account)}:challenge"


def _reason_token(reason: str) -> str:
    """A machine token for a recorded reason. Never page text, never a cookie.

    Everything that reaches a log or a job row goes through this: lowercase,
    one conservative character class, bounded. A reason built from a fixed
    marker name survives; a reason that tried to carry a document does not.
    """
    token = re.sub(r"[^a-z0-9_.:-]+", "_", str(reason or "").lower()).strip("_")
    return token[:80] or "unknown"


# --------------------------------------------------------------------------- #
# stores (interfaces + in-memory implementations for tests/one-process workers)
# --------------------------------------------------------------------------- #


class SessionStore(Protocol):
    """Durable state a session needs: small values, TTLs, and a timestamp list.

    Redis implements this in the worker (``SET EX`` / ``GET`` / ``DEL`` for values,
    a capped list for events). Every method takes the logical key built above, so
    the store never needs to know what an account is.
    """

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str, *, ttl_s: int | None = None) -> None: ...

    def delete(self, key: str) -> None: ...

    def add_event(self, key: str, at: float, *, keep_s: float) -> None: ...

    def events(self, key: str) -> Sequence[float]: ...


@dataclass(slots=True)
class MemorySessionStore:
    """A TTL-aware dict plus timestamp lists. The test double *and* the spec.

    Expiry is evaluated against the injected clock, never the wall clock, so a
    test can say "one hour later" and mean it.
    """

    clock: Callable[[], float] = time.time
    _values: dict[str, tuple[str, float | None]] = field(default_factory=dict)
    _events: dict[str, list[float]] = field(default_factory=dict)

    def _prune(self, key: str, now: float) -> None:
        entry = self._values.get(key)
        if entry is not None and entry[1] is not None and entry[1] <= now:
            self._values.pop(key, None)

    def get(self, key: str) -> str | None:
        self._prune(key, self.clock())
        entry = self._values.get(key)
        return None if entry is None else entry[0]

    def set(self, key: str, value: str, *, ttl_s: int | None = None) -> None:
        expiry = (self.clock() + int(ttl_s)) if ttl_s else None
        self._values[key] = (str(value), expiry)

    def delete(self, key: str) -> None:
        self._values.pop(key, None)

    def add_event(self, key: str, at: float, *, keep_s: float) -> None:
        cutoff = float(at) - float(keep_s)
        kept = [t for t in self._events.get(key, []) if t > cutoff]
        kept.append(float(at))
        self._events[key] = kept

    def events(self, key: str) -> Sequence[float]:
        return tuple(self._events.get(key, ()))


class LockStore(Protocol):
    """``SET NX EX``-shaped mutual exclusion: acquire with a token, release by token."""

    def acquire(self, key: str, token: str, ttl_s: int) -> bool: ...

    def release(self, key: str, token: str) -> bool: ...


@dataclass(slots=True)
class MemoryLockStore:
    """TTL-aware in-memory lock. ``acquire`` is the NX: an unexpired holder wins."""

    clock: Callable[[], float] = time.time
    _held: dict[str, tuple[str, float]] = field(default_factory=dict)

    def acquire(self, key: str, token: str, ttl_s: int) -> bool:
        now = self.clock()
        held = self._held.get(key)
        if held is not None and held[1] > now:
            return False
        self._held[key] = (str(token), now + max(1, int(ttl_s)))
        return True

    def release(self, key: str, token: str) -> bool:
        held = self._held.get(key)
        if held is None:
            return False
        if held[1] <= self.clock():
            self._held.pop(key, None)
            return False
        if held[0] != str(token):
            return False
        self._held.pop(key, None)
        return True

    def held(self, key: str, token: str) -> bool:
        """Optional read-only probe used by :meth:`SingleFlight.held`."""
        held = self._held.get(key)
        return bool(held is not None and held[1] > self.clock() and held[0] == str(token))


@dataclass(slots=True)
class SingleFlight:
    """One burst per account, ever concurrently. Refusal, not queueing."""

    store: LockStore

    def acquire(self, key: str, *, ttl_s: int = DEFAULT_LOCK_TTL_S) -> str | None:
        token = uuid.uuid4().hex
        return token if self.store.acquire(_lock_key(key), token, ttl_s) else None

    def release(self, key: str, token: str) -> bool:
        return self.store.release(_lock_key(key), token)

    def held(self, key: str, token: str) -> bool:
        """Read-only ownership check: release() is the only mutation the protocol
        exposes, so a probe must not consume the lock. Stores that can answer
        this implement ``held``; others say "unknown, assume yes"."""
        probe = getattr(self.store, "held", None)
        return bool(probe(_lock_key(key), token)) if callable(probe) else True


# --------------------------------------------------------------------------- #
# proxy binding: one egress per session, immutable after the first bind
# --------------------------------------------------------------------------- #


class ProxyResolver(Protocol):
    """The only thing that knows a proxy provider exists. Returns a proxy id."""

    def resolve(self, session_id: str) -> str | None: ...


class BindingStore(Protocol):
    """Sticky map. ``put_if_absent`` must return the winner, not the loser."""

    def get(self, session_id: str) -> str | None: ...

    def put_if_absent(self, session_id: str, proxy_id: str) -> str: ...


@dataclass(slots=True)
class MemoryBindingStore:
    _bound: dict[str, str] = field(default_factory=dict)

    def get(self, session_id: str) -> str | None:
        return self._bound.get(session_id)

    def put_if_absent(self, session_id: str, proxy_id: str) -> str:
        # dict.setdefault is the NX: a later resolver answer can never overwrite
        # the first binding, even when two processes race.
        return self._bound.setdefault(session_id, str(proxy_id))


class ProxyBindingError(RuntimeError):
    """A session could not be bound to exactly one egress."""

    def __init__(self, reason: str) -> None:
        self.reason = _reason_token(reason)
        super().__init__(f"proxy binding refused: {self.reason}")


@dataclass(slots=True)
class ProxyBinder:
    """First bind wins forever; a changed resolver answer is ignored, not obeyed.

    Obeying a second answer would move a logged-in session to a new IP, which is
    exactly the event the platform reads as takeover. Ignoring it keeps the
    session alive; :meth:`assert_egress` is how a caller refuses when what it
    actually observed disagrees with the binding.
    """

    resolver: ProxyResolver
    store: BindingStore

    def bind(self, session_id: str) -> str:
        key = _session_key(session_id)
        existing = self.store.get(key)
        if existing:
            return existing
        try:
            proxy = self.resolver.resolve(key)
        except Exception as exc:  # the resolver is injected; any failure is a refusal
            raise ProxyBindingError("proxy_resolver_failed") from exc
        if not proxy:
            raise ProxyBindingError("proxy_unavailable")
        winner = self.store.put_if_absent(key, str(proxy))
        if not winner:
            raise ProxyBindingError("proxy_binding_lost")
        return winner

    def binding(self, session_id: str) -> str | None:
        return self.store.get(_session_key(session_id))

    def assert_egress(self, session_id: str, observed: str) -> str:
        bound = self.binding(session_id)
        if not bound:
            raise ProxyBindingError("proxy_unbound")
        if str(observed) != bound:
            raise ProxyBindingError("proxy_egress_changed")
        return bound


# --------------------------------------------------------------------------- #
# budget: sliding windows, warm-up ramp, refusal over cap
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    allowed: bool
    reason: str = ""
    hour_used: int = 0
    hour_cap: int = 0
    day_used: int = 0
    day_cap: int = 0
    warmup: bool = False
    max_pages: int = 0
    retry_after_s: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", _reason_token(self.reason) if self.reason else "")
        object.__setattr__(self, "retry_after_s", max(0.0, round(float(self.retry_after_s), 1)))


@dataclass(slots=True)
class AccountBudget:
    """Per-account counters with an injectable clock and store.

    The window is sliding, not a calendar bucket: a burst at 10:59 and another
    at 11:00 must count against the same hour, or the cap is a suggestion.
    """

    store: SessionStore
    clock: Callable[[], float] = time.time

    # -- reads ------------------------------------------------------------- #

    def runs(self, account: str) -> int:
        try:
            return max(0, int(self.store.get(_runs_key(account)) or 0))
        except (TypeError, ValueError):
            return 0

    def _events(self, account: str, now: float) -> list[float]:
        return sorted(t for t in self.store.events(_events_key(account)) if t > now - DAY_S)

    def peek(self, account: str, policy: PlatformPolicy) -> BudgetVerdict:
        now = self.clock()
        events = self._events(account, now)
        runs_done = self.runs(account)
        warmup = policy.warmup_active(runs_done)
        hour_cap = policy.hour_cap(runs_done)
        day_cap = policy.day_cap(runs_done)
        in_hour = [t for t in events if t > now - HOUR_S]
        common = dict(
            hour_used=len(in_hour),
            hour_cap=hour_cap,
            day_used=len(events),
            day_cap=day_cap,
            warmup=warmup,
            max_pages=policy.burst_cap(runs_done),
        )

        if events:
            gap_left = policy.min_gap_s - (now - events[-1])
            if gap_left > 0:
                return BudgetVerdict(False, "min_gap", retry_after_s=gap_left, **common)
        if len(in_hour) >= hour_cap:
            oldest = min(in_hour) if in_hour else now
            return BudgetVerdict(False, "hour_cap", retry_after_s=oldest + HOUR_S - now, **common)
        if len(events) >= day_cap:
            oldest = min(events) if events else now
            return BudgetVerdict(False, "day_cap", retry_after_s=oldest + DAY_S - now, **common)
        return BudgetVerdict(True, **common)

    def admit(self, account: str, policy: PlatformPolicy) -> BudgetVerdict:
        """Check, then charge. A refusal charges nothing."""
        verdict = self.peek(account, policy)
        if not verdict.allowed:
            return verdict
        now = self.clock()
        self.store.add_event(_events_key(account), now, keep_s=DAY_S * 2)
        runs = self.runs(account) + 1
        self.store.set(_runs_key(account), str(runs), ttl_s=int(DAY_S * 30))
        return verdict


# --------------------------------------------------------------------------- #
# challenge pause and exponential backoff
# --------------------------------------------------------------------------- #


def record_challenge(
    store: SessionStore, account: str, policy: PlatformPolicy, now: float, reason: str
) -> float:
    """Pause ``account`` and return the backoff just applied.

    Streak doubles: cooldown, 2x, 4x ... capped at :data:`MAX_CHALLENGE_BACKOFF_S`.
    A success resets the streak, so one bad day does not make the next ordinary
    challenge a six-hour outage.
    """
    streak_key = _streak_key(account)
    try:
        streak = max(0, int(store.get(streak_key) or 0))
    except (TypeError, ValueError):
        streak = 0
    streak = min(streak + 1, 16)
    store.set(streak_key, str(streak), ttl_s=int(MAX_CHALLENGE_BACKOFF_S * 2))
    backoff = min(
        MAX_CHALLENGE_BACKOFF_S, float(policy.challenge_cooldown_s) * (2 ** (streak - 1))
    )
    ttl = int(backoff) + 1
    store.set(_pause_until_key(account), f"{float(now) + backoff:.3f}", ttl_s=ttl)
    store.set(_pause_reason_key(account), _reason_token(reason), ttl_s=ttl)
    return backoff


def pause_remaining(store: SessionStore, account: str, now: float) -> tuple[float, str]:
    """(seconds left, reason) for a paused account; (0, "") when it may run."""
    raw = store.get(_pause_until_key(account))
    try:
        until = float(raw) if raw else 0.0
    except (TypeError, ValueError):
        until = 0.0
    if until <= float(now):
        return 0.0, ""
    reason = _reason_token(store.get(_pause_reason_key(account)) or "challenge")
    return round(until - float(now), 1), reason


# --------------------------------------------------------------------------- #
# canary: one cheap public GET, inspected for challenge markers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class CanaryResponse:
    status: int
    url: str = ""
    body: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)

    def header(self, name: str, default: str = "") -> str:
        lowered = name.lower()
        for key, value in self.headers.items():
            if str(key).lower() == lowered:
                return str(value)
        return default


class CanaryProbe(Protocol):
    """The only external call this module makes. ``get`` is the whole verb."""

    def get(self, url: str) -> CanaryResponse: ...


@dataclass(slots=True)
class HttpCanaryProbe:
    """Adapts ``collectors.http.Client`` to the probe: one GET, nothing else.

    ``Client.fetch`` is GET by construction, so the probe cannot grow a POST
    without changing the shared client, which is reviewed elsewhere.
    """

    http: Any
    org8: str
    platform: str

    def get(self, url: str) -> CanaryResponse:
        response = self.http.fetch(url, org8=self.org8, platform=self.platform)
        return CanaryResponse(
            status=int(response.status),
            url=str(url),
            body=response.text,
            headers=dict(response.headers),
        )


#: Statuses that mean "stop", whatever the body says. 999 is LinkedIn's
#: non-standard refusal; 429 is the ordinary one; 401/403 on a public page is a
#: wall, not a permission we can argue with.
CHALLENGE_STATUS: frozenset[int] = frozenset({401, 403, 429, 999})

#: A URL path (or Location) that is a login/checkpoint means the session is gone.
LOGIN_PATH_MARKERS: tuple[str, ...] = (
    "/login",
    "/signin",
    "/sign-in",
    "/checkpoint",
    "/challenge",
    "/authwall",
    "/auth_wall",
)

#: Conservative body markers. Deliberately phrases, not the word "login": every
#: logged-out page has a Log in link, and a canary that fires on that would pause
#: a healthy session forever. Ordered so the reason names the cause.
CHALLENGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("auth_wall", "auth_wall"),
    ("authwall", "auth_wall"),
    ("checkpoint", "checkpoint"),
    ("captcha", "captcha"),
    ("challenge_required", "challenge"),
    ("verify you are human", "captcha"),
    ("unusual activity", "unusual_activity"),
    ("login_required", "login_required"),
    ("sign in to continue", "login_required"),
    ("log in to continue", "login_required"),
    ("please log in", "login_required"),
    ("please sign in", "login_required"),
    ("two-factor authentication", "two_factor"),
    ("account has been suspended", "suspended"),
    ("temporarily blocked", "blocked"),
    ("rate limit exceeded", "rate_limited"),
    ("too many requests", "rate_limited"),
)


@dataclass(frozen=True, slots=True)
class CanaryVerdict:
    ok: bool
    reason: str = ""
    status: int = 0


def inspect_canary(response: CanaryResponse) -> CanaryVerdict:
    """Classify one canary answer. The reason is a marker name, never the page."""
    status = int(response.status or 0)
    if status in CHALLENGE_STATUS:
        return CanaryVerdict(False, f"status:{status}", status)
    path = urllib.parse.urlsplit(str(response.url or "")).path.lower()
    location = str(response.header("location") or "").lower()
    if any(marker in path for marker in LOGIN_PATH_MARKERS) or any(
        marker in location for marker in LOGIN_PATH_MARKERS
    ):
        return CanaryVerdict(False, "login_redirect", status)
    if 300 <= status < 400:
        return CanaryVerdict(False, f"redirect:{status}", status)
    if not 200 <= status < 300:
        return CanaryVerdict(False, f"status:{status}", status)
    body = (response.body or "")[:200_000].lower()
    for needle, reason in CHALLENGE_MARKERS:
        if needle in body:
            return CanaryVerdict(False, f"marker:{reason}", status)
    return CanaryVerdict(True, "", status)


# --------------------------------------------------------------------------- #
# the session guard
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Preflight:
    """The answer a burst gets before it is allowed to fork a browser.

    ``reason`` is always a machine token and is re-sanitised here: this value
    reaches job rows and logs, and a token built anywhere else must not be able
    to carry page text into them.
    """

    allowed: bool
    reason: str = ""
    proxy_id: str = ""
    warmup: bool = False
    max_pages: int = 0
    retry_after_s: float = 0.0
    lease: "SessionLease | None" = field(default=None, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", _reason_token(self.reason) if self.reason else "")
        object.__setattr__(self, "retry_after_s", max(0.0, round(float(self.retry_after_s), 1)))


@dataclass(slots=True)
class SessionLease:
    """The single-flight lease a successful preflight hands the burst.

    ``release`` is idempotent and ``note_challenge`` releases too: a burst that
    came back throttled must not keep the account locked while it backs off.
    """

    account: str
    proxy_id: str
    warmup: bool
    max_pages: int
    _flights: SingleFlight
    _token: str
    _store: SessionStore
    _policy: PlatformPolicy
    _clock: Callable[[], float]
    released: bool = False

    def release(self) -> None:
        if not self.released:
            self.released = True
            self._flights.release(self.account, self._token)

    def note_success(self) -> None:
        self._store.set(_streak_key(self.account), "0", ttl_s=int(MAX_CHALLENGE_BACKOFF_S))

    def note_challenge(self, reason: str) -> float:
        backoff = record_challenge(
            self._store, self.account, self._policy, self._clock(), _reason_token(reason)
        )
        self.release()
        return backoff


@dataclass(slots=True)
class PlatformSession:
    """One account on one platform, with every external dependency injected.

    ``label`` names which login of that platform this is (``ig-a``, ``ig-b``).
    It is the last field so positional construction keeps working, and it
    defaults to :data:`DEFAULT_LABEL`, whose account id is the legacy
    ``org8:platform`` key.
    """

    org8: str
    platform: str
    store: SessionStore
    budget: AccountBudget
    binder: ProxyBinder
    flights: SingleFlight
    policy: PlatformPolicy | None = None
    account: str = ""
    canary_url: str = ""
    clock: Callable[[], float] = time.time
    lock_ttl_s: int = DEFAULT_LOCK_TTL_S
    label: str = DEFAULT_LABEL

    def __post_init__(self) -> None:
        self.platform = str(self.platform or "").strip().lower()
        self.label = normalize_label(self.label)
        if not self.account:
            self.account = account_id(self.org8, self.platform, self.label)
        if self.policy is None:
            self.policy = policy_for(self.platform)
        if not self.canary_url:
            self.canary_url = self.policy.canary_url

    def preflight(self, probe: CanaryProbe | None = None) -> Preflight:
        """Pause -> single flight -> egress -> budget -> canary. First refusal wins."""
        policy = self.policy
        wait, why = pause_remaining(self.store, self.account, self.clock())
        if wait > 0:
            return Preflight(False, f"paused:{why}", retry_after_s=wait)

        token = self.flights.acquire(self.account, ttl_s=self.lock_ttl_s)
        if token is None:
            return Preflight(False, "single_flight")

        try:
            proxy = self.binder.bind(self.account)
        except ProxyBindingError as exc:
            self.flights.release(self.account, token)
            return Preflight(False, exc.reason)

        verdict = self.budget.admit(self.account, policy)
        if not verdict.allowed:
            self.flights.release(self.account, token)
            return Preflight(
                False, verdict.reason, warmup=verdict.warmup, retry_after_s=verdict.retry_after_s
            )

        if probe is None:
            self.flights.release(self.account, token)
            return Preflight(False, "canary_unwired", warmup=verdict.warmup)
        if not self.canary_url:
            self.flights.release(self.account, token)
            return Preflight(False, "canary_url_unset", warmup=verdict.warmup)

        try:
            response = probe.get(self.canary_url)
        except Exception as exc:  # the probe is injected; any failure is a refusal
            self.flights.release(self.account, token)
            return Preflight(
                False, f"canary_unreachable:{type(exc).__name__}", warmup=verdict.warmup
            )

        check = inspect_canary(response)
        if not check.ok:
            backoff = record_challenge(
                self.store, self.account, policy, self.clock(), check.reason
            )
            self.flights.release(self.account, token)
            return Preflight(
                False, check.reason, warmup=verdict.warmup, retry_after_s=backoff
            )

        # A clean canary is the only evidence that today's challenge streak is over.
        self.store.set(_streak_key(self.account), "0", ttl_s=int(MAX_CHALLENGE_BACKOFF_S))
        lease = SessionLease(
            account=self.account,
            proxy_id=proxy,
            warmup=verdict.warmup,
            max_pages=verdict.max_pages,
            _flights=self.flights,
            _token=token,
            _store=self.store,
            _policy=policy,
            _clock=self.clock,
        )
        return Preflight(
            True,
            proxy_id=proxy,
            warmup=verdict.warmup,
            max_pages=verdict.max_pages,
            lease=lease,
        )


@dataclass(slots=True)
class PlatformSessions:
    """The object the worker drops into ``ctx.state["platform_sessions"]``.

    One entry per *account*, keyed by ``org8:platform[:label]``. Two Instagram
    logins are two entries, and every piece of state behind them - proxy
    binding, budget, warm-up counter, single-flight lock, pause - is keyed by
    the account id, so nothing is shared between them.

    No registered session means "nothing to protect here" and the caller keeps
    its old behaviour: an org without a handover never pays for this layer. A
    *named* label that is not registered is a refusal instead, so a typo cannot
    silently run the default account under another label.
    """

    sessions: dict[str, PlatformSession] = field(default_factory=dict)

    def register(self, session: PlatformSession) -> None:
        key = _session_key(session.account)
        existing = self.sessions.get(key)
        if existing is not None and existing is not session:
            raise ValueError(f"session already registered for {key}")
        self.sessions[key] = session

    def get(
        self, org8: str, platform: str, label: str = DEFAULT_LABEL
    ) -> PlatformSession | None:
        return self.sessions.get(_session_key(account_id(org8, platform, label)))

    def labels(self, org8: str, platform: str) -> tuple[str, ...]:
        """Every account label registered for this org and platform, sorted."""
        org = _session_key(org8)
        plat = str(platform or "").strip().lower()
        return tuple(
            sorted(
                session.label
                for session in self.sessions.values()
                if _session_key(session.org8) == org and session.platform == plat
            )
        )

    def preflight(
        self,
        org8: str,
        platform: str,
        probe: CanaryProbe | None = None,
        *,
        label: str = DEFAULT_LABEL,
    ) -> Preflight:
        session = self.get(org8, platform, label)
        if session is None:
            if normalize_label(label) != DEFAULT_LABEL:
                return Preflight(False, reason="no_session")
            return Preflight(True, reason="no_session")
        return session.preflight(probe)


# --------------------------------------------------------------------------- #
# human pacing
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class HumanPacer:
    """Jittered gaps between runs. Seeded RNG in tests, system RNG in the worker.

    The bare floor is enforced by the budget; this adds the human part on top
    (uniform jitter, plus an occasional longer pause) so bursts do not arrive on
    a metronome. Deterministic for a given seed, which is what makes it testable.
    """

    rng: random.Random = field(default_factory=random.Random)
    sleep: Callable[[float], None] = time.sleep

    def gap_s(self, policy: PlatformPolicy) -> float:
        gap = policy.min_gap_s + self.rng.uniform(0.0, policy.gap_jitter_s)
        if self.rng.random() < 0.15:
            gap += self.rng.uniform(policy.min_gap_s, max(policy.min_gap_s, policy.min_gap_s * 3))
        return round(gap, 3)

    def wait(self, policy: PlatformPolicy) -> float:
        gap = self.gap_s(policy)
        self.sleep(gap)
        return gap


# --------------------------------------------------------------------------- #
# handover format: what the owner submits, and what may reach the vault
# --------------------------------------------------------------------------- #

#: Cookie fields kept from a handover. Everything else is dropped, not stored:
#: a storageState export carries fields the collector will never use, and every
#: extra field is another thing that can end up in a log by accident.
_HANDOVER_COOKIE_FIELDS: tuple[str, ...] = (
    "name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite",
)


class HandoverRejected(ValueError):
    """The handover is unusable. The message names a field and a rule only.

    Never the value: an exception is the easiest way a cookie reaches a log.
    """

    def __init__(self, field_name: str, rule: str) -> None:
        self.field = field_name
        self.rule = rule
        super().__init__(f"refused {field_name}: {rule}")


def _handover_cookies(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        raw_cookies = data
    elif isinstance(data, Mapping):
        raw_cookies = data.get("cookies")
        if raw_cookies is None and "name" in data and "value" in data:
            raw_cookies = [data]
    else:
        raw_cookies = None
    if not isinstance(raw_cookies, list):
        raise HandoverRejected("cookies", "expected a list")
    if len(raw_cookies) > 200:
        raise HandoverRejected("cookies", "more than 200 entries")
    out: list[dict[str, Any]] = []
    for index, cookie in enumerate(raw_cookies):
        if not isinstance(cookie, Mapping):
            raise HandoverRejected(f"cookies[{index}]", "not an object")
        name = cookie.get("name")
        value = cookie.get("value")
        if not isinstance(name, str) or not name or len(name) > 128:
            raise HandoverRejected(f"cookies[{index}].name", "missing or too long")
        if not isinstance(value, str) or len(value) > 2048:
            raise HandoverRejected(f"cookies[{index}].value", "missing or too long")
        kept: dict[str, Any] = {}
        for key in _HANDOVER_COOKIE_FIELDS:
            if key not in cookie:
                continue
            item = cookie[key]
            if key in ("expires",):
                try:
                    kept[key] = float(item)
                except (TypeError, ValueError):
                    continue
            elif key in ("httpOnly", "secure"):
                kept[key] = bool(item)
            elif key == "sameSite":
                kept[key] = str(item)[:16]
            else:
                kept[key] = str(item)[:2048]
        out.append(kept)
    return out


def _handover_origins(data: Any) -> list[dict[str, Any]]:
    origins = data.get("origins") if isinstance(data, Mapping) else None
    if not origins:
        return []
    if not isinstance(origins, list) or len(origins) > 20:
        raise HandoverRejected("origins", "expected a short list")
    out: list[dict[str, Any]] = []
    for origin in origins:
        if not isinstance(origin, Mapping):
            continue
        name = str(origin.get("origin") or "")[:253]
        items = origin.get("localStorage") or []
        if not name or not isinstance(items, list):
            continue
        kept_items = []
        for pair in items[:100]:
            if not isinstance(pair, Mapping):
                continue
            key = pair.get("name")
            value = pair.get("value")
            if isinstance(key, str) and key and isinstance(value, str):
                kept_items.append({"name": key[:128], "value": value[:2048]})
        if kept_items:
            out.append({"origin": name, "localStorage": kept_items})
    return out


def normalize_handover(raw: str) -> str:
    """Accept storageState JSON or cookie JSON, return the compact string to seal.

    This is the one function that touches session material, so it is the one
    function allowed to parse it: it keeps only the fields a browser needs,
    re-serialises compactly, and refuses anything that would not fit the vault
    (4096 chars). Every refusal names a field and a rule; no value is echoed.
    """
    text = (raw or "").strip()
    if not text:
        raise HandoverRejected("handover", "empty")
    if len(text) > 200_000:
        raise HandoverRejected("handover", "input too large")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise HandoverRejected("handover", "not json") from None
    cookies = _handover_cookies(data)
    if not cookies:
        raise HandoverRejected("cookies", "none present")
    payload: dict[str, Any] = {"cookies": cookies}
    origins = _handover_origins(data)
    if origins:
        payload["origins"] = origins
    compact = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if len(compact) > MAX_HANDOVER_CHARS:
        raise HandoverRejected(
            "handover", f"over the {MAX_HANDOVER_CHARS}-char vault limit; export cookies only"
        )
    return compact
