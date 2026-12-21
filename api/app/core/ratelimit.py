"""Durable rate limiting with an in-process L1.

Why two layers: the L1 map makes a 10/min-per-IP check free for the 480 MB budget, but it is
per-process and dies on restart — useless for an account lockout that must survive a deploy and
must follow the account across IPs. So account decisions are computed from the durable bucket
(`kalki_control.auth_rate_limits`) and the L1 only short-circuits traffic that is comfortably
*inside* the window.

Progressive lockout is per **account**, never per IP: otherwise rotating addresses resets it.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Protocol

from app.core.config import Settings
from app.core.errors import ApiError, ErrorCode


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int = 0
    remaining: int = 0
    locked: bool = False

    def raise_if_blocked(self, *, message: str) -> None:
        if self.allowed:
            return
        raise ApiError(429, ErrorCode.ACCOUNT_LOCKED if self.locked else ErrorCode.RATE_LIMITED,
                       message, retry_after=max(1, self.retry_after), details={"locked": self.locked})


class Bucket:
    """The durable shape a rate bucket must return."""

    __slots__ = ("count", "window_reset_at", "strikes", "locked_until")

    def __init__(self, count: int, window_reset_at: int, strikes: int = 0, locked_until: int = 0) -> None:
        self.count = count
        self.window_reset_at = window_reset_at
        self.strikes = strikes
        self.locked_until = locked_until


class RateStore(Protocol):
    async def bucket_get(self, key: str, capacity: int, window_s: int, now: int) -> Bucket: ...
    async def bucket_fail(self, key: str, capacity: int, window_s: int, now: int, *,
                          base_lock_s: int, max_lock_s: int) -> Bucket: ...
    async def bucket_reset(self, key: str) -> None: ...


class _L1:
    """Bounded monotonic counter per key. Oldest evicted; never unbounded memory."""

    def __init__(self, capacity_entries: int = 4096) -> None:
        self._map: OrderedDict[str, list[float]] = OrderedDict()
        self._capacity = capacity_entries

    def bump(self, key: str, window_s: float, now: float) -> int:
        entry = self._map.get(key)
        if entry is None or entry[1] <= now:
            entry = [1, now + window_s]
        else:
            entry[0] += 1
        self._map[key] = entry
        if len(self._map) > self._capacity:
            self._map.popitem(last=False)
        return int(entry[0])

    def reset(self, key: str) -> None:
        self._map.pop(key, None)

    def clear(self) -> None:
        self._map.clear()


class RateLimiter:
    def __init__(self, control: RateStore, settings: Settings, *, clock=time.time) -> None:
        self._control = control
        self._s = settings
        self._now = clock
        self._l1 = _L1()

    # -- auth: per IP ---------------------------------------------------------------
    async def auth_ip(self, ip: str) -> Decision:
        return await self._window(f"ip|{ip}|auth", self._s.auth_ip_per_min, 60)

    async def request_access_ip(self, ip: str) -> Decision:
        return await self._window(f"ip|{ip}|access-request", 5, 3600)

    async def request_access_domain(self, domain: str) -> Decision:
        return await self._window(f"domain|{domain}|access-request", 3, 86_400)

    async def org_budget(self, org8: str) -> Decision:
        return await self._window(f"org|{org8}", self._s.org_per_min, 60)

    async def webhook(self, org8: str) -> Decision:
        return await self._window(f"org|{org8}|webhook", 120, 60)

    # -- auth: per account ----------------------------------------------------------
    async def account(self, user_id: str) -> Decision:
        """Is this account currently allowed to attempt an authentication?"""
        now = int(self._now())
        bucket = await self._control.bucket_get(_account_key(user_id), self._s.auth_account_per_15min, 900, now)
        if bucket.locked_until > now:
            return Decision(False, bucket.locked_until - now, 0, locked=True)
        if bucket.count >= self._s.auth_account_per_15min:
            return Decision(False, max(1, bucket.window_reset_at - now), 0)
        return Decision(True, 0, self._s.auth_account_per_15min - bucket.count)

    async def account_failure(self, user_id: str) -> Decision:
        """Record a bad credential; lockout grows 15m -> 30m -> 60m and stays capped."""
        now = int(self._now())
        bucket = await self._control.bucket_fail(
            _account_key(user_id), self._s.auth_account_per_15min, 900, now,
            base_lock_s=self._s.lockout_base_s, max_lock_s=self._s.lockout_max_s)
        self._l1.reset(_account_key(user_id))
        if bucket.locked_until > now:
            return Decision(False, bucket.locked_until - now, 0, locked=True)
        if bucket.count >= self._s.auth_account_per_15min:
            return Decision(False, max(1, bucket.window_reset_at - now), 0)
        return Decision(True, 0, max(0, self._s.auth_account_per_15min - bucket.count))

    async def account_success(self, user_id: str) -> None:
        await self._control.bucket_reset(_account_key(user_id))
        self._l1.reset(_account_key(user_id))

    async def reset_key(self, key: str) -> None:
        await self._control.bucket_reset(key)
        self._l1.reset(key)

    async def _window(self, key: str, capacity: int, window_s: int) -> Decision:
        now = int(self._now())
        l1_count = self._l1.bump(key, window_s, float(now))
        if l1_count < capacity:
            return Decision(True, 0, capacity - l1_count)
        bucket = await self._control.bucket_get(key, capacity, window_s, now)
        if bucket.count >= capacity:
            return Decision(False, max(1, bucket.window_reset_at - now), 0)
        return Decision(True, 0, max(0, capacity - bucket.count))


def _account_key(user_id: str) -> str:
    return f"account|{user_id}|auth"
