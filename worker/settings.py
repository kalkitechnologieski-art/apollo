"""Process configuration and the ARQ settings object.

Three jobs, in this order:

1. :class:`Env` — read every knob from the environment once, at boot, and *validate*
   it. The environment is hostile input like everything else on this box: a typo in
   ``KALKI_GATE_DROP`` must not quietly turn the consumer gate into a pass-through, so
   bounds and formats come from :mod:`collectors.validate` and a bad value raises with
   the variable's name — never its value.
2. :func:`build_runtime` — assemble the single :class:`worker.jobs.Runtime` object the
   whole job table reads from. Third-party clients are imported *inside* the builders
   that need them, so the module imports (and the tests run) on a machine with none of
   them installed, and a box missing a model file degrades instead of failing to boot.
3. The ARQ settings themselves: ``MAX_JOBS`` small (2-core box), generous per-job
   timeout but a hard ceiling, ``retry`` off for collection (the retry ladder lives in
   ``enrichment_jobs.next_retry_at`` — a queue-level retry would double-spend an org's
   daily platform cap) and an IST-anchored cron table.

Nothing in here dispatches a message. The cron table schedules *collection* and
*reconciliation* only; ``archive_monthly`` writes Parquet. The send window in
:mod:`worker.clock` is exported to the api through the control schema, and this worker
never reads it to decide whether to talk to a human.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import os
import threading
from collections.abc import Mapping as MappingABC
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from collectors import archive as archive_mod
from collectors import gate as gate_mod
from collectors import geocode as geocode_mod
from collectors import http as http_mod
from collectors import memory as memory_mod
from collectors import tier2 as tier2_mod
from collectors import validate
from worker import agents, clock, db, jobs, redis_keys, tenancy

# --------------------------------------------------------------------------- #
# the box, as the charter describes it (CONTRACT §7, agents.md RAM discipline)
# --------------------------------------------------------------------------- #

#: Host RAM the collection tier was sized against. Configurable because the same image
#: runs on the 6 GB VPS and on the second node, which is a different machine.
BOX_TOTAL_RAM_MB: int = 6144
#: Tier2's ceiling inside its own scope. Never raised above the floor: the scope is the
#: guarantee, so a bigger ceiling would just mean a bigger hole when it is sniped.
TIER2_SCOPE_MB: int = memory_mod.TIER2_MEMORY_MAX_MB
#: What must stay free *after* a Tier2 burst. lead-engine is the revenue engine and
#: keeps the benefit of the doubt, so the floor is not negotiable downward.
RAM_FLOOR_AFTER_BURST_MB: int = 1100
#: The worker container's own limit (CONTRACT §7). Kept here so the Dockerfile, the
#: compose healthcheck and this module cannot drift apart.
WORKER_CONTAINER_MEM: str = "260m"
#: Two cores means two busy collectors at once; a third just lengthens every queue.
WORKER_MAX_JOBS_DEFAULT: int = 2

#: A synchronous DBAPI call must never be able to outlive its usefulness. A control-plane
#: statement waiting on a metadata lock otherwise sits for MariaDB's ``lock_wait_timeout``
#: (24 h by default) and takes whoever shares the connection with it. Tenant connections get
#: only the connect bound: tenant work (dedupe sweep, archive count) may legitimately be
#: heavy and must not be aborted mid-flight.
CONTROL_CONNECT_TIMEOUT_S: int = 10
CONTROL_READ_TIMEOUT_S: int = 30
TENANT_CONNECT_TIMEOUT_S: int = 10

#: Every env var this process reads. A test asserts the list is exhaustive over the
#: ``KALKI_`` namespace, so a new knob cannot arrive without appearing here.
ENV_KEYS: tuple[str, ...] = (
    "KALKI_PROFILE",
    "KALKI_REDIS_URL",
    "KALKI_MARIADB_HOST",
    "KALKI_MARIADB_PORT",
    "KALKI_MARIADB_USER",
    "KALKI_MARIADB_PASSWORD",
    "KALKI_MARIADB_DATABASE",
    "KALKI_TENANT_DB_SECRET",
    "KALKI_TENANT_POOL_MAX",
    "KALKI_WORKER_MAX_JOBS",
    "KALKI_JOB_TIMEOUT_S",
    "KALKI_JOB_RESULT_TTL_S",
    "KALKI_TICK_JOBS",
    "KALKI_TICK_SECONDS",
    "KALKI_TICK_TIER2_BUDGET",
    "KALKI_HTTP_TIMEOUT_S",
    "KALKI_HTTP_MAX_ATTEMPTS",
    "KALKI_RESPECT_ROBOTS",
    "KALKI_TOOL_BIN_DIR",
    "KALKI_TIER2_ENABLED",
    "KALKI_TIER2_MEM_MAX_MB",
    "KALKI_TIER2_MEM_FLOOR_MB",
    "KALKI_BOX_TOTAL_RAM_MB",
    "KALKI_NODE_B_URL",
    "KALKI_NODE_B_TOKEN",
    "KALKI_CRAWL_SERVICE_URL",
    "KALKI_AUDIT_BASE_URL",
    "KALKI_AUDIT_TOKEN",
    "KALKI_GATE_ACCEPT",
    "KALKI_GATE_DROP",
    "KALKI_GATE_GREY_AUDIT_LIMIT",
    "KALKI_GATE_MODEL_PATH",
    "KALKI_GATE_VOCAB_PATH",
    "KALKI_PIN_DB_PATH",
    "KALKI_DUCK_ROOT",
    "KALKI_ARCHIVE_STAGING_ROOT",
    "KALKI_R2_BUCKET",
    "KALKI_R2_ENDPOINT",
    "KALKI_R2_ACCESS_KEY",
    "KALKI_R2_SECRET_KEY",
    "KALKI_R2_REGION",
    "KALKI_CONTACT_LOOKUP_ENABLED",
)

_SECRETS: frozenset[str] = frozenset(
    {
        "KALKI_MARIADB_PASSWORD",
        "KALKI_TENANT_DB_SECRET",
        "KALKI_NODE_B_TOKEN",
        "KALKI_AUDIT_TOKEN",
        "KALKI_R2_ACCESS_KEY",
        "KALKI_R2_SECRET_KEY",
        "KALKI_REDIS_URL",
    }
)


class ConfigError(RuntimeError):
    """Boot-time refusal. Carries the variable name, never its value."""


def _raw(key: str, default: str = "") -> str:
    value = _ENV_SNAPSHOT.get(key, "")
    if not value.strip():
        return default
    return value.strip()


def _text(key: str, default: str = "") -> str:
    """Free text with a length ceiling — a config value is still an input."""
    return validate.free_text(_raw(key, default), key, max_len=4096)


def _int(key: str, default: int, *, lo: int, hi: int) -> int:
    raw = _raw(key, "")
    if not raw:
        return default
    try:
        return validate.bounded_int(int(raw), lo=lo, hi=hi, field=key)
    except (ValueError, validate.UnsafeInput) as exc:
        raise ConfigError(f"{key} must be an integer between {lo} and {hi}") from exc


def _bool(key: str, default: bool) -> bool:
    raw = _raw(key, "").lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{key} must be true/false")


def _url(key: str, default: str = "", *, schemes: Sequence[str] = ("https", "http"), private: bool = False) -> str:
    """A config URL, shape-checked at boot.

    ``private=True`` is for the second node and the crawl farm: those endpoints take
    attested sessions and raw page text, so a literal public address is a
    misconfiguration and stops the boot. A *name* passes the syntactic gate here and is
    pinned to a resolved private address on every dispatch by
    :meth:`collectors.tier2.NodeBClient.assert_reachable_target` — boot never performs a
    lookup, so the worker starts identically whether DNS is up or not.
    """
    raw = _raw(key, default)
    if not raw:
        return ""
    lowered = raw.lower()
    if not lowered.startswith(tuple(f"{s}://" for s in schemes)):
        raise ConfigError(f"{key} must be one of {','.join(schemes)}")
    try:
        checked = validate.http_url(raw)
    except validate.UnsafeInput as exc:
        raise ConfigError(f"{key} is not a well formed URL") from exc
    if private:
        host = checked.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0]
        try:
            validate.private_host(host)
        except validate.UnsafeInput as exc:
            raise ConfigError(f"{key} must be a private address or an internal name") from exc
    return checked


@dataclass(frozen=True, slots=True)
class Env:
    """Every tunable, resolved and validated. Secrets are :class:`tenancy.Secret`."""

    profile: str = "production"
    redis_url: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    db_host: str = ""
    db_port: int = 3306
    db_user: str = ""
    db_password: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    db_name: str = "kalki_control"
    tenant_db_secret: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    tenant_pool_max: int = 2
    max_jobs: int = WORKER_MAX_JOBS_DEFAULT
    job_timeout_s: int = 300
    job_result_ttl_s: int = 600
    tick_jobs: int = 8
    tick_seconds: float = 90.0
    tick_tier2_budget: int = 1
    http_timeout_s: float = 12.0
    http_max_attempts: int = 3
    respect_robots: bool = True
    tool_bin_dir: str = ""
    tier2_enabled: bool = False
    tier2_mem_max_mb: int = TIER2_SCOPE_MB
    tier2_mem_floor_mb: int = TIER2_SCOPE_MB
    box_total_ram_mb: int = BOX_TOTAL_RAM_MB
    node_b_url: str = ""
    node_b_token: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    crawl_service_url: str = ""
    audit_base_url: str = ""
    audit_token: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    gate_accept: int = 80
    gate_drop: int = 55
    grey_audit_limit: int = 40
    gate_model_path: str = ""
    gate_vocab_path: str = ""
    pin_db_path: str = ""
    duck_root: str = "/var/lib/kalki/duck"
    archive_staging_root: str = "/var/lib/kalki/archive-staging"
    r2_bucket: str = ""
    r2_endpoint: str = ""
    r2_access_key: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    r2_secret_key: tenancy.Secret = field(default_factory=lambda: tenancy.Secret("unset", ""))
    r2_region: str = "auto"
    contact_lookup_enabled: bool = False

    # -- construction ------------------------------------------------------ #

    @classmethod
    def from_env(cls, source: Mapping[str, str] | None = None) -> "Env":
        """Read ``os.environ`` (or the given mapping) into a validated snapshot."""
        global _ENV_SNAPSHOT
        if source is not None:
            _ENV_SNAPSHOT = source
        g = _raw
        i = _int
        b = _bool
        u = _url
        try:
            env = cls(
                profile=g("KALKI_PROFILE", "production"),
                redis_url=tenancy.Secret("redis", g("KALKI_REDIS_URL")),
                db_host=g("KALKI_MARIADB_HOST", "127.0.0.1"),
                db_port=i("KALKI_MARIADB_PORT", 3306, lo=1, hi=65535),
                db_user=g("KALKI_MARIADB_USER", "kalki_control"),
                db_password=tenancy.Secret("control_db", g("KALKI_MARIADB_PASSWORD")),
                db_name=g("KALKI_MARIADB_DATABASE", "kalki_control"),
                tenant_db_secret=tenancy.Secret("tenant_db", g("KALKI_TENANT_DB_SECRET")),
                tenant_pool_max=i("KALKI_TENANT_POOL_MAX", 2, lo=1, hi=8),
                max_jobs=i("KALKI_WORKER_MAX_JOBS", WORKER_MAX_JOBS_DEFAULT, lo=1, hi=4),
                job_timeout_s=i("KALKI_JOB_TIMEOUT_S", 300, lo=30, hi=1800),
                job_result_ttl_s=i("KALKI_JOB_RESULT_TTL_S", 600, lo=0, hi=86400),
                tick_jobs=i("KALKI_TICK_JOBS", 8, lo=1, hi=64),
                tick_seconds=float(i("KALKI_TICK_SECONDS", 90, lo=5, hi=600)),
                tick_tier2_budget=i("KALKI_TICK_TIER2_BUDGET", 1, lo=0, hi=4),
                http_timeout_s=float(i("KALKI_HTTP_TIMEOUT_S", 12, lo=1, hi=60)),
                http_max_attempts=i("KALKI_HTTP_MAX_ATTEMPTS", 3, lo=1, hi=5),
                respect_robots=b("KALKI_RESPECT_ROBOTS", True),
                tool_bin_dir=g("KALKI_TOOL_BIN_DIR"),
                tier2_enabled=b("KALKI_TIER2_ENABLED", False),
                tier2_mem_max_mb=i("KALKI_TIER2_MEM_MAX_MB", TIER2_SCOPE_MB, lo=256, hi=4096),
                tier2_mem_floor_mb=i("KALKI_TIER2_MEM_FLOOR_MB", TIER2_SCOPE_MB, lo=256, hi=4096),
                box_total_ram_mb=i("KALKI_BOX_TOTAL_RAM_MB", BOX_TOTAL_RAM_MB, lo=1024, hi=262144),
                node_b_url=u("KALKI_NODE_B_URL", private=True),
                node_b_token=tenancy.Secret("node_b", g("KALKI_NODE_B_TOKEN")),
                crawl_service_url=u("KALKI_CRAWL_SERVICE_URL", private=True),
                audit_base_url=u("KALKI_AUDIT_BASE_URL", private=True),
                audit_token=tenancy.Secret("audit_lane", g("KALKI_AUDIT_TOKEN")),
                gate_accept=i("KALKI_GATE_ACCEPT", 80, lo=56, hi=100),
                gate_drop=i("KALKI_GATE_DROP", 55, lo=0, hi=79),
                grey_audit_limit=i("KALKI_GATE_GREY_AUDIT_LIMIT", 40, lo=0, hi=400),
                gate_model_path=g("KALKI_GATE_MODEL_PATH"),
                gate_vocab_path=g("KALKI_GATE_VOCAB_PATH"),
                pin_db_path=g("KALKI_PIN_DB_PATH", geocode_mod.DEFAULT_PIN_DB),
                duck_root=g("KALKI_DUCK_ROOT", "/var/lib/kalki/duck"),
                archive_staging_root=g("KALKI_ARCHIVE_STAGING_ROOT", "/var/lib/kalki/archive-staging"),
                r2_bucket=g("KALKI_R2_BUCKET"),
                r2_endpoint=u("KALKI_R2_ENDPOINT"),  # object storage is public by design
                r2_access_key=tenancy.Secret("object_store_access", g("KALKI_R2_ACCESS_KEY")),
                r2_secret_key=tenancy.Secret("object_store_secret", g("KALKI_R2_SECRET_KEY")),
                r2_region=g("KALKI_R2_REGION", "auto"),
                contact_lookup_enabled=b("KALKI_CONTACT_LOOKUP_ENABLED", False),
            )
        finally:
            _ENV_SNAPSHOT = os.environ
        if env.gate_drop >= env.gate_accept:
            # The grey band must exist, or "audited rather than guessed" is a lie.
            raise ConfigError("KALKI_GATE_DROP must be strictly below KALKI_GATE_ACCEPT")
        if env.tier2_enabled and env.tier2_mem_max_mb + RAM_FLOOR_AFTER_BURST_MB > env.box_total_ram_mb:
            raise ConfigError(
                "KALKI_TIER2_MEM_MAX_MB leaves less than the reserved floor on this box"
            )
        return env

    # -- derived views ------------------------------------------------------ #

    def _secret_fields(self) -> tuple[tenancy.Secret, ...]:
        return (
            self.redis_url,
            self.db_password,
            self.tenant_db_secret,
            self.node_b_token,
            self.audit_token,
            self.r2_access_key,
            self.r2_secret_key,
        )

    def is_production(self) -> bool:
        return self.profile not in {"dev", "test", "local"}

    def budget(self) -> tenancy.TickBudget:
        return tenancy.TickBudget(
            jobs=self.tick_jobs, seconds=self.tick_seconds, tier2_bursts=self.tick_tier2_budget
        )

    def thresholds(self) -> gate_mod.GateThresholds:
        return gate_mod.GateThresholds(accept=self.gate_accept, drop=self.gate_drop)

    def summary(self) -> dict[str, Any]:
        """Safe description for logs and the health endpoint: fingerprints only."""
        return {
            "profile": self.profile,
            "redis": _dsn_shape(self.redis_url.expose()),
            "control_db": {"host": self.db_host, "port": self.db_port, "user": self.db_user, "db": self.db_name},
            "max_jobs": self.max_jobs,
            "job_timeout_s": self.job_timeout_s,
            "gate": {"accept": self.gate_accept, "drop": self.gate_drop, "grey_limit": self.grey_audit_limit},
            "tiers": {
                "tier0": True,
                "tier1": True,
                "tier2": "opt-in" if self.tier2_enabled else "off",
                "tier3": "configured" if self.crawl_service_url else "off",
            },
            "tier2_mem_max_mb": self.tier2_mem_max_mb,
            "tier2_mem_floor_mb": self.tier2_mem_floor_mb,
            "box_total_ram_mb": self.box_total_ram_mb,
            "node_b": _dsn_shape(self.node_b_url),
            "audit_lane": _dsn_shape(self.audit_base_url),
            "pin_db": self.pin_db_path,
            "archive": {"duck_root": self.duck_root, "bucket": self.r2_bucket or "unset"},
            "respect_robots": self.respect_robots,
            "contact_lookup": "opt-in" if self.contact_lookup_enabled else "off",
            # Fingerprints only, from the Secret objects themselves — a boot log that
            # shows a secret changed length is a boot log that helpfully narrows a guess.
            "secrets": {s.provider: s.fingerprint() for s in self._secret_fields()},
        }


#: Snapshot used by ``_raw`` while :meth:`Env.from_env` reads a supplied mapping.
_ENV_SNAPSHOT: Mapping[str, str] = os.environ


def _dsn_shape(value: str) -> str:
    """``scheme://host`` and nothing else — no userinfo, no query, no path."""
    if not value:
        return "unset"
    scheme, _, rest = value.partition("://")
    host, _, _ = (rest or scheme).partition("/")
    if "@" in host:  # credentials never leave the process
        host = host.rsplit("@", 1)[1]
    return f"{scheme}://{host.split(':')[0]}"


