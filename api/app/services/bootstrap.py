"""Composition root: one place that knows every real adapter exists.

Why this file and not `container.py`: `app/deps.py` imports `Services` for a *type annotation* only,
and every router imports `deps`. Put the adapters in `container.py` and importing one route pulls in
aiomysql, redis, arq and the provisioner — the negative security tests would then be load-bearing on
drivers they never use, and a driver import failure would look like an authorisation failure. Here the
graph is assembled once, at lifespan start, and `container.py` stays a dataclass.

Three rules this file has to honour and cannot test locally:

1. **Constructing the container opens nothing.** No connect, no channel, no `SELECT`. Pools are
   created lazily by `start_services`, so `build_services` is safe in a test process that has no
   database and no redis — which is exactly the case `test_openapi_contract.py` proves.
2. **The tenant handle is minted from a derivation, never from an argument pair.** `OrgRepos.repo`
   recomputes `org8` from the org id and refuses a mismatch, so a caller cannot hand a real org id
   with someone else's schema label and get a working repository. Isolation is the DB user
   (`kt_<org8>`), not a `WHERE org_id = %s`.
3. **Nothing is quietly faked.** Every port in `services/ports.py` gets its real adapter here. Three
   slots are conditionally inert because the host they depend on may legitimately not be configured
   — `provisioner` (`DisabledProvisioner` without a provisioning grant), `mailer` (`RecordingMailer`
   only where `Settings.load` was allowed to omit SMTP, i.e. never in production) and `pins`
   (`PinIndexStore.ready` is false until the read-only index file is mounted) — and each says so
   through its own state rather than through a success-shaped return value.

`overrides` exists so a test can swap any slot for a fake without monkeypatching a module: routing,
cookies, CSRF, tenancy and tap logic stay real and only persistence is replaced.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from typing import Any, Callable, Mapping

from app.core.audit import AuditEntry, AuditWriter, scrub
from app.core.config import Settings
from app.core.db import ControlPool, Db, TenantPoolRegistry, derive_org8
from app.core.ratelimit import RateLimiter
from app.core.security import BreachList, Envelope, TokenService
from app.core.tenancy import TenantAccess, Tenancy
from app.services.arq_submit import ArqPool
from app.services.container import Services
from app.services.control_store import ControlStore
from app.services.credentials import CredentialVault
from app.services.espocrm_sync import CrmHttp
from app.services.geocoder import EmptyPinIndex, PinIndexStore
from app.services.mailer import RecordingMailer, SmtpMailer
from app.services.provisioner import build_provisioner
from app.services.redis_store import DurableBuckets, RedisSide
from app.services.session_service import SessionService
from app.services.taps import CapabilityEngine
from app.services.tenant_store import TenantStore

log = logging.getLogger("kalki.bootstrap")

# The beat the queue worker writes on every scheduler pass. No TTL by design (a volatile-lru redis
# would evict a heartbeat under memory pressure and restart a worker that is alive mid-burst), so the
# only honest read is its age. See CONTRACT §11.
WORKER_TICK_KEY = "k:tenancy:worker:tick"
WORKER_TICK_STALE_S = 300
# A health probe is not allowed to become the reason a healthcheck times out.
PROBE_TIMEOUT_S = 2.0


# --------------------------------------------------------------------------------------
# control plane: one connection per logical transaction
# --------------------------------------------------------------------------------------


class ControlHub:
    """`services.ports.Db` for `kalki_control`, with the `tx()` the repositories assume.

    `ControlPool.acquire()` hands out a per-call context manager, but `ControlStore.tx()` and the
    routers (`async with svc.control.tx():` then `svc.control.create_user(...)`) need the *same*
    underlying connection inside the block — a second acquire from a pool sized for one gateway
    process is how `SELECT ... FOR UPDATE` deadlocks against itself, and it would also let half a
    user+membership+invite insert commit while the other half rolls back.

    So the bound connection lives in a `ContextVar`: nested `tx()` reuses it instead of acquiring
    again (a `FOR UPDATE` read inside an already-open transaction is normal here — recovery-code
    burn runs inside the request's transaction), and a statement outside any `tx()` gets its own
    one-shot connection that commits on the way out. Commit/rollback stays `MySqlDb`'s decision, not
    ours; this class only decides *which* connection a call sees.
    """

    def __init__(self, pool: ControlPool) -> None:
        self._pool = pool
        self._bound: contextvars.ContextVar[Any] = contextvars.ContextVar("kalki_control_tx", default=None)
        self._depth: contextvars.ContextVar[int] = contextvars.ContextVar("kalki_control_depth", default=0)

    @property
    def ready(self) -> bool:
        return self._pool.ready

    async def start(self) -> None:
        await self._pool.start()

    async def stop(self) -> None:
        await self._pool.stop()

    def tx(self) -> "ControlHub._Tx":
        return self._Tx(self)

    async def fetch(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return await self._run(lambda db: db.fetch(sql, params))

    async def fetch_one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        return await self._run(lambda db: db.fetch_one(sql, params))

    async def execute(self, sql: str, params: Any = ()) -> int:
        return await self._run(lambda db: db.execute(sql, params))

    async def insert(self, sql: str, params: Any = ()) -> int:
        return await self._run(lambda db: db.insert(sql, params))

    async def _run(self, call: Callable[[Any], Any]) -> Any:
        db = self._bound.get()
        if db is not None:
            return await call(db)
        async with await self._pool.acquire() as one:
            return await call(one)

    class _Tx:
        def __init__(self, hub: "ControlHub") -> None:
            self._hub = hub
            self._db: Any = None
            self._outer = False

        async def __aenter__(self) -> "ControlHub":
            hub = self._hub
            if hub._depth.get():
                hub._depth.set(hub._depth.get() + 1)
                return hub
            self._db = await hub._pool.acquire()
            await self._db.__aenter__()
            hub._bound.set(self._db)
            hub._depth.set(1)
            self._outer = True
            return hub

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            hub = self._hub
            if not self._outer:
                hub._depth.set(hub._depth.get() - 1)
                return False
            try:
                return bool(await self._db.__aexit__(exc_type, exc, tb))
            finally:
                hub._depth.set(0)
                hub._bound.set(None)
                self._db = None


class ControlAuditSink:
    """`core.audit.AuditSink` over `ControlStore.append_audit`.

    `AuditEntry.as_row()` serialises `meta` to a JSON *string*; the store takes a dict and owns the
    encoding (it also folds `target`/`outcome` into the detail and normalises the action prefix, none
    of which survives a pre-serialised blob). So the sink passes the scrubbed dict and lets the
    repository be the only place that decides the column shape.
    """

    def __init__(self, control: ControlStore) -> None:
        self._control = control

    async def append(self, entry: AuditEntry) -> None:
        await self._control.append_audit({
            "request_id": entry.request_id, "actor_user_id": entry.actor_user_id, "org8": entry.org8,
            "action": entry.action, "target": entry.target, "outcome": entry.outcome, "ip": entry.ip,
            "meta": scrub(entry.meta),
        })


# --------------------------------------------------------------------------------------
# tenant plane: schema label is derived, pools are capped
# --------------------------------------------------------------------------------------


class OrgRepos:
    """`core.tenancy.TenantAccess` over `TenantPoolRegistry` + `TenantStore`.

    The registry hands back a pool whose *database user* is `kt_<org8>`, so every statement this
    repository runs is already fenced by the grant. The only job left for the gateway is to refuse
    an `org_id`/`org8` pair that does not belong together, because a pair that disagrees would write
    one tenant's rows into another tenant's schema through a perfectly legitimate connection.
    """

    def __init__(self, registry: TenantPoolRegistry, settings: Settings) -> None:
        self._registry = registry
        self._settings = settings
        self._repos: dict[tuple[str, str], TenantStore] = {}

    @property
    def opened_keys(self) -> list[str]:
        return self._registry.opened_keys

    @property
    def open_count(self) -> int:
        return self._registry.open_count

    async def repo(self, org_id: str, org8: str) -> TenantStore:
        expected = derive_org8(org_id)
        if org8 != expected:
            log.warning("tenant handle refused: derivation mismatch")
            raise PermissionError("org8 does not belong to this organisation id")
        key = (org_id, org8)
        # Resolve the pool on every call: the registry reopens a closed pool (idle
        # reaper / dead server), and a cached TenantStore would otherwise pin the old,
        # closed pool object forever. get() is a dict lookup when the pool is warm.
        db = await self._registry.get(org8)
        cached = self._repos.get(key)
        if cached is not None and getattr(cached, "_db", None) is db:
            return cached
        store = TenantStore(db, org_id, org8)
        # Bounded and org-scoped: dropping an entry here costs a pool lookup, never a connection.
        if len(self._repos) > max(8, self._settings.tenant_pool_max * 2):
            self._repos.clear()
        self._repos[key] = store
        return store

    def forget(self, org8: str) -> None:
        self._repos = {k: v for k, v in self._repos.items() if k[1] != org8}


# --------------------------------------------------------------------------------------
# assembly
# --------------------------------------------------------------------------------------


def build_services(settings: Settings, *, overrides: Mapping[str, Any] | None = None) -> Services:
    """Every `Services` field, filled with the real adapter, with no I/O.

    `overrides` maps field names to prebuilt objects (fakes in tests, substitutions in scripts).
    Unknown names are an error rather than an ignored dict entry: a typo in a fake's name would
    otherwise leave the real adapter in place and the test would prove nothing.
    """
    control_pool = ControlPool(settings)
    hub: Db = ControlHub(control_pool)  # type: ignore[assignment]
    control = ControlStore(hub)

    redis = RedisSide(settings.redis_url)
    buckets = DurableBuckets(hub)  # type: ignore[arg-type]
    control.buckets(buckets)

    envelope = Envelope(settings.envelope_key)
    tokens = TokenService(settings.jwt_secret)
    vault = CredentialVault(envelope)
    registry = TenantPoolRegistry(settings)
    tenants: TenantAccess = OrgRepos(registry, settings)

    built: dict[str, Any] = {
        "settings": settings,
        "control": control,
        "tenants": tenants,
        "tokens": tokens,
        "envelope": envelope,
        "tenancy": Tenancy(settings, control, tokens, tenants),
        "limiter": RateLimiter(control, settings),
        "audit": AuditWriter(ControlAuditSink(control)),
        "breach": BreachList(settings.pwned_file),
        # No SMTP block means a non-production host by construction: `Settings.load` demands the
        # full set in production, so this branch can never swallow a real user's verification mail.
        "mailer": SmtpMailer(settings.smtp) if settings.smtp is not None else RecordingMailer(),
        "provisioner": build_provisioner(settings),
        # Queuing is the api's only outbound act, and arq builds its pool lazily so boot does not
        # depend on redis. `QueueOnlyArq` is what a test swaps in.
        "arq": ArqPool(settings.redis_url),
        "jobs": redis,
        "dedupe": redis,
        "idempotency": redis,
        "pubsub": redis,
        # A read-only sqlite file that is not mounted is a normal state of this deployment, so the
        # real store is used and `ready` says no; `EmptyPinIndex` stays a test double.
        "pins": PinIndexStore(settings.pin_db) if settings.pin_db else EmptyPinIndex(),
        "crm": CrmHttp(control, vault, crm_base_url=settings.crm_base_url),
        "sessions": SessionService(settings, control, tokens),
        "vault": vault,
        "caps": CapabilityEngine(settings.capability_secret),
        # org8 is derived from the org id, so the mapping cannot drift and cannot be supplied.
        "org8_for": derive_org8,
        "extras": {"handles": BootHandles(control_pool=control_pool, redis=redis, registry=registry,
                                          arq=None, hub=hub, pin_db=settings.pin_db)},
    }

    supplied = dict(overrides or {})
    unknown = sorted(set(supplied) - set(built))
    if unknown:
        raise ValueError(f"unknown service slot(s): {', '.join(unknown)}")
    for name, value in supplied.items():
        if value is not None:
            built[name] = value
    return Services(**built)


class BootHandles:
    """The live objects `start_services` owns and `/ops/health` is allowed to interrogate.

    Kept off the `Services` dataclass because the ports are the contract: a router that could reach
    a raw pool could also bypass the repository that keeps it single-tenant.
    """

    def __init__(self, *, control_pool: ControlPool, redis: RedisSide, registry: TenantPoolRegistry,
                 arq: ArqPool | None, hub: ControlHub, pin_db: str) -> None:
        self.control_pool = control_pool
        self.redis = redis
        self.registry = registry
        self.arq = arq
        self.hub = hub
        self.pin_db = pin_db
        self.errors: dict[str, str] = {}

    async def start(self) -> None:
        """Every side is started independently: one unreachable dependency must not hide the others."""
        for name, action in (("control", self.control_pool.start), ("redis", self.redis.start),
                             ("tenants", self.registry.start)):
            try:
                await action()
            except Exception as exc:
                # Type and nothing else: a driver message can carry host, port or credentials.
                self.errors[name] = type(exc).__name__
                log.warning("startup of %s failed kind=%s", name, type(exc).__name__)

    async def stop(self) -> None:
        for action in (self.registry.stop, self.control_pool.stop, self.redis.stop):
            try:
                await action()
            except Exception as exc:
                log.warning("shutdown of a service side failed kind=%s", type(exc).__name__)


async def start_services(svc: Services) -> bool:
    """Bring the side effects up. Returns whether the control plane answered.

    `svc.started` means "this process has finished starting", never "this process is serviceable" —
    conflating the two would make `/ops/health` report `starting` forever on a host whose database is
    down, which is the wrong instruction for an operator and the wrong signal for an orchestrator.
    """
    handles = svc.extras.get("handles")
    svc.started_at = time.time()
    if not isinstance(handles, BootHandles):
        # Fakes were injected: there is nothing to open, and pretending otherwise would make a unit
        # test depend on a database.
        svc.started = True
        return True
    await handles.start()
    if handles.pin_db:
        open_pinned = getattr(svc.pins, "open", None)
        if callable(open_pinned):
            try:
                open_pinned()
            except Exception as exc:
                log.warning("pin index not opened kind=%s", type(exc).__name__)
    svc.started = True
    if not handles.control_pool.ready:
        log.error("gateway is up but has no control plane; /ops/health will answer 503")
    return bool(handles.control_pool.ready)


async def stop_services(svc: Services) -> None:
    handles = svc.extras.get("handles")
    svc.started = False
    if isinstance(handles, BootHandles):
        await handles.stop()


async def probe(svc: Services, *, timeout_s: float = PROBE_TIMEOUT_S) -> dict[str, str]:
    """Live checks for `/ops/health`, in a fixed vocabulary.

    Values are names, never messages: a driver's exception text is where a host, a port or a
    credential goes public, and the point of this map is to be pasteable into an incident channel.
    `tenants` is not a probe — per-org pools open on the first request that needs them, and opening a
    pool to every known org from a healthcheck would be a self-inflicted load spike on a 2-core box.
    """
    handles = svc.extras.get("handles")
    if not isinstance(handles, BootHandles):
        return {"control": "not-wired", "redis": "not-wired", "tenants": "not-wired", "worker": "not-wired",
                "pins": "not-wired"}
    return {
        "control": await _probe_control(handles, timeout_s),
        "redis": await _probe_redis(handles, timeout_s),
        "tenants": "on-demand",
        "worker": await _probe_worker(handles, timeout_s),
        "pins": "ready" if getattr(svc.pins, "ready", False) else "absent",
    }


async def _probe_control(handles: BootHandles, timeout_s: float) -> str:
    """Can we still run a statement as `kalki_api`? Nothing more: no schema read, no tenant probe."""
    try:
        await asyncio.wait_for(handles.control_pool.start(), timeout=timeout_s)
        row = await asyncio.wait_for(handles.hub.fetch_one("SELECT 1 AS ok"), timeout=timeout_s)
    except Exception as exc:
        handles.errors["control"] = type(exc).__name__
        return "down"
    return "up" if (row or {}).get("ok") == 1 else "inconsistent"


async def _probe_redis(handles: BootHandles, timeout_s: float) -> str:
    """Idempotency, replay, job status and SSE all live here; without it the gateway is not serviceable."""
    try:
        await handles.redis.start()
        if bool(await asyncio.wait_for(handles.redis.client.ping(), timeout=timeout_s)):
            return "up"
    except Exception as exc:
        handles.errors["redis"] = type(exc).__name__
    return "down"


async def _probe_worker(handles: BootHandles, timeout_s: float) -> str:
    """Age of the beat. Reported, never gating: this gateway's health must not restart another daemon."""
    try:
        raw = await asyncio.wait_for(handles.redis.client.get(WORKER_TICK_KEY), timeout=timeout_s)
    except Exception:
        return "unknown"
    try:
        age = time.time() - float(raw)
    except (TypeError, ValueError):
        # Absent or unparseable is not "stale": a worker that never wrote a beat and a beat written
        # by an older vocabulary are different incidents, and compose must not restart on a guess.
        return "unknown"
    if age < 0 or age > 86_400:
        return "unknown"
    return "fresh" if age <= WORKER_TICK_STALE_S else "stale"
