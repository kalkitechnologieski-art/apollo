"""Redis-backed side stores: idempotency, webhook replay, job status, SSE pub/sub.

All keys are `k:<org8>:...` (CONTRACT §2). Anything global is `k:_:...`. Redis is 96 MB total,
so every key here carries a TTL and nothing is stored without an expiry except the durable rate
buckets, which are the rate limiter's source of truth.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator

from app.core.db import utcnow
from app.core.errors import ApiError, ErrorCode

log = logging.getLogger("kalki.redis")

IDEMPOTENCY_TTL_S = 86_400
JOB_TTL_S = 7 * 86_400


def key_idem(org8_or_scope: str, key: str) -> str:
    return f"k:{org8_or_scope}:idem:{key}"[:200]


def key_seen(namespace: str, delivery_id: str) -> str:
    return f"k:{namespace}:seen:{delivery_id}"[:200]


def key_job(org8: str, job_id: str) -> str:
    return f"k:{org8}:job:{job_id}"


def channel(org8: str, event: str) -> str:
    """One channel per org per event family: an SSE subscriber only ever joins its own org."""
    return f"k:{org8}:ev:{event}"


ALL_EVENTS = ("new_consumer", "job_update", "session_alert", "tap_request")


class RedisSide:
    """One client, decode_responses=True, tiny pool. Commands are all O(1)."""

    def __init__(self, url: str, *, client: Any = None) -> None:
        self._url = url
        self._client = client
        self._pubsub_client: Any = client
        self._own = client is None

    async def start(self) -> None:
        if self._client is None:
            from redis import asyncio as aioredis  # noqa: PLC0415

            self._client = aioredis.from_url(self._url, decode_responses=True,
                                             max_connections=16, socket_connect_timeout=2,
                                             socket_timeout=2, health_check_interval=30)
            self._pubsub_client = aioredis.from_url(self._url, decode_responses=True,
                                                    max_connections=16, socket_connect_timeout=2,
                                                    socket_timeout=None, health_check_interval=15)

    async def stop(self) -> None:
        if self._own:
            for cli in (self._pubsub_client, self._client):
                if cli is not None:
                    closer = getattr(cli, "aclose", None) or getattr(cli, "close", None)
                    if closer is not None:
                        result = closer()
                        if hasattr(result, "__await__"):
                            await result
            self._pubsub_client = None
            self._client = None

    @property
    def client(self) -> Any:
        if self._client is None:
            raise RuntimeError("redis not started")
        return self._client

    # -- idempotency ---------------------------------------------------------------

    async def claim(self, scope: str, key: str, fingerprint: str, ttl_s: int) -> str:
        name = key_idem(scope, key)
        try:
            ok = await self.client.set(name, fingerprint, nx=True, ex=min(ttl_s, IDEMPOTENCY_TTL_S))
            if ok:
                return "new"
            current = await self.client.get(name)
            return "same" if current == fingerprint else "conflict"
        except Exception as exc:
            # A write that cannot be de-duplicated is a write that might happen twice.
            log.warning("idempotency store unavailable kind=%s", type(exc).__name__)
            raise asyncio.CancelledError() from exc

    async def release(self, scope: str, key: str) -> None:
        try:
            await self.client.delete(key_idem(scope, key))
        except Exception:
            pass

    # -- replay guard ---------------------------------------------------------------

    async def seen_before(self, namespace: str, delivery_id: str, ttl_s: int) -> bool:
        name = key_seen(namespace, delivery_id)
        try:
            added = await self.client.set(name, "1", nx=True, ex=ttl_s)
            return not added
        except Exception as exc:
            # Fail closed. A replay guard that is down must not quietly let a duplicate through,
            # and it must not raise BaseException either: 503 with the contract error shape.
            log.warning("replay guard unavailable kind=%s", type(exc).__name__)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "The replay guard is unavailable.") from exc

    # -- job status ------------------------------------------------------------------

    async def create(self, *, org8: str, job_id: str, kind: str, meta: dict[str, Any], at: int) -> None:
        payload = {"job_id": job_id, "kind": kind, "state": "queued", "created_at": at, "updated_at": at,
                   "progress": 0, "detail": meta}
        await self.client.set(key_job(org8, job_id), json.dumps(payload, separators=(",", ":")), ex=JOB_TTL_S)

    async def get(self, org8: str, job_id: str) -> dict[str, Any] | None:
        raw = await self.client.get(key_job(org8, job_id))
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None

    # -- pub/sub ----------------------------------------------------------------------

    async def publish(self, channel_name: str, event: dict[str, Any]) -> int:
        try:
            return int(await self.client.publish(channel_name, json.dumps(event, separators=(",", ":"))))
        except Exception as exc:
            log.warning("publish failed kind=%s", type(exc).__name__)
            return 0

    def subscribe(self, channel_name: str) -> "RedisSubscription":
        return RedisSubscription(self._pubsub_client or self.client, channel_name)


class RedisSubscription:
    def __init__(self, client: Any, channel_name: str) -> None:
        self.channel = channel_name
        self._client = client
        self._pubsub: Any = None

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        self._pubsub = self._client.pubsub(ignore_subscribe_messages=True)
        try:
            await self._pubsub.subscribe(self.channel)
            async for message in self._pubsub.listen():
                if not isinstance(message, dict) or message.get("type") != "message":
                    continue
                data = message.get("data")
                if not data:
                    continue
                try:
                    parsed = json.loads(data) if isinstance(data, str) else data
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    yield parsed
        finally:
            try:
                await self._pubsub.unsubscribe(self.channel)
            except Exception:
                pass
            closer = getattr(self._pubsub, "aclose", None) or getattr(self._pubsub, "close", None)
            if closer is not None:
                result = closer()
                if hasattr(result, "__await__"):
                    await result

    async def close(self) -> None:
        if self._pubsub is not None:
            closer = getattr(self._pubsub, "aclose", None) or getattr(self._pubsub, "close", None)
            if closer is not None:
                result = closer()
                if hasattr(result, "__await__"):
                    await result


class DurableBuckets:
    """`kalki_control.auth_rate_limits` accessed through Redis-free SQL.

    Kept as a separate object from the limiter so the limiter can be unit-tested with a fake
    bucket, and so the lockout arithmetic has exactly one home (app.core.ratelimit).

    The table is `(scope, bucket_key, hits, window_start, locked_until)`, PK on the first two, and
    three consequences are not optional:

    * **`scope` is in every predicate.** `chk_rate_scope` restricts it to ip|account|org|reset|totp;
      the limiter's own key grammar (`account|<id>|auth`) already carries it as field one, so it is
      derived (`_scope`) rather than threaded through four call sites. A `domain|...` key has no
      legal scope: rather than widen the CHECK, the per-domain access-request counter rides
      `reset` — the scope that means "unauthenticated abuse counter" — and it is reported as a
      schema gap.
    * **`window_start`/`locked_until` are DATETIME(3).** Every bind is a datetime; every read is
      converted back to epoch seconds on the way out, because `core/ratelimit.py` compares them
      against its integer clock (`core/db.py::utcnow`).
    * **there is no DELETE grant on `kalki_control`.** A reset is therefore an UPDATE of the
      counters, and the strike history that progressive lockout needs has no column of its own, so
      it is a second row (`<key>|strikes`). `chk_rate_window` (`locked_until > window_start`) is
      satisfied on every write by starting the window at the moment the lock is taken out.
    """

    def __init__(self, db: Any) -> None:
        self._db = db

    _SELECT = "SELECT bucket_key, hits, window_start, locked_until FROM auth_rate_limits " \
              "WHERE scope = %s AND bucket_key = %s"
    _SELECT_LOCK = "SELECT hits, window_start, locked_until FROM auth_rate_limits " \
                   "WHERE scope = %s AND bucket_key = %s FOR UPDATE"
    _INSERT = "INSERT INTO auth_rate_limits (scope, bucket_key, hits, window_start, locked_until) " \
              "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE hits = VALUES(hits), " \
              "window_start = VALUES(window_start), locked_until = VALUES(locked_until)"
    _UPDATE = "UPDATE auth_rate_limits SET hits = %s, window_start = %s, locked_until = %s " \
              "WHERE scope = %s AND bucket_key = %s"
    _CLEAR = "UPDATE auth_rate_limits SET hits = 0, window_start = %s, locked_until = NULL " \
             "WHERE scope = %s AND bucket_key = %s"

    async def bucket_get(self, key: str, capacity: int, window_s: int, now: int) -> Any:
        from app.core.db import to_epoch
        from app.core.ratelimit import Bucket

        scope, bucket = _scope(key)
        row = await self._db.fetch_one(self._SELECT, (scope, bucket))
        if row is None:
            return Bucket(0, now + window_s, 0, 0)
        reset = to_epoch(row.get("window_start")) + window_s
        locked = to_epoch(row.get("locked_until"))
        strikes = await self._strikes(scope, bucket)
        if locked > now:
            return Bucket(int(row.get("hits") or 0), max(reset, locked), strikes, locked)
        if reset <= now:
            return Bucket(0, now + window_s, strikes, 0)
        return Bucket(int(row.get("hits") or 0), reset, strikes, 0)

    async def bucket_fail(self, key: str, capacity: int, window_s: int, now: int, *,
                          base_lock_s: int, max_lock_s: int) -> Any:
        from app.core.db import epoch_to_dt, to_epoch
        from app.core.ratelimit import Bucket

        # Read-modify-write under a row lock, one transaction: contention here is a handful of
        # attackers per minute, not a hot path, so correctness is worth the round trips.
        scope, bucket = _scope(key)
        async with self._db.tx() as tx:
            row = await tx.fetch_one(self._SELECT_LOCK, (scope, bucket))
            strike_row = await tx.fetch_one(self._SELECT_LOCK, (scope, _strikes_key(bucket)))
            reset = to_epoch((row or {}).get("window_start")) + window_s
            live_lock = to_epoch((row or {}).get("locked_until")) > now
            hits = 1 if (row is None or (reset <= now and not live_lock)) else int(row.get("hits") or 0) + 1
            strikes = int((strike_row or {}).get("hits") or 0) + 1
            moment = epoch_to_dt(now) or utcnow()
            locked = to_epoch((row or {}).get("locked_until")) if live_lock else 0
            window_start = (row or {}).get("window_start") or moment
            if hits >= capacity:
                rounds = max(1, strikes // max(1, capacity))
                locked = now + min(max_lock_s, base_lock_s * (2 ** min(rounds - 1, 5)))
                # The lock opens a new window: `locked_until > window_start` is a CHECK, so an
                # old window_start with a new lock is not a legal row.
                window_start = moment
            strike_start = (strike_row or {}).get("window_start") or moment
            await _upsert(tx, scope, bucket, hits, window_start, epoch_to_dt(locked) if locked else None)
            await _upsert(tx, scope, _strikes_key(bucket), strikes, strike_start, None)
        return Bucket(hits, to_epoch(window_start) + window_s, strikes, locked)

    async def bucket_reset(self, key: str) -> None:
        scope, bucket = _scope(key)
        await self._db.execute(self._CLEAR, (utcnow(), scope, bucket))
        await self._db.execute(self._CLEAR, (utcnow(), scope, _strikes_key(bucket)))

    async def window_count(self, key: str, window_s: int, now: int) -> int:
        from app.core.db import to_epoch

        scope, bucket = _scope(key)
        row = await self._db.fetch_one(self._SELECT, (scope, bucket))
        if row is None or to_epoch(row.get("window_start")) + window_s <= now:
            return 0
        return int(row.get("hits") or 0)

    async def _strikes(self, scope: str, bucket: str) -> int:
        row = await self._db.fetch_one(self._SELECT, (scope, _strikes_key(bucket)))
        return int(row.get("hits") or 0) if row else 0


def _scope(key: str) -> tuple[str, str]:
    """Limiter key -> (legal scope, bucket_key), clipped to the column widths (16 / 128)."""
    head = str(key).split("|", 1)[0].strip().lower()
    scope = {"ip": "ip", "account": "account", "org": "org", "reset": "reset", "totp": "totp"}.get(head, "reset")
    return scope, str(key)[:128]


def _strikes_key(bucket: str) -> str:
    return f"{bucket[:112]}|strikes"


async def _upsert(tx: Any, scope: str, bucket: str, hits: int, window_start: Any, locked_until: Any) -> None:
    """One statement, so the counter cannot be lost between a failed UPDATE and its INSERT: an
    UPDATE that matches zero rows and an UPDATE that changes nothing (same value) both report 0,
    and treating that as "insert it" would then die on the duplicate key."""
    await tx.execute(DurableBuckets._INSERT, (scope, bucket, hits, window_start, locked_until))
