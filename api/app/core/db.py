"""Database access. Two pools, one boundary.

`kalki_api` -> `kalki_control` only. Tenant traffic runs on a *different* connection opened as
`kt_<org8>`, which holds SELECT/INSERT/UPDATE/DELETE on exactly one schema and no DDL. That is
why no query in this codebase needs an `org_id = %s` predicate for safety: a missed predicate
fails with ER_TABLEACCESS_DENIED instead of leaking another tenant's rows. The predicates are
still there because `org_id` is the leading PK column and the dump must stay self-describing.

Everything here is lazy-imported: `aiomysql` must not be needed to import the app for tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol, Sequence

from app.core.config import Settings
from app.core.errors import ApiError, ErrorCode
from app.core.security import hmac_hex

log = logging.getLogger("kalki.db")

_ROWS = 1_000


class DbUnavailable(RuntimeError):
    """A pool could not be opened or a query could not run. Always maps to 503."""


class Db(Protocol):
    """Minimal async query surface. Explicit SQL, bound parameters, no ORM."""

    async def fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...
    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None: ...
    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int: ...
    async def insert(self, sql: str, params: Sequence[Any] = ()) -> int: ...


class ControlPool:
    """`kalki_control` pool. Single logical owner: the gateway process."""

    def __init__(self, settings: Settings, *, factory: Any = None) -> None:
        self._settings = settings
        self._factory = factory
        self._pool: Any = None
        self._lock = asyncio.Lock()
        self.ready = False

    async def start(self) -> None:
        async with self._lock:
            if self._pool is not None:
                return
            s = self._settings
            if self._factory is not None:
                self._pool = await self._factory()
            else:
                import aiomysql  # noqa: PLC0415  (lazy: tests never touch a driver)

                self._pool = await aiomysql.create_pool(
                    host=s.db_host, port=s.db_port, user=s.db_user, password=s.db_password,
                    db=s.db_name, minsize=s.control_pool_min, maxsize=s.control_pool_max,
                    autocommit=False, pool_recycle=1800, connect_timeout=5, charset="utf8mb4",
                )
            self.ready = True

    async def stop(self) -> None:
        pool, self._pool = self._pool, None
        self.ready = False
        if pool is not None:
            _close = getattr(pool, "close", None)
            if _close is not None:
                _close()
                wait = getattr(pool, "wait_closed", None)
                if wait is not None:
                    await wait()

    async def acquire(self) -> "MySqlDb":
        if self._pool is None:
            await self.start()
        assert self._pool is not None
        return MySqlDb(self._pool.acquire())


# --------------------------------------------------------------------------------------
# tenant handles
# --------------------------------------------------------------------------------------

_B32 = "abcdefghijklmnopqrstuvwxyz0123456789"


def derive_org8(org_id: str) -> str:
    """8 lowercase alnum chars from the org uuid (CONTRACT §2).

    Deterministic and total: the same uuid always yields the same schema, so provisioning can
    be replayed. It is *not* reversible, and it is never taken from user input.
    """
    digest = hashlib.sha256(f"kalki-org|v1|{org_id}".encode("utf-8")).digest()
    out: list[str] = []
    for byte in digest:
        out.append(_B32[byte % len(_B32)])
        if len(out) == 8:
            break
    return "".join(out)


def is_org8(value: str) -> bool:
    return isinstance(value, str) and len(value) == 8 and all(c in _B32 for c in value)


def tenant_schema(org8: str) -> str:
    _assert_org8(org8)
    return f"kalki_t_{org8}"


def tenant_user(org8: str) -> str:
    _assert_org8(org8)
    return f"kt_{org8}"


def tenant_password(secret: str, org8: str) -> str:
    """Per-tenant password derived from one platform secret.

    The gateway can therefore (re)connect to any tenant without storing 200 tenant passwords,
    and the provisioner can `CREATE USER ... IDENTIFIED BY` the same value. Rotate the master
    and every tenant password changes together.
    """
    _assert_org8(org8)
    return hmac_hex(secret, f"kt|v1|{org8}")[:40]


def _assert_org8(org8: str) -> None:
    # Schema and user names cannot be bound as parameters. This regex is the only thing between
    # a request-supplied string and DDL/GRANT interpolation — it is checked on every path that
    # reaches tenant_password/tenant_schema, and tenancy.py only ever produces validated values.
    if not is_org8(org8):
        raise ApiError(400, ErrorCode.INVALID_BODY, "Tenant handle is not well-formed.")


@dataclass
class _PooledEntry:
    db: Any
    opened_at: float
    last_used: float
    in_use: int = 0


class TenantPoolRegistry:
    """LRU cache of per-org pools with an idle reaper.

    480 MB is the whole budget. An unbounded pool-per-org cache is how a control plane becomes
    an OOM kill at 30 tenants, so: hard cap, oldest evicted first, and a reaper for orgs that
    went quiet. `opened_keys` exists so the cross-tenant tests can assert *whether* a pool was
    opened, not just what came back from it.
    """

    def __init__(self, settings: Settings, *, opener: Any = None) -> None:
        self._settings = settings
        self._opener = opener
        self._entries: OrderedDict[str, _PooledEntry] = OrderedDict()
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task[None] | None = None
        self.opened_keys: list[str] = []
        self.evictions: int = 0
        self.last_error: str = ""

    @property
    def open_count(self) -> int:
        return len(self._entries)

    def holds(self, org8: str) -> bool:
        return org8 in self._entries

    async def start(self) -> None:
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_loop(), name="tenant-pool-reaper")

    async def stop(self) -> None:
        task, self._reaper = self._reaper, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        async with self._lock:
            for entry in list(self._entries.values()):
                await _dispose(entry.db)
            self._entries.clear()

    async def get(self, org8: str) -> Any:
        _assert_org8(org8)
        async with self._lock:
            entry = self._entries.get(org8)
            if entry is not None and getattr(entry.db, "closed", False):
                # The pool was closed under this entry (idle reaper, eviction race, or a
                # dead server during boot). Handing it out again wedges every later call
                # with "Cannot acquire connection after closing pool" until restart, so
                # drop the entry and fall through to a fresh open.
                self._entries.pop(org8, None)
                self.evictions += 1
                asyncio.create_task(_dispose(entry.db, org8))
                entry = None
            if entry is not None:
                entry.last_used = time.monotonic()
                self._entries.move_to_end(org8)
                return entry.db
            if len(self._entries) >= self._settings.tenant_pool_max:
                victim_key, victim = self._entries.popitem(last=False)
                self.evictions += 1
                asyncio.create_task(_dispose(victim.db, victim_key))
            try:
                db = await self._open(org8)
            except Exception as exc:
                # Never "fall back to control": a tenant we cannot open as kt_<org8> is a tenant
                # we must not read.
                self.last_error = type(exc).__name__
                log.warning("tenant pool open failed org=%s kind=%s", org8, type(exc).__name__)
                raise DbUnavailable(f"tenant pool {org8}") from exc
            now = time.monotonic()
            self._entries[org8] = _PooledEntry(db=db, opened_at=now, last_used=now)
            self.opened_keys.append(org8)
            return db

    async def _open(self, org8: str) -> Any:
        s = self._settings
        if self._opener is not None:
            return await self._opener(org8)
        import aiomysql  # noqa: PLC0415

        # `connect_timeout` is the only timeout aiomysql 0.2.0's `connect()` accepts. It has no
        # `read_timeout`/`write_timeout` parameters, and `create_pool` forwards unknown keywords
        # straight to `connect()`: passing them made every tenant pool fail with a TypeError, so
        # every tenant route answered 500 before a connection was ever attempted.
        pool = await aiomysql.create_pool(
            host=s.tenant_db_host, port=s.tenant_db_port, user=tenant_user(org8),
            password=tenant_password(s.tenant_db_secret, org8), db=tenant_schema(org8),
            minsize=1, maxsize=2, autocommit=False, pool_recycle=1200, connect_timeout=5,
            charset="utf8mb4",
        )
        return MySqlDbPool(pool)

    async def _reap_loop(self) -> None:
        idle = self._settings.tenant_pool_idle_s
        period = max(0.05, self._settings.tenant_reaper_s)
        while True:
            try:
                await asyncio.sleep(period)
                cutoff = time.monotonic() - idle
                async with self._lock:
                    for key in [k for k, v in self._entries.items() if v.last_used < cutoff and v.in_use == 0]:
                        entry = self._entries.pop(key)
                        self.evictions += 1
                        asyncio.create_task(_dispose(entry.db, key))
            except asyncio.CancelledError:
                raise
            except Exception:  # the reaper must outlive any single bad tick
                log.exception("tenant pool reaper tick failed")

    async def close_tenant(self, org8: str) -> None:
        """Used on suspend: drop the pool so a revoked tenant cannot be served from cache."""
        async with self._lock:
            entry = self._entries.pop(org8, None)
        if entry is not None:
            await _dispose(entry.db, org8)


async def _dispose(db: Any, key: str = "") -> None:
    try:
        closer = getattr(db, "aclose", None) or getattr(db, "close", None)
        if closer is not None:
            result = closer()
            if asyncio.iscoroutine(result):
                await result
    except Exception:
        log.warning("tenant pool close failed org=%s kind=%s", key, type(Exception).__name__)


class MySqlDbPool:
    """Adapts an aiomysql pool to the `Db` protocol by borrowing a connection per call."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @property
    def closed(self) -> bool:
        # aiomysql marks a closing pool instead of raising at close() time; acquire() is
        # where the RuntimeError surfaces, so the registry checks this before handing
        # the pool out again. Test doubles without the attribute read as open.
        return bool(getattr(self._pool, "_closing", False))

    async def fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            return await _fetch(conn, sql, params)

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        async with self._pool.acquire() as conn:
            rows = await _fetch(conn, sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        # Pools run autocommit=False: without this commit the write lives only
        # in this borrowed connection's transaction and is rolled back when
        # the connection is recycled ? tenant writes silently vanished
        # (taps/leads/settings) while the same-session read still saw them.
        async with self._pool.acquire() as conn:
            result = await _execute(conn, sql, params)
            await conn.commit()
            return result

    async def insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, tuple(params))
                await conn.commit()
                return int(cur.lastrowid)

    async def aclose(self) -> None:
        self._pool.close()
        await self._pool.wait_closed()


