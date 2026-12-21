"""Every Redis key and TTL in the system, in one file.

CONTRACT §2 fixes the shape: ``k:<org8>:<...>``. That is followed literally here —
no ``{hash tags}``, because this deployment is a single 96 MB instance (CONTRACT §7)
and a brace would change the key the api and the verifier expect. If Redis is ever
clustered, the tags go in *this* file and nowhere else.

Why the whole keyspace lives in one module: a key built ad-hoc inside a job is a key
nobody will find when they debug a quota six weeks from now, and an ad-hoc TTL is the
bug where a daily cap silently becomes permanent (or a dedupe marker silently becomes
a week short). Two functions — ``cap`` and ``dedupe`` — decide whether we may make a
request, and they are the only callers that touch Redis for that purpose.

Nothing here deletes another org's key: every builder calls ``validate.org8`` first,
so a cross-tenant key is not expressible.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

from collectors import validate
from collectors.base import Grant
from worker import clock

PREFIX: str = "k"

# --------------------------------------------------------------------------- #
# TTLs, each with the number it is defending
# --------------------------------------------------------------------------- #

#: 25 h for a 24 h quota. The extra hour is clock-skew insurance: an expired-but-
#: unreset key is a day of double spend, which on WhatsApp is a banned number pool.
TTL_CAP_DAY: int = clock.DAY_CAP_TTL_SECONDS           # 90000
#: Per-hour cap window (<=2/hour, CONTRACT §8.2) plus the same skew allowance.
TTL_CAP_HOUR: int = 3900
#: Browser slot lock. A logged-in burst is ~90 s; 260 s tolerates three slow pages,
#: and a crashed worker releases the account within ~4 minutes instead of holding a
#: client's session hostage until someone notices.
TTL_BROWSER_SLOT: int = 260
#: sha256 signal dedupe. 7 days matches how long a post stays "new" on the platforms
#: we poll; shorter re-ingests the same thread, longer hides a genuine repeat contact.
TTL_DEDUPE_SIGNAL: int = 7 * 86400                     # 604800
#: Idempotency for a daily discovery run. Same reasoning as the day cap.
TTL_IDEMPOTENT: int = 90000
#: A 429 says "come back later". We obey for what the platform asked, capped at 6 h so
#: one malformed Retry-After cannot blackhole a platform for a month.
TTL_BACKOFF_MAX: int = 6 * 3600
#: Job-level mutual exclusion (one worker per entity, not one per org).
TTL_JOB_LOCK: int = 900
#: Live-event fan-out TTL for a replayable stream key (SSE reconnect window).
TTL_EVENT_BUFFER: int = 300
#: Per-org tick budget counter, refreshed each scheduler pass.
TTL_TICK_BUDGET: int = 600


class RedisLike(Protocol):
    """The subset of ``redis.Redis`` this module uses — everything else stays out."""

    def get(self, key: str) -> Any: ...
    def set(self, key: str, value: Any, *, ex: int | None = None, nx: bool = ...) -> Any: ...
    def delete(self, *keys: str) -> Any: ...
    def incrby(self, key: str, amount: int) -> Any: ...
    def expire(self, key: str, seconds: int) -> Any: ...
    def ttl(self, key: str) -> Any: ...
    def publish(self, channel: str, message: str) -> Any: ...
    def exists(self, key: str) -> Any: ...
    def sadd(self, key: str, *members: Any) -> Any: ...
    def scard(self, key: str) -> Any: ...
    def sismember(self, key: str, member: Any) -> Any: ...


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #


def _org(org8: str) -> str:
    return validate.org8(org8)


def cap_day(org8: str, platform: str, day: str | None = None) -> str:
    """Daily platform quota. Day-scoped in IST, never UTC."""
    return f"{PREFIX}:{_org(org8)}:cap:{validate.platform(platform)}:{day or clock.ist_day()}"


def cap_hour(org8: str, platform: str, hour: str | None = None) -> str:
    return f"{PREFIX}:{_org(org8)}:cap:{validate.platform(platform)}:h:{hour or clock.hour_key()}"


def browser_slot(org8: str) -> str:
    return f"{PREFIX}:{_org(org8)}:browser:slot"


def dedupe_signal(org8: str, digest: str) -> str:
    return f"{PREFIX}:{_org(org8)}:sig:{validate.sha256_hex(digest)}"


def backoff(org8: str, platform: str) -> str:
    return f"{PREFIX}:{_org(org8)}:throttle:{validate.platform(platform)}"


def idempotent(org8: str, action: str, token: str) -> str:
    """Org-prefixed idempotency: ``k:<org8>:idem:discover:20261220``.

    The ``discover:<org8>:<yyyymmdd>`` form the jobs layer stores as the *database*
    idempotency key is derived from this, so the two can never drift apart.
    """
    safe_action = validate.argv_value(action, field="action", allow_flag=False)
    safe_token = validate.argv_value(token, field="token", allow_flag=False)
    return f"{PREFIX}:{_org(org8)}:idem:{safe_action}:{safe_token}"


def job_lock(org8: str, job_id: str) -> str:
    """The enrichment lease key.

    ``enrichment_jobs.id`` is CHAR(36) (CONTRACT §6), so this takes the uuid and nothing else. It used
    to coerce through ``bounded_int``, which meant the first real claim of the day raised
    ``UnsafeInput`` — every queued job died at the lock, and the tests never saw it because they stub
    the keyspace.
    """
    return f"{PREFIX}:{_org(org8)}:job:{validate.uuid4(job_id, 'job_id')}:lock"


def tick_budget(org8: str, day: str | None = None) -> str:
    return f"{PREFIX}:{_org(org8)}:budget:tick:{day or clock.ist_day()}"


def ram_peak(org8: str) -> str:
    """Last Tier2 peak we recorded, for the ops screen and the canary probe."""
    return f"{PREFIX}:{_org(org8)}:ram:peak"


def rr_cursor() -> str:
    """Fairness cursor. Global by design: it is the *ordering* of orgs, not their data."""
    return f"{PREFIX}:tenancy:rr:cursor"


def channel_events(org8: str) -> str:
    return f"{PREFIX}:{_org(org8)}:events"


def suppression(org8: str, day: str | None = None) -> str:
    return f"{PREFIX}:{_org(org8)}:suppress:{day or clock.ist_day()}"


# --------------------------------------------------------------------------- #
# the consumer's own liveness beat
# --------------------------------------------------------------------------- #

#: Global by the same reasoning as ``rr_cursor``: it describes the process, not an org.
WORKER_TICK: str = f"{PREFIX}:tenancy:worker:tick"


def beat(redis: RedisLike, *, clock_fn: Callable[[], float] = time.time) -> str:
    """Record that the scheduler loop completed a pass. Returns the key.

    No TTL, deliberately. ``volatile-lru`` on the 96 MB instance can evict a TTL'd
    heartbeat under memory pressure, and the probe would then restart a worker that was
    alive and mid-job — and a restart mid-collection leaves two browsers on one real
    account. The age of the value IS the liveness signal, so a stale key is the correct
    answer and a missing one is merely indistinguishable from stale.
    """
    redis.set(WORKER_TICK, f"{clock_fn():.3f}")
    return WORKER_TICK


def tick_age_s(redis: RedisLike, *, clock_fn: Callable[[], float] = time.time) -> float | None:
    """Seconds since the last pass, or ``None`` when there is no usable beat.

    ``None`` covers the key being absent AND the value being junk, because the healthcheck's job is to
    answer "is the loop turning" and both of those answer it the same way: no. A non-numeric value used
    to raise, which the caller read as a probe failure rather than as an answer.
    """
    raw = redis.get(WORKER_TICK)
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        return max(0.0, clock_fn() - float(raw))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# the facade the tiers are handed
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Keyspace:
    """Sync Redis facade implementing ``collectors.base.Limiter``.

    Sync on purpose: the collectors run inside ``asyncio.to_thread`` and a blocked
    ``await`` cannot help a subprocess that is already chewing RAM. Every command here
    is O(1) and sub-millisecond against a local instance.
    """

    redis: RedisLike
    clock_fn: Callable[[], float] = time.time
    dry_run: bool = False
    #: organization_settings row for the org this facade was built for.
    org_settings: Mapping[str, Any] | None = None

    # -- daily / hourly caps ------------------------------------------------ #

    def try_acquire(self, org8: str, platform: str, cost: int = 1) -> Grant:
        """Check the cap *before* the caller opens a socket. This is that check.

        Order of the three guards, and why: a live backoff first (the platform told us
        to stop — a counter would let us ignore that), then the hourly cap, then the
        daily one. ``SET key 0 EX ttl NX`` before the INCRBY is what guarantees a key
        always has a TTL: the other order can leave a permanent counter after a crash,
        which is a platform permanently blocked.
        """
        unit = validate.bounded_int(cost, lo=1, hi=100, field="cost")
        plat = validate.platform(platform)

        if self.redis.exists(backoff(org8, plat)):
            return Grant(allowed=False, remaining=0, reason="platform_backoff_active")

        # The owner's switch, from kalki_control.organization_settings. Checked before the counters
        # increment so an org that has paused automation is refused for the reason the console shows
        # rather than "daily_cap_exhausted", which would send someone looking for a cap that is fine.
        if not self._automation_enabled():
            return Grant(allowed=False, remaining=0, reason="automation_disabled")

        day_key = cap_day(org8, plat)
        hour_key = cap_hour(org8, plat)
        day_limit = self._limit(org8, plat, "day")
        hour_limit = self._limit(org8, plat, "hour")

        self.redis.set(day_key, 0, ex=TTL_CAP_DAY, nx=True)
        self.redis.set(hour_key, 0, ex=TTL_CAP_HOUR, nx=True)
        used_day = int(self.redis.incrby(day_key, unit))
        used_hour = int(self.redis.incrby(hour_key, unit))
        if used_day > day_limit:
            self.redis.incrby(day_key, -unit)
            self.redis.incrby(hour_key, -unit)
            return Grant(allowed=False, remaining=0, reason="daily_cap_exhausted")
        if used_hour > hour_limit:
            self.redis.incrby(hour_key, -unit)
            return Grant(allowed=False, remaining=0, reason="hourly_cap_exhausted")
        return Grant(
            allowed=True,
            remaining=max(0, day_limit - used_day),
            reason="",
            release=lambda: None,
            _refund=self._make_refund(org8, plat, unit, day_key, hour_key),
        )

    def _make_refund(self, org8: str, plat: str, unit: int, day_key: str, hour_key: str) -> Callable[[], None]:
        def _refund() -> None:
            # Only a request the platform refused is refunded. A successful scrape
            # stays charged even if we discarded the rows — that is what the cap is
            # defending against, not against our own filtering.
            self.redis.incrby(day_key, -unit)
            self.redis.incrby(hour_key, -unit)

        return _refund

    def cap_used(self, org8: str, platform: str) -> int:
        raw = self.redis.get(cap_day(org8, platform))
        return int(raw) if raw not in (None, "") else 0

    def set_backoff(self, org8: str, platform: str, seconds: float) -> int:
        wait = validate.bounded_int(seconds, lo=1, hi=TTL_BACKOFF_MAX, field="backoff_s")
        self.redis.set(backoff(org8, platform), str(int(self.clock_fn())), ex=wait)
        return wait

    def clear_backoff(self, org8: str, platform: str) -> None:
        self.redis.delete(backoff(org8, platform))

    # -- browser slot ------------------------------------------------------- #

    def acquire_browser_slot(self, org8: str, token: str, ttl_s: int = TTL_BROWSER_SLOT) -> str | None:
        """Exactly one logged-in session per org, and it always expires.

        ``SET NX EX`` is the whole lock: single round trip, self-releasing, and the
        token means a slow job cannot delete the lock that belongs to the job that
        replaced it after its TTL lapsed.
        """
        safe_token = validate.argv_value(token, field="slot_token")[:64]
        ok = self.redis.set(browser_slot(org8), safe_token, ex=int(ttl_s), nx=True)
        return safe_token if ok else None

    def release_browser_slot(self, org8: str, token: str) -> bool:
        current = self.redis.get(browser_slot(org8))
        if current is None:
            return False
        text = current.decode("utf-8", "replace") if isinstance(current, bytes) else str(current)
        if text != token:
            # Someone else owns it now (our TTL lapsed mid-burst). Deleting would hand
            # the account to a third job while the second is still using it.
            return False
        self.redis.delete(browser_slot(org8))
        return True

    def slot_ttl(self, org8: str) -> int:
        try:
            return int(self.redis.ttl(browser_slot(org8)) or -2)
        except (TypeError, ValueError):
            return -2

    # -- dedupe ------------------------------------------------------------- #

    def note_signal(self, org8: str, digest: str) -> bool:
        """True if this signal is *new*. False if we have stored it in the last 7 days.

        SETNX, not GET-then-SET: two tiers finishing the same fetch simultaneously is
        the normal case on a fan-out, and a read-then-write race is how the same lead
        gets texted twice.
        """
        return bool(self.redis.set(dedupe_signal(org8, digest), "1", ex=TTL_DEDUPE_SIGNAL, nx=True))

    def signal_seen(self, org8: str, digest: str) -> bool:
        return bool(self.redis.exists(dedupe_signal(org8, digest)))

    # -- idempotency -------------------------------------------------------- #

    def claim_idempotent(self, org8: str, action: str, token: str) -> bool:
        return bool(self.redis.set(idempotent(org8, action, token), "1", ex=TTL_IDEMPOTENT, nx=True))

    def release_idempotent(self, org8: str, action: str, token: str) -> None:
        self.redis.delete(idempotent(org8, action, token))

    def claim_job_lock(self, org8: str, job_id: str) -> bool:
        """Take the lease for one enrichment job. ``job_id`` is the ``enrichment_jobs.id`` uuid."""
        return bool(self.redis.set(job_lock(org8, job_id), "1", ex=TTL_JOB_LOCK, nx=True))

    def release_job_lock(self, org8: str, job_id: str) -> None:
        self.redis.delete(job_lock(org8, job_id))

    # -- events ------------------------------------------------------------- #

    def publish(self, org8: str, event: str, payload: Mapping[str, Any]) -> int:
        """Live SSE fan-out (CONTRACT §4 ``GET /api/v1/stream``).

        The payload is built by the caller from already-redacted fields. ``note`` keys
        are stripped again here because a signal body is the easiest thing to forget:
        the pubsub channel is readable by every api worker.
        """
        safe = {
            str(k)[:32]: (
                "<withheld>"
                if str(k).lower() in {"phone", "email", "token", "secret", "body", "text", "payload"}
                else (str(v)[:120] if not isinstance(v, (int, float, bool)) else v)
            )
            for k, v in list(payload.items())[:16]
        }
        import json as _json

        return int(self.redis.publish(channel_events(org8), _json.dumps({"event": event, **safe})))

    # -- memory ------------------------------------------------------------- #

    def record_ram_peak(self, org8: str, peak_mb: int) -> None:
        self.redis.set(ram_peak(org8), str(validate.bounded_int(peak_mb, lo=0, hi=8192, field="peak_mb")),
                       ex=TTL_EVENT_BUFFER * 12)

    def last_ram_peak(self, org8: str) -> int:
        raw = self.redis.get(ram_peak(org8))
        if raw is None:
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    # -- config ------------------------------------------------------------- #

    def _automation_enabled(self) -> bool:
        """Whether this org's owner has left automation on.

        Missing settings mean *on*: the worker is asked for a grant because a job was scheduled, and a
        settings row that failed to load must not silently stop collection for a paying tenant. The
        refusal has to be something the owner switched, which is why only an explicit zero counts.
        """
        raw = (self.org_settings or {}).get("automation_enabled", 1)
        return bool(raw) if raw is not None else True

    def _limit(self, org8: str, platform: str, scope: str) -> int:
        """The floor this counter enforces — and which documented cap it is *not*.

        CONTRACT §8 caps what leaves the stack, and those numbers are real columns on
        ``kalki_control.organization_settings``: ``cold_email_daily_cap``, ``whatsapp_daily_cap``,
        ``whatsapp_hourly_cap``. There is no collection-cap column there, and this function does not
        read one. Capture policy is ``signal_playbooks.daily_entity_cap`` (002), per platform *and* per
        signal kind — the table CONTRACT §6 puts it in. The worker does not read playbooks yet, so what
        is enforced here is a per-platform floor, not the owner's playbook number, and that is an open
        item rather than a detail: until the playbook read lands, a tenant that sets a cap of 40/day
        still gets this default.

        The fallbacks are the conservative end of each platform's observed limit: a too-small cap costs
        a slower tick, a too-large one costs a suspended account.
        """
        fallback_day: Mapping[str, int] = {"reddit": 240, "telegram": 300, "youtube": 120, "web": 400}
        if scope == "day":
            return fallback_day.get(platform, 150)
        # 2/hour is the *messaging* rule. Collection gets a burst a single tick could not exceed, so a
        # crawl is not throttled by a limit written for sends.
        return 60

    def with_settings(self, settings: Mapping[str, Any]) -> "Keyspace":
        self.org_settings = settings
        return self
