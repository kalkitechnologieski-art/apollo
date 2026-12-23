"""Adaptive hybrid scraper, 3-tier competitor scheduler, circuit breaker, DLQ & live event publisher.

Aligned with late-2026 stability controls for a 4 GB free RAM VPS:
- **Adaptive TLS/HTTP3 + zero-WebDriver CDP fetcher** following ``Scrapling``'s
  ``FetcherSession`` (fast HTTP/TLS fingerprint path) / ``StealthySession`` (stealth
  fallback path) pattern. Uses ``scrapling`` or ``curl_cffi`` when installed, or
  cleanly reports ``unavailable`` without inventing fake responses.
- **3-tier competitor priority scheduler**: ``hyper_hot`` / ``warm`` / ``cold`` poll
  intervals so high-velocity targets stay fresh without starving the 2-vCPU host.
- **Per-account CircuitBreaker**: ``CLOSED -> OPEN -> HALF_OPEN`` state machine
  tripping on consecutive errors, HTTP 429s, or login/checkpoint challenges.
- **DeadLetterQueue**: in-memory + Redis list/stream adapter for failed enrichment
  retries with exponential backoff and ``max_attempts``.
- **Redis Streams/PubSub event publisher**: ``publish_signal_event`` matching
  ``k:<org8>:ev:signal_dot`` and ``kalki:pubsub:live_events``.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

PriorityTier = Literal["hyper_hot", "warm", "cold"]
BreakerState = Literal["CLOSED", "OPEN", "HALF_OPEN"]
SessionMode = Literal["fetcher", "stealthy"]

DEFAULT_POLL_INTERVALS_S: Final[dict[PriorityTier, int]] = {
    "hyper_hot": 120,   # 2 min
    "warm": 900,        # 15 min
    "cold": 3600,       # 60 min
}

GLOBAL_LIVE_EVENTS_CHANNEL: Final[str] = "kalki:pubsub:live_events"


def org_signal_dot_channel(org8: str) -> str:
    """Org-scoped Pub/Sub channel matching ``api/app/services/redis_store.py``."""
    return f"k:{org8}:ev:signal_dot"


# --------------------------------------------------------------------------- #
# Adaptive TLS/HTTP3 + zero-WebDriver CDP fetcher abstraction
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    ok: bool
    status_code: int | None
    mode: SessionMode
    backend: str
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    elapsed_ms: int = 0
    error: str = ""


class AdaptiveFetcher:
    """Two-tier adaptive session wrapper inspired by ``Scrapling``.

    - ``fetch(..., mode="fetcher")`` attempts ``scrapling.fetchers.FetcherSession``
      when installed, falling back to ``curl_cffi.requests.AsyncSession`` (TLS/HTTP2-3
      impersonation) when installed.
    - ``fetch(..., mode="stealthy")`` attempts ``scrapling.fetchers.StealthySession``
      when installed.
    - When optional scraping backends are absent, returns ``ok=False`` with
      ``error="backend_unavailable:<mode>"`` rather than fabricating HTML.
    """

    def __init__(
        self,
        *,
        timeout_s: float = 15.0,
        impersonate: str = "chrome",
        transport: Callable[[str, SessionMode, float], FetchResult] | None = None,
    ) -> None:
        self.timeout_s = float(timeout_s)
        self.impersonate = impersonate
        self._transport = transport

    @staticmethod
    def detect_backends() -> dict[str, bool]:
        """Probe which adaptive TLS/stealth backends are installed in this interpreter."""
        available = {"scrapling_fetcher": False, "scrapling_stealthy": False, "curl_cffi": False}
        try:
            from scrapling.fetchers import FetcherSession  # type: ignore[import-not-found]  # noqa: F401

            available["scrapling_fetcher"] = True
        except (ImportError, OSError):
            available["scrapling_fetcher"] = False
        try:
            from scrapling.fetchers import StealthySession  # type: ignore[import-not-found]  # noqa: F401

            available["scrapling_stealthy"] = True
        except (ImportError, OSError):
            available["scrapling_stealthy"] = False
        try:
            import curl_cffi  # type: ignore[import-not-found]  # noqa: F401

            available["curl_cffi"] = True
        except (ImportError, OSError):
            available["curl_cffi"] = False
        return available

    async def fetch(self, url: str, *, mode: SessionMode = "fetcher") -> FetchResult:
        if not url or not url.startswith(("http://", "https://")):
            return FetchResult(
                url=url,
                ok=False,
                status_code=None,
                mode=mode,
                backend="none",
                error="invalid_url",
            )
        if self._transport is not None:
            return await asyncio.to_thread(self._transport, url, mode, self.timeout_s)

        started = time.monotonic()
        if mode == "stealthy":
            return await asyncio.to_thread(self._fetch_stealthy_sync, url, started)
        return await asyncio.to_thread(self._fetch_tls_sync, url, started)

    def _fetch_tls_sync(self, url: str, started: float) -> FetchResult:
        # 1. Preferred: Scrapling FetcherSession (adaptive TLS/HTTP3)
        try:
            from scrapling.fetchers import FetcherSession  # type: ignore[import-not-found]

            with FetcherSession(impersonate=self.impersonate) as session:
                resp = session.get(url, timeout=self.timeout_s)
                status = int(getattr(resp, "status", 0) or 0)
                body = str(getattr(resp, "html_content", None) or getattr(resp, "text", "") or "")
                return FetchResult(
                    url=url,
                    ok=200 <= status < 400,
                    status_code=status or None,
                    mode="fetcher",
                    backend="scrapling.FetcherSession",
                    body=body,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
        except ImportError:
            pass
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            return FetchResult(
                url=url,
                ok=False,
                status_code=None,
                mode="fetcher",
                backend="scrapling.FetcherSession",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )

        # 2. Fallback: curl_cffi (pinned in worker/requirements.txt)
        try:
            from curl_cffi import requests as cffi_requests  # type: ignore[import-not-found]

            resp = cffi_requests.get(url, impersonate=self.impersonate, timeout=self.timeout_s)
            status = int(resp.status_code)
            return FetchResult(
                url=url,
                ok=200 <= status < 400,
                status_code=status,
                mode="fetcher",
                backend="curl_cffi",
                body=str(resp.text or ""),
                headers={str(k): str(v) for k, v in dict(resp.headers).items()},
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except ImportError:
            return FetchResult(
                url=url,
                ok=False,
                status_code=None,
                mode="fetcher",
                backend="none",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error="backend_unavailable:fetcher",
            )
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            return FetchResult(
                url=url,
                ok=False,
                status_code=None,
                mode="fetcher",
                backend="curl_cffi",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )

    def _fetch_stealthy_sync(self, url: str, started: float) -> FetchResult:
        try:
            from scrapling.fetchers import StealthySession  # type: ignore[import-not-found]

            with StealthySession(headless=True) as session:
                resp = session.fetch(url)
                status = int(getattr(resp, "status", 0) or 0)
                body = str(getattr(resp, "html_content", None) or getattr(resp, "text", "") or "")
                return FetchResult(
                    url=url,
                    ok=200 <= status < 400,
                    status_code=status or None,
                    mode="stealthy",
                    backend="scrapling.StealthySession",
                    body=body,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
        except ImportError:
            return FetchResult(
                url=url,
                ok=False,
                status_code=None,
                mode="stealthy",
                backend="none",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error="backend_unavailable:stealthy",
            )
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            return FetchResult(
                url=url,
                ok=False,
                status_code=None,
                mode="stealthy",
                backend="scrapling.StealthySession",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )


# --------------------------------------------------------------------------- #
# Per-account CircuitBreaker (CLOSED -> OPEN -> HALF_OPEN)
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class CircuitBreaker:
    """Protects scraper accounts from cascading bans, HTTP 429 storms, and checkpoints."""

    account_id: str
    failure_threshold: int = 3
    recovery_timeout_s: float = 300.0
    clock: Callable[[], float] = time.monotonic

    state: BreakerState = "CLOSED"
    consecutive_failures: int = 0
    opened_at: float | None = None
    last_reason: str = ""

    def allow_request(self) -> bool:
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN":
            if self.opened_at is not None and (self.clock() - self.opened_at) >= self.recovery_timeout_s:
                self.state = "HALF_OPEN"
                return True
            return False
        # HALF_OPEN allows a single probe call to verify recovery.
        return True

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None
        self.last_reason = ""
        self.state = "CLOSED"

    def record_failure(
        self,
        *,
        status_code: int | None = None,
        checkpoint: bool = False,
        reason: str = "",
    ) -> BreakerState:
        self.consecutive_failures += 1
        self.last_reason = reason or (f"http_{status_code}" if status_code else "error")
        immediate_trip = checkpoint or status_code == 429
        if self.state == "HALF_OPEN" or immediate_trip or self.consecutive_failures >= self.failure_threshold:
            self.state = "OPEN"
            self.opened_at = self.clock()
        return self.state


# --------------------------------------------------------------------------- #
# 3-tier competitor priority scheduler
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class ScheduledTarget:
    target_id: str
    tier: PriorityTier
    url: str
    last_polled_at: float = 0.0
    next_poll_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


class CompetitorScheduler:
    """3-tier priority scheduler (``hyper_hot``, ``warm``, ``cold``)."""

    def __init__(
        self,
        *,
        intervals_s: dict[PriorityTier, int] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.intervals_s: dict[PriorityTier, int] = dict(DEFAULT_POLL_INTERVALS_S)
        if intervals_s:
            self.intervals_s.update(intervals_s)
        self._clock = clock
        self._targets: dict[str, ScheduledTarget] = {}

    def register(
        self,
        target_id: str,
        url: str,
        *,
        tier: PriorityTier = "warm",
        metadata: dict[str, Any] | None = None,
    ) -> ScheduledTarget:
        if tier not in self.intervals_s:
            raise ValueError(f"unknown priority tier: {tier!r}")
        now = self._clock()
        target = ScheduledTarget(
            target_id=target_id,
            tier=tier,
            url=url,
            last_polled_at=0.0,
            next_poll_at=now,
            metadata=dict(metadata or {}),
        )
        self._targets[target_id] = target
        return target

    def due_targets(self, *, limit: int = 20) -> list[ScheduledTarget]:
        """Return targets due for polling, ordered by tier priority then oldest next_poll_at."""
        tier_rank: dict[PriorityTier, int] = {"hyper_hot": 0, "warm": 1, "cold": 2}
        now = self._clock()
        due = [t for t in self._targets.values() if t.next_poll_at <= now]
        due.sort(key=lambda t: (tier_rank[t.tier], t.next_poll_at))
        return due[: max(0, limit)]

    def mark_polled(self, target_id: str, *, backoff_multiplier: float = 1.0) -> ScheduledTarget | None:
        target = self._targets.get(target_id)
        if target is None:
            return None
        now = self._clock()
        interval = self.intervals_s[target.tier] * max(1.0, backoff_multiplier)
        target.last_polled_at = now
        target.next_poll_at = now + interval
        return target

    def set_tier(self, target_id: str, tier: PriorityTier) -> ScheduledTarget | None:
        if tier not in self.intervals_s:
            raise ValueError(f"unknown priority tier: {tier!r}")
        target = self._targets.get(target_id)
        if target is None:
            return None
        target.tier = tier
        if target.last_polled_at > 0:
            target.next_poll_at = target.last_polled_at + self.intervals_s[tier]
        return target


# --------------------------------------------------------------------------- #
# Dead-Letter Queue (in-memory + Redis adapter)
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class DLQItem:
    id: str
    job_kind: str
    payload: dict[str, Any]
    error: str
    attempt: int = 1
    max_attempts: int = 5
    next_retry_at: float = 0.0
    created_at: float = field(default_factory=time.time)

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "job_kind": self.job_kind,
                "payload": self.payload,
                "error": self.error,
                "attempt": self.attempt,
                "max_attempts": self.max_attempts,
                "next_retry_at": self.next_retry_at,
                "created_at": self.created_at,
            },
            separators=(",", ":"),
            default=str,
        )

    @classmethod
    def from_json(cls, raw: str) -> DLQItem:
        data = json.loads(raw)
        return cls(
            id=str(data["id"]),
            job_kind=str(data["job_kind"]),
            payload=dict(data.get("payload") or {}),
            error=str(data.get("error") or ""),
            attempt=int(data.get("attempt") or 1),
            max_attempts=int(data.get("max_attempts") or 5),
            next_retry_at=float(data.get("next_retry_at") or 0.0),
            created_at=float(data.get("created_at") or 0.0),
        )


def compute_backoff_s(attempt: int, *, base_s: float = 15.0, cap_s: float = 3600.0) -> float:
    """Exponential backoff delay in seconds (capped)."""
    exp = max(0, int(attempt) - 1)
    return float(min(cap_s, base_s * (2 ** exp)))


class RedisLike(Protocol):
    async def publish(self, channel: str, message: str) -> Any: ...
    async def rpush(self, key: str, value: str) -> Any: ...
    async def lpop(self, key: str) -> Any: ...


class DeadLetterQueue:
    """Retry queue with exponential backoff & max attempts (in-memory or Redis List)."""

    def __init__(
        self,
        *,
        redis_client: Any = None,
        redis_key: str = "k:_:dlq:enrich",
        base_backoff_s: float = 15.0,
        cap_backoff_s: float = 3600.0,
        default_max_attempts: int = 5,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis_client
        self.redis_key = redis_key
        self.base_backoff_s = base_backoff_s
        self.cap_backoff_s = cap_backoff_s
        self.default_max_attempts = default_max_attempts
        self._clock = clock
        self._items: deque[DLQItem] = deque()
        self.dropped_count: int = 0

    async def enqueue(
        self,
        job_kind: str,
        payload: dict[str, Any],
        error: str,
        *,
        attempt: int = 1,
        max_attempts: int | None = None,
    ) -> DLQItem | None:
        limit = int(max_attempts if max_attempts is not None else self.default_max_attempts)
        if attempt > limit:
            self.dropped_count += 1
            return None
        now = self._clock()
        delay = compute_backoff_s(attempt, base_s=self.base_backoff_s, cap_s=self.cap_backoff_s)
        item = DLQItem(
            id=str(uuid.uuid4()),
            job_kind=job_kind,
            payload=dict(payload),
            error=str(error)[:400],
            attempt=int(attempt),
            max_attempts=limit,
            next_retry_at=now + delay,
            created_at=now,
        )
        if self._redis is not None:
            await self._redis.rpush(self.redis_key, item.to_json())
        else:
            self._items.append(item)
        return item

    async def pop_ready(self) -> DLQItem | None:
        now = self._clock()
        if self._redis is not None:
            raw = await self._redis.lpop(self.redis_key)
            if not raw:
                return None
            item = DLQItem.from_json(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
            if item.next_retry_at > now:
                await self._redis.rpush(self.redis_key, item.to_json())
                return None
            return item

        for _ in range(len(self._items)):
            candidate = self._items.popleft()
            if candidate.next_retry_at <= now:
                return candidate
            self._items.append(candidate)
        return None

    def pending_count(self) -> int:
        return len(self._items)


# --------------------------------------------------------------------------- #
# Redis Streams / PubSub live signal publisher
# --------------------------------------------------------------------------- #


async def publish_signal_event(
    redis_client: Any,
    org8: str,
    payload: dict[str, Any],
    *,
    stream_key: str | None = None,
    stream_maxlen: int = 1000,
    also_publish_global: bool = False,
) -> dict[str, Any]:
    """Publish a live signal event to ``k:<org8>:ev:signal_dot`` (and optional Stream/global).

    Returns a summary dict with channels published so callers and tests can assert exact routing.
    """
    chan = org_signal_dot_channel(org8)
    envelope = {**payload, "org8": org8, "event": "signal_dot"}
    encoded = json.dumps(envelope, separators=(",", ":"), default=str)

    channels_sent: list[str] = []
    if hasattr(redis_client, "publish"):
        await redis_client.publish(chan, encoded)
        channels_sent.append(chan)
        if also_publish_global:
            await redis_client.publish(GLOBAL_LIVE_EVENTS_CHANNEL, encoded)
            channels_sent.append(GLOBAL_LIVE_EVENTS_CHANNEL)

    stream_id: str | None = None
    if stream_key and hasattr(redis_client, "xadd"):
        stream_id = await redis_client.xadd(
            stream_key,
            {"org8": org8, "payload": encoded},
            maxlen=stream_maxlen,
            approximate=True,
        )

    return {
        "channels": channels_sent,
        "stream_key": stream_key,
        "stream_id": stream_id,
    }