# --------------------------------------------------------------------------- #
# builders — third-party imports live inside, so this module always imports
# --------------------------------------------------------------------------- #


def build_gate(env: Env, *, rival_patterns: Iterable[str] = (), auditor: Any = None) -> gate_mod.ConsumerGate:
    """The gate, with the thresholds from config and the model from disk if present."""
    model: Any = None
    if env.gate_model_path:
        candidate = gate_mod.OnnxEntityModel(env.gate_model_path, env.gate_vocab_path)
        if candidate.load():
            model = candidate
    audit = auditor
    if audit is None and env.audit_base_url:
        audit = gate_mod.HttpAuditor(env.audit_base_url, transport=_audit_transport(env))
    return gate_mod.ConsumerGate(
        thresholds=env.thresholds(),
        model=model,
        blacklist=gate_mod.compile_blacklist(rival_patterns),
        auditor=audit,
        grey_audit_limit=env.grey_audit_limit,
    )


def _audit_transport(env: Env) -> Callable[..., tuple[int, str]]:
    """A POST to the in-stack audit lane, with the bearer token kept out of logs."""

    def send(url: str, body: str, timeout_s: float) -> tuple[int, str]:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST")
        req.add_header("content-type", "application/json")
        token = env.audit_token.expose()
        if token:
            req.add_header("authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - fixed internal origin
                return int(resp.status), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return int(exc.code), ""
        except Exception:  # OSError, timeout, TLS — the gate treats all as unavailable
            return 0, ""

    return send


def build_runner(env: Env, *, spawn: Any = None, meminfo_path: str = "/proc/meminfo") -> memory_mod.ToolRunner:
    """The one subprocess choke point, sized to this box.

    ``mem_floor_mb`` is what Tier2 refuses to start under; it is set from the *same*
    number the scope uses, so the refusal and the ceiling cannot drift apart and leave
    a window where a burst is both allowed and unbounded.
    """
    path = env.tool_bin_dir
    environ = dict(os.environ)
    if path:
        environ["PATH"] = f"{path}{os.pathsep}{environ.get('PATH', '')}"
    return memory_mod.ToolRunner(
        mem_floor_mb=env.tier2_mem_floor_mb,
        mem_max_tier2_mb=env.tier2_mem_max_mb,
        meminfo_path=meminfo_path,
        spawn=spawn,
        env=environ,
    )


def build_redis(url: str) -> Any:
    """A sync Redis client. Raises :class:`ConfigError` rather than silently disabling
    the throttle — without Redis, caps, slots and dedupe all stop existing."""
    if not url:
        raise ConfigError("KALKI_REDIS_URL is required: the throttle is the Redis keyspace")
    try:
        import redis  # noqa: PLC0415 - optional at import time, required at boot
    except ImportError as exc:  # pragma: no cover - depends on the image
        raise ConfigError("the redis client package is not installed in this image") from exc
    return redis.Redis.from_url(url, decode_responses=True)


def build_control_conn(env: Env, *, connector: Callable[..., Any] | None = None) -> db.Conn:
    """Control-schema connection. DML only, as CONTRACT requires for the worker.

    Returns a :class:`ThreadLocalConn`: callers keep seeing one ``db.Conn``, but each
    thread gets its own driver connection, because the driver is not thread-safe.
    """
    if connector is None:
        connector = _mariadb_connector()
    kwargs: dict[str, Any] = {
        "host": env.db_host,
        "port": env.db_port,
        "user": env.db_user,
        "password": env.db_password.expose(),
        "database": env.db_name,
        "autocommit": True,
    }

    def factory() -> db.Conn:
        try:
            raw = connector(
                **kwargs,
                connect_timeout=CONTROL_CONNECT_TIMEOUT_S,
                read_timeout=CONTROL_READ_TIMEOUT_S,
                write_timeout=CONTROL_READ_TIMEOUT_S,
            )
        except TypeError:  # pragma: no cover - driver signature differences
            try:
                raw = connector(**kwargs)
            except TypeError:
                raw = connector(
                    host=kwargs["host"], user=kwargs["user"], password=kwargs["password"], db=kwargs["database"]
                )
        return _DictConn(raw)

    return ThreadLocalConn(factory)


def _mariadb_connector() -> Callable[..., Any]:
    for name in ("mariadb", "MySQLdb", "pymysql"):  # any driver the image carries
        try:
            module = __import__(name)
        except ImportError:
            continue
        return getattr(module, "connect")
    raise ConfigError("no MariaDB driver is installed in this image")


class _DictConn:
    """Adapts a DBAPI connection to the ``query/execute/begin/commit/rollback`` shape."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self._cursor: Any = None

    def _cur(self) -> Any:
        if self._cursor is None:
            self._cursor = self._raw.cursor()
        return self._cursor

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cur = self._cur()
        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []
        if rows and not isinstance(rows[0], MappingABC):
            names = [d[0] for d in (cur.description or [])]
            return [dict(zip(names, r)) for r in rows]
        return [dict(r) for r in rows]

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        cur = self._cur()
        cur.execute(sql, tuple(params))
        return int(getattr(cur, "rowcount", 0) or 0)

    def begin(self) -> None:
        self.commit()
        getattr(self._raw, "start_transaction", lambda: None)()

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        if self._cursor is not None:
            try:
                self._cursor.close()
            finally:
                self._cursor = None
        self._raw.close()


class ThreadLocalConn:
    """A ``db.Conn`` that gives every thread its own DBAPI connection.

    The control connection used to be one object shared by the event loop and every
    ``asyncio.to_thread`` job. The MariaDB connector is not thread-safe: concurrent use of
    one connection deadlocks at C level, and a deadlock inside the interpreter's GIL state
    freezes *every* thread -- no job timeout and no ``asyncio.wait_for`` can run, because
    there is no event loop left to run them. (Observed in production 2026-12-23: all three
    worker threads parked on the GIL futex inside ``_PyRuntime``.)

    One connection per thread removes the sharing by construction instead of serialising
    it behind a lock that a stuck query could hold forever. Transactions also become what
    they always should have been: ``begin``/``commit``/``rollback`` belong to the thread
    that issued them.
    """

    def __init__(self, factory: Callable[[], db.Conn]) -> None:
        self._factory = factory
        self._local = threading.local()
        self._all: list[db.Conn] = []
        self._lock = threading.Lock()

    def _conn(self) -> db.Conn:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            raw = getattr(conn, "_raw", None)
            if raw is not None and hasattr(raw, "ping"):
                try:
                    raw.ping()
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                    self._local.conn = None
        if conn is None:
            conn = self._factory()
            self._local.conn = conn
            with self._lock:
                self._all.append(conn)
        return conn

    def _reset_thread_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        try:
            return self._conn().query(sql, params)
        except Exception as exc:
            if "gone away" in str(exc).lower() or "lost connection" in str(exc).lower():
                self._reset_thread_conn()
                return self._conn().query(sql, params)
            raise

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        try:
            return self._conn().execute(sql, params)
        except Exception as exc:
            if "gone away" in str(exc).lower() or "lost connection" in str(exc).lower():
                self._reset_thread_conn()
                return self._conn().execute(sql, params)
            raise

    def begin(self) -> None:
        self._conn().begin()

    def commit(self) -> None:
        self._conn().commit()

    def rollback(self) -> None:
        self._conn().rollback()

    def close(self) -> None:
        """Close every connection handed out so far. Best effort: shutdown must finish."""
        with self._lock:
            conns, self._all = self._all, []
        for conn in conns:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - a connection that cannot close is already gone
                pass


class SimplePool:
    """A pool of one connection per tenant, per worker process.

    ``max_size`` above one is possible but pointless here: ``MAX_JOBS`` is 2 and a
    tenant's statements are short. One handle keeps the connection count — and the
    memory of each — predictable, which is the whole discipline on this box.
    """

    def __init__(self, factory: Callable[[], db.Conn], *, max_size: int = 1) -> None:
        self._factory = factory
        self._max = validate.bounded_int(max_size, lo=1, hi=8, field="pool_max")
        self._idle: list[db.Conn] = []
        self._live = 0

    def acquire(self) -> db.Conn:
        if self._idle:
            return self._idle.pop()
        if self._live >= self._max:
            raise ConfigError("tenant pool exhausted: release before acquiring")
        conn = self._factory()
        self._live += 1
        return conn

    def release(self, conn: db.Conn) -> None:
        if len(self._idle) < self._max:
            self._idle.append(conn)
        else:  # pragma: no cover - only reachable with a caller that leaks
            closer = getattr(conn, "close", None)
            if callable(closer):
                closer()

    def close(self) -> None:
        while self._idle:
            conn = self._idle.pop()
            closer = getattr(conn, "close", None)
            if callable(closer):
                closer()


def build_pool_factory(
    env: Env, *, connector: Callable[..., Any] | None = None, secret_for: Callable[[str], str] | None = None
) -> Callable[[str], db.Pool]:
    """``org8 -> Pool``, each pool opening as ``kt_<org8>``.

    The tenant's own credential is used, so a bug in this process cannot reach another
    org's schema even with a hand-written statement: the server would refuse it.
    """
    driver = connector or _mariadb_connector()
    cache: dict[str, SimplePool] = {}

    if secret_for is None and len(env.tenant_db_secret.expose()) < 16:
        raise ConfigError(
            "KALKI_TENANT_DB_SECRET is required: every tenant password is derived from it, "
            "and an empty one cannot open kt_<org8>"
        )

    def factory(org8: str) -> SimplePool:
        org = validate.org8(org8)
        pooled = cache.get(org)
        if pooled is not None:
            return pooled
        # Derived, never supplied: the installer creates kt_<org8> with the HMAC of
        # KALKI_TENANT_DB_SECRET, so a static password here cannot authenticate against any tenant
        # schema, and the failure arrives as errno 1045 on the first job rather than at boot.
        password = secret_for(org) if secret_for else db.tenant_password(env.tenant_db_secret.expose(), org)

        def open_conn() -> db.Conn:
            kwargs: dict[str, Any] = {
                "host": env.db_host,
                "port": env.db_port,
                "user": db.tenant_user(org),
                "password": password,
                "database": db.tenant_schema(org),
                "autocommit": False,
            }
            try:
                raw = driver(**kwargs, connect_timeout=TENANT_CONNECT_TIMEOUT_S)
            except TypeError:  # pragma: no cover - driver signature differences
                raw = driver(**kwargs)
            return _DictConn(raw)

        pooled = SimplePool(open_conn, max_size=env.tenant_pool_max)
        cache[org] = pooled
        return pooled

    factory.cache = cache  # type: ignore[attr-defined] - on_shutdown closes them
    return factory


def build_object_store(env: Env) -> Any:
    """An S3-compatible client for the archive bucket, or ``None`` when unconfigured."""
    if not (env.r2_bucket and env.r2_endpoint):
        return None
    try:
        import boto3  # noqa: PLC0415
        from botocore.config import Config as _BotoConfig  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on the image
        raise ConfigError("no object-store client is installed in this image") from exc
    return boto3.client(
        "s3",
        endpoint_url=env.r2_endpoint,
        aws_access_key_id=env.r2_access_key.expose(),
        aws_secret_access_key=env.r2_secret_key.expose(),
        region_name=env.r2_region,
        config=_BotoConfig(retries={"max_attempts": 2, "mode": "standard"}, signature_version="s3v4"),
    )


def build_runtime(
    env: Env | None = None,
    *,
    redis_client: Any = None,
    control: db.Conn | None = None,
    pool_for: Callable[[str], db.Pool] | None = None,
    gate: gate_mod.ConsumerGate | None = None,
    runner: memory_mod.ToolRunner | None = None,
    transport: Callable[..., http_mod.HttpResponse] | None = None,
    node_b: Any = None,
    decrypt: Callable[[str, str], str] | None = None,
    object_store: Any = None,
    duck_connect: Any = None,
    rival_patterns: Iterable[str] = (),
) -> jobs.Runtime:
    """Wire everything the jobs read. Every argument is injectable; the defaults are the
    real clients, so production passes nothing and tests pass everything."""
    resolved = env or Env.from_env()

    if redis_client is None:
        redis_client = build_redis(resolved.redis_url.expose())

    def keyspace_for(org8: str, settings: Mapping[str, Any]) -> redis_keys.Keyspace:
        return redis_keys.Keyspace(redis_client).with_settings(settings)

    def http_for(keyspace: redis_keys.Keyspace, settings: Mapping[str, Any]) -> http_mod.Client:
        return http_mod.Client(
            limiter=keyspace,
            transport=transport,
            timeout_s=float(settings.get("http_timeout_s", resolved.http_timeout_s)),
            max_attempts=int(settings.get("http_max_attempts", resolved.http_max_attempts)),
            respect_robots=bool(settings.get("respect_robots", resolved.respect_robots)),
        )

    pin_index = geocode_mod.PinIndex(resolved.pin_db_path)
    # A truncated or absent index is a config gap, not a crash: hop 5 reports
    # "no coordinates" and the provenance row records that it degraded.
    pin_index.open()

    runtime = jobs.Runtime(
        control=control if control is not None else build_control_conn(resolved),
        pool_for=pool_for or build_pool_factory(resolved),
        keyspace=keyspace_for,
        gate=gate or build_gate(resolved, rival_patterns=rival_patterns),
        runner=runner or build_runner(resolved),
        http_for=http_for,
        pin_index=pin_index,
        node_b=node_b
        if node_b is not None
        else tier2_mod.NodeBClient(resolved.node_b_url, transport=_node_b_transport(resolved)),
        credentials=tenancy.CredentialResolver(control, decrypt=decrypt) if control is not None else None,
        archiver=archive_mod.DuckArchiver(root=resolved.duck_root, staging_root=resolved.archive_staging_root, connect=duck_connect),
        uploader=archive_mod.R2Uploader(bucket=resolved.r2_bucket, client=object_store if object_store is not None else build_object_store(resolved)),
        budget=resolved.budget(),
    )
    return runtime


def _node_b_transport(env: Env) -> Callable[..., tuple[int, str]]:
    """HTTPS POST to the second node with its token, over the private link only."""

    def send(url: str, body: str, timeout_s: float) -> tuple[int, str]:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST")
        req.add_header("content-type", "application/json")
        token = env.node_b_token.expose()
        if token:
            req.add_header("authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - host pre-validated
                return int(resp.status), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return int(exc.code), ""
        except Exception:
            return 0, ""

    return send


# --------------------------------------------------------------------------- #
# cron, expressed as data
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class CronSpec:
    """One scheduled tick. Times are IST wall-clock; the box has no DST to trip over."""

    job: str
    minute: int | Sequence[int] = 0
    hour: int | Sequence[int] | None = None
    day_of_month: int | Sequence[int] | None = None
    run_on_startup: bool = False
    why: str = ""


#: Deliberately staggered. Two cores and a swap that is already full means no two heavy
#: ticks may share a minute, and nothing scheduled here may talk to a person.
CRON_SPECS: tuple[CronSpec, ...] = (
    CronSpec("fanout:poll_signals", minute=list(range(4, 60, 15)), why="signal polling every 15 min, offset from the enrich fanout"),
    CronSpec("fanout:enrich_bulk", minute=list(range(11, 60, 10)), why="claim queue drained every 10 min"),
    CronSpec("fanout:canary_probe", minute=list(range(0, 60, 5)), why="liveness of each tier every 5 min"),
    CronSpec("fanout:verify_leads", minute=40, why="hourly re-verification of recently moved leads"),
    CronSpec("fanout:discover", minute=10, hour=(4, 13), why="two discovery rounds a day, off-peak"),
    CronSpec("fanout:gate_batch", minute=20, hour=3, why="nightly re-gate of held/grey rows"),
    CronSpec("fanout:crm_sync_reconcile", minute=35, hour=5, why="mirror reconciliation, never a dispatch"),
    CronSpec("fanout:dedupe_nightly", minute=30, hour=2, why="nightly DuckDB dedupe pass"),
    CronSpec("fanout:archive_monthly", minute=15, hour=1, day_of_month=1, why="monthly ZSTD Parquet partition write"),
    # -- autonomous agents (worker/agents.py) ---------------------------------
    # One entry per *scheduled* agent; the event-triggered ones (detective,
    # strategist, concierge) are JOB_FUNCTIONS only. Guardian takes even minutes
    # every 10, sentinel every odd minute (continuous), and scout rides :52 every
    # six hours -- off the :5 canary grid and off every other fan-out minute.
    CronSpec("agents:guardian", minute=list(range(8, 60, 10)), why="GUARDIAN-AGENT ops watchdog every 10 min"),
    CronSpec("agents:sentinel", minute=list(range(1, 60, 2)), why="SENTINEL-AGENT continuous signal judge every 2 min"),
    CronSpec("agents:scout", minute=52, hour=(0, 6, 12, 18), why="SCOUT-AGENT competitor discovery every 6 h"),
)

IST_TZ = _dt.timezone(_dt.timedelta(hours=5, minutes=30), "IST")

#: How long the loop waits on its own sync side calls. A timeout is a failed tick, not a
#: frozen loop: the thread behind it cannot be killed, but it no longer holds ARQ.
OFF_LOOP_TIMEOUT_S: float = 30.0
#: The beat is a single SET on local Redis; if that cannot answer in seconds, the loop
#: must not wait for it.
BEAT_TIMEOUT_S: float = 5.0


async def _off_loop(fn: Callable[..., Any], /, *args: Any, timeout: float) -> Any:
    """Run one synchronous call in a worker thread, bounded.

    The event loop must never execute the sync DB/Redis client itself. ``asyncio.wait_for``
    cannot cancel a synchronous call -- it only regains control when the call yields -- so
    a blocking call on the loop freezes every coroutine, including the one that would have
    timed it out. Off the loop, the timeout is real and the tick always comes back.
    """
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout)


def fanout(name: str) -> Callable[..., Any]:
    """Wrap a per-org job so the scheduler can address *all* orgs fairly.

    Fairness is tenancy's, not this function's: the orgs are rotated on a Redis cursor
    so a tick that runs out of budget mid-list does not starve the tail forever.
    """
    fn = _JOB_BY_NAME.get(name)
    if fn is None:
        raise ConfigError(f"unknown job '{name}' in cron table")

    async def _tick(ctx: Mapping[str, Any], *, org8: str | None = None, limit: int = 0) -> dict[str, Any]:
        rt = ctx.get("rt") if isinstance(ctx, MappingABC) else None
        if rt is None:  # pragma: no cover - arq always gives us a ctx dict
            return {"ran": name, "orgs": 0, "error": "no_runtime"}
        if getattr(fn, "global_tick", False):
            # One run per tick, not one per org: a watchdog repeated for N tenants is
            # N times the reads for the same answer. Bounded like every per-org call,
            # so a stuck dependency still cannot hold the ARQ slot forever.
            try:
                payload = await asyncio.wait_for(fn(ctx), timeout=float(rt.budget.seconds))
            except TimeoutError:
                payload = {"error": "timeout"}
            except Exception as exc:  # noqa: BLE001 - a dead agent must not stall the scheduler
                payload = {"error": type(exc).__name__}
            await _off_loop(redis_keys.beat, rt.keyspace(_CONTROL_ORG_KEY, {}).redis, timeout=BEAT_TIMEOUT_S)
            return {"ran": name, "orgs": 1, "results": [payload]}
        orgs: tuple[str, ...] = (
            (validate.org8(org8),)
            if org8
            else await _off_loop(tenancy.active_orgs, rt.control, timeout=OFF_LOOP_TIMEOUT_S)
        )
        cursor = await _off_loop(
            tenancy.read_cursor, rt.keyspace(_CONTROL_ORG_KEY, {}), timeout=OFF_LOOP_TIMEOUT_S
        )
        ordered = tenancy.rotate(orgs, cursor)
        results: list[dict[str, Any]] = []
        started = rt.clock_fn()
        for org in ordered:
            if rt.clock_fn() - started > rt.budget.seconds:
                break
            call = fn(ctx, org) if name != "enrich_bulk" else fn(ctx, org, limit or db.CLAIM_BATCH)
            # A hung crawl must never hold both ARQ slots forever: bound every
            # per-org call by what is left of this tick's budget, so the
            # scheduler always comes back and the beat stays meaningful.
            remaining = max(5.0, float(rt.budget.seconds) - (rt.clock_fn() - started))
            try:
                payload = await asyncio.wait_for(call, timeout=min(remaining, float(rt.budget.seconds)))
            except TimeoutError:
                payload = {"org8": org, "error": "timeout"}
            except Exception as exc:  # a dead org must not stall the fan-out
                payload = {"org8": org, "error": type(exc).__name__}
            results.append(payload if isinstance(payload, dict) else {"org8": org, "result": str(payload)})
        await _off_loop(
            tenancy.write_cursor,
            rt.keyspace(_CONTROL_ORG_KEY, {}),
            tenancy.next_cursor(cursor, len(results), len(orgs)),
            timeout=OFF_LOOP_TIMEOUT_S,
        )
        # The beat is written last, after the pass did real work, so a loop that raises on every org
        # still goes stale: the container is up and nothing is being collected, which is the state the
        # healthcheck exists to catch. Wall clock, not rt.clock_fn — that one is monotonic and the
        # process comparing it is the healthcheck, a different process with a different baseline.
        await _off_loop(redis_keys.beat, rt.keyspace(_CONTROL_ORG_KEY, {}).redis, timeout=BEAT_TIMEOUT_S)
        return {"ran": name, "orgs": len(results), "results": results}

    _tick.__name__ = f"fanout_{name}"
    _tick.__qualname__ = f"fanout_{name}"
    return _tick


_CONTROL_ORG_KEY = "kalki000"

_JOB_BY_NAME: dict[str, Callable[..., Any]] = {
    "discover": jobs.discover,
    "poll_signals": jobs.poll_signals,
    "enrich_one": jobs.enrich_one,
    "enrich_bulk": jobs.enrich_bulk,
    "verify_leads": jobs.verify_leads,
    "gate_batch": jobs.gate_batch,
    "crm_sync_reconcile": jobs.crm_sync_reconcile,
    "archive_monthly": jobs.archive_monthly,
    "dedupe_nightly": jobs.dedupe_nightly,
    "canary_probe": jobs.canary_probe,
    # agents (worker/agents.py) -- cron names and event names in one registry
    "scout": agents.scout,
    "sentinel": agents.sentinel,
    "detective": agents.detective,
    "strategist": agents.strategist,
    "concierge": agents.concierge,
    "guardian": agents.guardian,
}


def build_cron_jobs(env: Env) -> list[Any]:
    """Translate :data:`CRON_SPECS` into ``arq.cron`` entries (empty without arq)."""
    try:
        from arq import cron  # noqa: PLC0415
    except ImportError:  # pragma: no cover - arq ships in the image, not on this box
        return []
    out: list[Any] = []
    for spec in CRON_SPECS:
        job_name = spec.job.split(":", 1)[1]
        kwargs: dict[str, Any] = {
            "name": f"fanout_{job_name}",
            "minute": spec.minute,
            "run_at_startup": spec.run_on_startup,
        }
        if spec.hour is not None:
            kwargs["hour"] = spec.hour
        if spec.day_of_month is not None:
            kwargs["day"] = spec.day_of_month
        out.append(cron(fanout(job_name), **kwargs))
    return out


# --------------------------------------------------------------------------- #
# ARQ hooks and the settings object
# --------------------------------------------------------------------------- #


FANOUT_JOBS: list[Any] = [fanout(s.job.split(":", 1)[1]) for s in CRON_SPECS]

JOB_FUNCTIONS: list[Any] = [*jobs.JOB_FUNCTIONS, *FANOUT_JOBS, *agents.EVENT_AGENT_FUNCTIONS]


async def on_startup(ctx: Mapping[str, Any], *, factory: Callable[[Env], jobs.Runtime] | None = None) -> jobs.Runtime:
    env = Env.from_env()
    # Building the runtime opens DB handles, loads the model and reads the pin index:
    # sync work that must not run on the loop, same rule as every job path.
    builder = factory or build_runtime
    runtime = await asyncio.to_thread(builder, env)
    ctx["rt"] = runtime
    ctx["env"] = env
    ctx["boot"] = {
        "env": env.summary(),
        "tier2": await asyncio.to_thread(_tier2_boot_state, env, runtime),
    }
    # First beat at startup so the healthcheck can treat "never" as "this consumer did not start"
    # rather than as "still warming up", which would otherwise need a start_period guess.
    await asyncio.to_thread(redis_keys.beat, runtime.keyspace(_CONTROL_ORG_KEY, {}).redis)
    return runtime


def _tier2_boot_state(env: Env, runtime: jobs.Runtime) -> dict[str, Any]:
    """What Tier2 will do today, in the log, before anyone has to guess."""
    runner = runtime.runner
    available = runner.available("attest")
    mem = runner.available_memory_mb()
    return {
        "host_switch": bool(env.tier2_enabled),
        "scope_mechanism": runner.has_scope_mechanism(),
        "mem_available_mb": mem,
        "floor_mb": runner.mem_floor_mb,
        "node_b": bool(env.node_b_url),
        "admissible": bool(env.tier2_enabled and runner.has_scope_mechanism() and available),
    }


async def on_shutdown(ctx: Mapping[str, Any]) -> None:
    rt = ctx.get("rt")
    if isinstance(rt, jobs.Runtime):
        # Closing sockets is sync I/O; the loop has no business doing it either.
        await asyncio.to_thread(_close_runtime, rt)


def _close_runtime(rt: jobs.Runtime) -> None:
    closer = getattr(rt.control, "close", None)
    if callable(closer):
        closer()
    pools = getattr(rt.pool_for, "cache", None)
    if isinstance(pools, MappingABC):
        for pool in pools.values():
            pool_close = getattr(pool, "close", None)
            if callable(pool_close):
                pool_close()
    if rt.credentials is not None:
        rt.credentials.forget()
    pin = getattr(rt, "pin_index", None)
    pin_close = getattr(pin, "close", None)
    if callable(pin_close):
        pin_close()


def redis_settings(env: Env | None = None) -> Any:
    """``arq.RedisSettings`` for the box, or the URL string when arq is absent."""
    resolved = env or Env.from_env()
    url = resolved.redis_url.expose()
    if not url:
        raise ConfigError("KALKI_REDIS_URL is required")
    try:
        from arq.connections import RedisSettings  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        return url
    return RedisSettings.from_dsn(url)


class WorkerSettings:
    """The ARQ entrypoint: ``arq worker.settings.WorkerSettings``.

    ``retry_jobs`` is off on purpose. Collection retries are owned by
    ``enrichment_jobs.next_retry_at`` and the Redis day cap; a queue-level retry would
    re-run a tick after its cap was already spent, which is exactly how an account gets
    rate-limited into a week of cold.
    """

    redis_settings = None  # set below at import time when the env is complete
    jobs = JOB_FUNCTIONS
    max_jobs = WORKER_MAX_JOBS_DEFAULT
    job_timeout = 300
    job_result_ttl = 600
    allow_abort_jobs = True
    on_startup = staticmethod(on_startup)
    on_shutdown = staticmethod(on_shutdown)
    cron_jobs: list[Any] = []
    keep_result = 600
    queue_name = "kalki"

    def __init__(self) -> None:  # pragma: no cover - arq reads these as class attributes
        raise TypeError("WorkerSettings is a settings namespace, not an instance")


def install_arq_settings(target: type[WorkerSettings] = WorkerSettings, env: Env | None = None) -> type[WorkerSettings]:
    """Populate the settings class from a resolved env (called by ``worker/entrypoint``).

    Kept a function rather than import-time magic: importing this module must never open
    a socket, and a test must be able to build settings for a fake env without touching
    the real environment.
    """
    resolved = env or Env.from_env()
    target.redis_settings = redis_settings(resolved)
    target.max_jobs = resolved.max_jobs
    target.job_timeout = resolved.job_timeout_s
    target.job_result_ttl = resolved.job_result_ttl_s
    target.cron_jobs = build_cron_jobs(resolved)
    return target


def now_ist() -> _dt.datetime:
    """Re-exported so the cron table has one clock to answer to."""
    return clock.now_ist()


def probe(env: Env | None = None) -> dict[str, Any]:
    """What the container healthcheck runs: three cheap facts, never a write.

    Redis must answer (the throttle is load-bearing), MemAvailable must be readable
    (Tier2's refusal depends on it), and the control schema must be reachable. Each is
    reported as a status word only — no DSN, no credentials, no row contents.
    """
    resolved = env or Env.from_env()
    out: dict[str, Any] = {"redis": "unknown", "mem": "unknown", "control": "unknown", "tick": "unknown", "ok": False}
    client = None
    try:
        client = build_redis(resolved.redis_url.expose())
        out["redis"] = "up" if client.ping() else "silent"
    except Exception:  # unreachable, unconfigured, or the package is missing
        out["redis"] = "down"
    if client is not None:
        # The dependency probe above passes on a worker whose loop has stopped: redis answers, the
        # control schema answers, and no cron job has run for hours. A silently dead consumer looks
        # exactly like an idle queue, so the beat is the only liveness signal that distinguishes them.
        # 300 s against a 90 s tick: three missed passes before we call it, because one slow crawl can
        # legitimately hold a whole tick on this box.
        age = redis_keys.tick_age_s(client)
        out["tick"] = "never" if age is None else f"{int(age)}s"
        out["tick_stale"] = age is None or age > 300
    mem = memory_mod.read_mem_available_mb()
    out["mem"] = "unknown" if mem is None else f"{mem}mb"
    if resolved.tier2_enabled:
        out["tier2_floor"] = "ok" if (mem or 0) >= resolved.tier2_mem_floor_mb else "refused"
    try:
        conn = build_control_conn(resolved)
        try:
            conn.query("SELECT 1 AS ok")
            out["control"] = "up"
        finally:
            closer = getattr(conn, "close", None)
            if callable(closer):
                closer()
    except Exception:
        out["control"] = "down"
    out["ok"] = out["redis"] == "up" and out["control"] == "up" and not out.get("tick_stale", False)
    return out


#: Populated at import so ``arq worker.settings.WorkerSettings`` works with a complete
#: environment. A partial one is normal on a build machine, so the failure is recorded
#: rather than raised: importing this module must never be the thing that crashes a pod.
BOOT_ERROR: str = ""
try:  # pragma: no cover - depends entirely on the host environment
    install_arq_settings()
except (ConfigError, ValueError, OSError) as exc:
    BOOT_ERROR = type(exc).__name__


__all__ = [
    "BOOT_ERROR",
    "BOX_TOTAL_RAM_MB",
    "CRON_SPECS",
    "ConfigError",
    "CronSpec",
    "ENV_KEYS",
    "Env",
    "FANOUT_JOBS",
    "IST_TZ",
    "JOB_FUNCTIONS",
    "RAM_FLOOR_AFTER_BURST_MB",
    "TIER2_SCOPE_MB",
    "WORKER_CONTAINER_MEM",
    "WorkerSettings",
    "build_control_conn",
    "build_cron_jobs",
    "build_gate",
    "build_object_store",
    "build_pool_factory",
    "build_redis",
    "build_runner",
    "build_runtime",
    "enrich_mod",
    "fanout",
    "install_arq_settings",
    "memory_mod",
    "now_ist",
    "on_shutdown",
    "on_startup",
    "probe",
    "redis_settings",
    "SimplePool",
]