class MySqlDb:
    """One connection, explicit transaction. Used by the control pool."""

    def __init__(self, acquire: Any) -> None:
        self._acquire = acquire
        self._cm: Any = None
        self._conn: Any = None

    async def __aenter__(self) -> "MySqlDb":
        # aiomysql's pool.acquire() returns an async context manager, not a coroutine; its __aexit__
        # is what returns the connection to the pool (Connection has no release() of its own).
        acquire = self._acquire
        if hasattr(acquire, "__aenter__"):
            self._cm = acquire
            self._conn = await acquire.__aenter__()
        else:
            self._cm = None
            self._conn = await acquire()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        cm, self._cm = self._cm, None
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            if exc_type is None:
                await conn.commit()
            else:
                await conn.rollback()
        finally:
            if cm is not None:
                try:
                    await cm.__aexit__(exc_type, exc, tb)
                except Exception:
                    pass
            else:
                conn.release()

    async def fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self._ensure()
        assert self._conn is not None
        return await _fetch(self._conn, sql, params)

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = await self.fetch(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self._ensure()
        assert self._conn is not None
        return await _execute(self._conn, sql, params)

    async def insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        self._ensure()
        assert self._conn is not None
        async with self._conn.cursor(_dict_cursor()) as cur:
            await cur.execute(sql, tuple(params))
            return int(cur.lastrowid)

    async def rollback(self) -> None:
        if self._conn is not None:
            await self._conn.rollback()

    def _ensure(self) -> None:
        if self._conn is None:
            raise DbUnavailable("connection not acquired")


async def _fetch(conn: Any, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    async with conn.cursor(_dict_cursor()) as cur:
        await cur.execute(sql, tuple(params))
        rows: Iterable[dict[str, Any]] = await cur.fetchmany(_ROWS)
        return [dict(r) for r in rows]


async def _execute(conn: Any, sql: str, params: Sequence[Any]) -> int:
    async with conn.cursor(_dict_cursor()) as cur:
        await cur.execute(sql, tuple(params))
        return int(cur.rowcount)


_DICT_CURSOR: Any = None


def _dict_cursor() -> Any:
    """Resolved once: the driver import must stay out of module import for slim test envs."""
    global _DICT_CURSOR
    if _DICT_CURSOR is None:
        import aiomysql  # noqa: PLC0415

        _DICT_CURSOR = aiomysql.DictCursor
    return _DICT_CURSOR


@dataclass
class DbStats:
    control_ready: bool = False
    tenants: list[str] = field(default_factory=list)
    opened_total: int = 0
    evictions: int = 0


# ---- the time convention (one place, on purpose) ------------------------------------------
#
# Every timestamp column in `db/` is `DATETIME(3)` (default `CURRENT_TIMESTAMP(3)`, and
# `ON UPDATE CURRENT_TIMESTAMP(3)` where a row must record its own edit), and `core/db.py` pins
# every session to `time_zone = '+00:00'`. So the storage layer speaks *naive UTC datetimes* and
# nothing else.
#
# Binding `int(time.time())` to one of those columns is the bug this section exists to kill:
# MySQL reads the integer as a numeric date literal (`2026122021` -> not a date), which strict
# mode rejects with 1292 and non-strict mode stores as `0000-00-00` — a row that is neither
# wrong-looking nor usable. Either way the drift gate cannot see it, because the column name is
# correct.
#
# Epoch integers are a *wire* format (CONTRACT §2 keeps JSON timestamps in seconds since the
# epoch, which is what `schemas/*.py` validates with `ge=1_600_000_000`). The conversion therefore
# happens when a row is shaped for a response — `to_epoch()` / `to_ms()` — never on the way in.
#
# Use:
#   * `utcnow()` for a bind value, or
#   * omit the column and let `DEFAULT CURRENT_TIMESTAMP(3)` / `ON UPDATE` do it (preferred: the
#     database clock is the one the CHECK constraints compare against, e.g.
#     `chk_taps_expiry CHECK (expires_at <= staged_at + INTERVAL 15 MINUTE)`); and
#   * `to_epoch(row["created_at"])` at the boundary.


def utcnow() -> datetime:
    """Wall-clock now in UTC, truncated to milliseconds so it survives DATETIME(3) losslessly.

    Naive rather than aware on purpose: an aware bind value is rendered by the driver with its
    offset, and the session is already `+00:00`, so tzinfo buys nothing and costs a comparison
    against the CHECKs.
    """
    now = datetime.now(timezone.utc)
    return now.replace(tzinfo=None, microsecond=(now.microsecond // 1000) * 1000)


def epoch_to_dt(value: Any) -> datetime | None:
    """An epoch (s or ms) to a naive UTC datetime, or None. Never raises on junk."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not number or number != number:  # 0 / NaN
        return None
    if abs(number) > 1e11:  # a caller handed us milliseconds
        number /= 1000.0
    if not 0 < number < 253_402_300_800:  # year 9999
        return None
    return datetime.fromtimestamp(number, tz=timezone.utc).replace(tzinfo=None,
                                                                  microsecond=(int(number * 1000) % 1000) * 1000)


def to_epoch(value: Any) -> int:
    """Row value -> epoch *seconds* for the JSON wire. Absent/unparseable is 0, not None."""
    if value is None:
        return 0
    if isinstance(value, int) and not isinstance(value, bool):
        return value // 1000 if value > 1e11 else value
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return 0
        return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())
    return 0


def to_ms(value: Any) -> int:
    """Row value -> epoch *milliseconds*, for the SSE/live payloads that carry them."""
    return to_epoch(value) * 1000


def day_str(value: Any) -> str:
    """Row value -> `YYYY-MM-DD`. `daily_counters.counter_date` is a DATE and its PK member, so
    it is compared as a string day, never as an instant."""
    if isinstance(value, (datetime,)):
        return value.strftime("%Y-%m-%d")
    text = str(value or "")[:10]
    return text


def ip_bytes(value: Any) -> bytes | None:
    """Text IP -> packed 4/16-byte form for the `VARBINARY(16)` columns.

    The DDL stores an address as bytes so it fits the column and stays comparable; a text
    `'203.0.113.9'` bound into `VARBINARY(16)` is silently truncated to 16 bytes of ASCII, which
    is a log line that looks populated and is useless. Anything that is not a literal address
    (a proxied `X-Forwarded-For` blob, an empty header) becomes NULL rather than a lie.
    """
    text = str(value or "").strip().split(",")[0].strip().strip("[]")
    if not text:
        return None
    try:
        packed = ipaddress.ip_address(text)
    except ValueError:
        return None
    return packed.packed

