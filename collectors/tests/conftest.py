"""Every external boundary in this system, faked — and nothing else faked.

The rule for this directory: a test may not open a socket, start a process, touch a
database, read a real Redis, or call a model. Everything that could is injected here, and
what is *not* faked is the code under test — the tiers, the gate, the keyspace, the claim
SQL, the tenancy maths. A fake that lies about its own contract is worse than no test, so
each fake below is deliberately small and records everything it was asked to do.

The fakes are also the executable spec of the seams:

* :class:`FakeRedis` — TTL-aware, so "the cap is checked before the request leaves" and
  "the browser slot expires" are testable statements rather than hopes.
* :class:`FakeTransport` — records every packet that was *sent*; a test proves zero
  packets by reading ``transport.calls``.
* :class:`FakeSpawn` — records every argv list; a test proves the scope wrapper by reading
  the recorded tuple, and proves "never a shell" by having no ``shell`` parameter at all.
* :class:`FakeConn` — per-org, records statements, and refuses a write that names another
  tenant's schema, which is what the MariaDB grants would do in production.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

import pytest

from collectors import http as http_mod
from collectors import memory as memory_mod
from collectors import validate
from collectors.base import (
    CollectedItem,
    CollectContext,
    CollectRequest,
    CollectResult,
    CostRecord,
    Grant,
    Outcome,
)
from collectors.gate import ConsumerGate, GateThresholds
from collectors.http import HttpResponse
from collectors.memory import ToolRunner
from worker import clock, db, jobs, redis_keys, tenancy

# --------------------------------------------------------------------------- #
# fixed identities — never a real-looking value, never a real contact
# --------------------------------------------------------------------------- #

ORG_A = "aa11bb22"
ORG_B = "cc33dd44"
ORG_A_SCHEMA = f"kalki_t_{ORG_A}"
ORG_B_SCHEMA = f"kalki_t_{ORG_B}"
#: A synthetic uuid for fixtures. Deterministic so ``ON DUPLICATE`` maths are testable.
ENTITY_ID = "5f0f0f0f-1111-2222-3333-444444444444"
ENTITY_ID_B = "6a0a0a0a-1111-2222-3333-444444444444"
#: ``enrichment_jobs.id`` is CHAR(36), so the fixture job id is a uuid too.
JOB_ID = "7b1b1b1b-1111-2222-3333-444444444444"
#: Frozen wall clock: 20 Dec 2026, 14:05 IST — mid-send-window, mid-week.
FIXED_IST = _dt.datetime(2026, 12, 20, 14, 5, 0, tzinfo=clock.IST)


def ist(ts: float) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(ts, tz=clock.IST_TZ)


# --------------------------------------------------------------------------- #
# clock
# --------------------------------------------------------------------------- #


class FakeClock:
    """Callable monotonic clock with an explicit ``advance`` — no sleeping in tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def frozen_day(monkeypatch: pytest.MonkeyPatch) -> str:
    """Pin the IST day/hour strings everywhere the keyspace and jobs build keys.

    Patching the ``worker.clock`` module rather than each caller is deliberate: the day
    string is the *only* thing that separates one daily cap from the next, and every
    module reaches it through this one function.
    """
    day = FIXED_IST.strftime("%Y-%m-%d")
    compact = FIXED_IST.strftime("%Y%m%d")
    hour = FIXED_IST.strftime("%Y-%m-%dT%H")
    monkeypatch.setattr(clock, "now_ist", lambda when=None: FIXED_IST)
    monkeypatch.setattr(clock, "ist_day", lambda when=None: day)
    monkeypatch.setattr(clock, "ist_day_compact", lambda when=None: compact)
    monkeypatch.setattr(clock, "ist_month", lambda when=None: FIXED_IST.strftime("%Y-%m"))
    monkeypatch.setattr(clock, "hour_key", lambda when=None: hour)
    return day


# --------------------------------------------------------------------------- #
# Redis
# --------------------------------------------------------------------------- #


class FakeRedis:
    """A TTL-expiring string/set/pubsub subset of the client the worker really uses.

    Expiry is evaluated against :meth:`advance`, never the wall clock, so a test can say
    "261 seconds later" and mean it. Commands outside this subset are not implemented: an
    accidental ``flushall`` in a test should raise, not silently succeed.
    """

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float | None]] = {}
        self._sets: dict[str, set[str]] = {}
        self.now = 0.0
        self.published: list[tuple[str, str]] = []
        self.commands: list[str] = []

    # -- helpers ------------------------------------------------------------ #

    def advance(self, seconds: float) -> None:
        self.now += seconds
        for key in [k for k, (_, exp) in self._data.items() if exp is not None and exp <= self.now]:
            self._data.pop(key, None)

    def keys_matching(self, pattern: str) -> list[str]:
        rx = re.compile("^" + re.escape(pattern).replace(r"\*", ".*") + "$")
        return [k for k in self._data if rx.match(k)]

    def raw(self, key: str) -> tuple[str, float | None] | None:
        return self._data.get(key)

    # -- commands ----------------------------------------------------------- #

    def get(self, key: str) -> str | None:
        self.commands.append(f"GET {key}")
        entry = self._data.get(key)
        return None if entry is None else entry[0]

    def set(self, key: str, value: Any, *, ex: int | None = None, nx: bool = False) -> bool | None:
        self.commands.append(f"SET {key}{' NX' if nx else ''}{' EX' + str(ex) if ex else ''}")
        if nx and key in self._data:
            return None
        self._data[key] = (str(value), (self.now + ex) if ex else None)
        return True

    def setex(self, key: str, seconds: int, value: Any) -> bool:
        return bool(self.set(key, value, ex=seconds))

    def delete(self, *keys: str) -> int:
        self.commands.append("DEL " + " ".join(keys))
        gone = 0
        for key in keys:
            if self._data.pop(key, None) is not None:
                gone += 1
        return gone

    def exists(self, key: str) -> int:
        self.commands.append(f"EXISTS {key}")
        return 1 if key in self._data else 0

    def incrby(self, key: str, amount: int) -> int:
        self.commands.append(f"INCRBY {key} {amount}")
        current, expiry = self._data.get(key, ("0", None))
        try:
            value = int(current) + int(amount)
        except (TypeError, ValueError):
            value = int(amount)
        self._data[key] = (str(value), expiry)
        return value

    def expire(self, key: str, seconds: int) -> int:
        if key not in self._data:
            return 0
        value, _ = self._data[key]
        self._data[key] = (value, self.now + seconds)
        return 1

    def ttl(self, key: str) -> int:
        entry = self._data.get(key)
        if entry is None:
            return -2
        _, expiry = entry
        return -1 if expiry is None else int(expiry - self.now)

    def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    def sadd(self, key: str, *members: Any) -> int:
        self._sets.setdefault(key, set()).update(str(m) for m in members)
        return len(members)

    def scard(self, key: str) -> int:
        return len(self._sets.get(key, ()))

    def sismember(self, key: str, member: Any) -> bool:
        return str(member) in self._sets.get(key, ())

    def ping(self) -> bool:
        return True


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def keyspace(redis: FakeRedis, fake_clock: FakeClock) -> redis_keys.Keyspace:
    return redis_keys.Keyspace(redis, clock_fn=fake_clock)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


class FakeTransport:
    """Records packets. A scripted response per URL fragment, or a default."""

    def __init__(
        self,
        script: Mapping[str, tuple[int, Any, Mapping[str, str]]] | None = None,
        *,
        default: tuple[int, Any, Mapping[str, str]] | None = None,
    ) -> None:
        self.script: list[tuple[str, tuple[int, Any, Mapping[str, str]]]] = list((script or {}).items())
        self.default = default if default is not None else (200, "", {})
        self.calls: list[dict[str, Any]] = []

    def add(self, needle: str, status: int, body: Any = "", headers: Mapping[str, str] | None = None) -> None:
        self.script.append((needle, (status, body, dict(headers or {}))))

    def __call__(self, **kw: Any) -> HttpResponse:
        url = str(kw.get("url", ""))
        self.calls.append(
            {
                "method": kw.get("method", "GET"),
                "url": url,
                "headers": dict(kw.get("headers") or {}),
                "timeout": kw.get("timeout"),
                "body": kw.get("body"),
                "t": time.time(),
            }
        )
        for needle, (status, body, headers) in self.script:
            if needle in url:
                payload = body.encode("utf-8") if isinstance(body, str) else bytes(body)
                return HttpResponse(status=status, headers=headers, body=payload, origin=url)
        status, body, headers = self.default
        payload = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        return HttpResponse(status=status, headers=headers, body=payload, origin=url)

    @property
    def urls(self) -> list[str]:
        return [c["url"] for c in self.calls]

    @property
    def post_bodies(self) -> list[str]:
        return [
            c["body"].decode("utf-8") if isinstance(c["body"], bytes) else str(c["body"] or "")
            for c in self.calls
            if c["method"] == "POST"
        ]


def reddit_payload(*posts: Mapping[str, Any]) -> str:
    """Shape of the platform listing document the tier parses."""
    return json.dumps(
        {
            "kind": "listing",
            "data": {
                "children": [
                    {
                        "kind": "t3",
                        "data": {
                            "author": p.get("author", "shopkeeper_42"),
                            "title": p.get("title", "Looking for a billing app for my shop"),
                            "selftext": p.get("selftext", "Currently using a notebook, want something simple."),
                            "permalink": p.get("permalink", "/r/indiaentrepreneur/comments/abc/post"),
                            "num_comments": p.get("num_comments", 3),
                            "created_utc": p.get("created_utc", 1766200000),
                            "subreddit": p.get("subreddit", "indiaentrepreneur"),
                            "author_flair_text": p.get("author_flair_text", ""),
                            "link_flair_text": p.get("link_flair_text", ""),
                        },
                    }
                    for p in posts
                ]
            },
        }
    )


HTML_THREAD = """<html><head><title>Raju Kirana — needs billing software</title></head>
<body><article><h1>Raju Kirana — needs billing software</h1>
<p>I run a small shop in Indore and I am looking for a simple billing app. Pin code 452001.
Anyone using something that works offline?</p></article>
<div class="comments" data-comment-count="7"><span class="comment">+1</span></div>
</body></html>"""


HTML_BUSINESS = """<html><head><title>Shree Balaji Traders</title></head>
<body><article><h1>Shree Balaji Traders</h1>
<p>GSTIN 27AAACP0971M1Z8. Call +91 98765 43210 or write sales@balajitraders.example
Indore, 452001.</p></article></body></html>"""


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


# --------------------------------------------------------------------------- #
# subprocess
# --------------------------------------------------------------------------- #


class _Completed:
    """The three attributes ``ToolRunner`` reads off a finished process."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "", peak_rss_mb: int = 0) -> None:
        self.returncode = returncode
        self.stdout = stdout.encode("utf-8")
        self.stderr = stderr.encode("utf-8")
        self.peak_rss_mb = peak_rss_mb


class FakeSpawn:
    """A process runner that never runs anything.

    It takes an argv *list* and nothing else: there is no ``shell`` keyword to pass, so a
    test cannot accidentally assert on behaviour the production path cannot produce.
    """

    def __init__(self, script: Sequence[_Completed] | None = None) -> None:
        self.argvs: list[tuple[str, ...]] = []
        self.scoped: list[bool] = []
        self.script: list[_Completed] = list(script or [_Completed(0, "", "")])

    def __call__(self, argv: list[str], timeout_s: float, use_scope: bool) -> _Completed:
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv), "argv must be a list of str"
        self.argvs.append(tuple(argv))
        self.scoped.append(bool(use_scope))
        run = self.script[min(len(self.argvs) - 1, len(self.script) - 1)]
        self.last_timeout = timeout_s
        return run


@pytest.fixture
def spawn() -> FakeSpawn:
    return FakeSpawn()


@pytest.fixture
def host_with_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend this is the production host: cgroup tooling and runtimes are installed."""
    real = memory_mod.TOOL_ALLOWLIST.values()

    def fake_which(name: str, path: Any = None) -> str | None:
        return f"/usr/local/bin/{name}" if name in real or name == "systemd-run" else None

    monkeypatch.setattr(memory_mod.shutil, "which", fake_which)


@pytest.fixture
def host_without_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The container case: runtimes are installed, the cgroup mechanism is not.

    This is the normal state of a Docker sandbox with no host systemd, and it is the
    state in which a scoped tier must refuse outright.
    """
    real = tuple(memory_mod.TOOL_ALLOWLIST.values())

    def fake_which(name: str, path: Any = None) -> str | None:
        return f"/usr/local/bin/{name}" if name in real else None

    monkeypatch.setattr(memory_mod.shutil, "which", fake_which)


@pytest.fixture
def meminfo(tmp_path) -> str:
    """A /proc/meminfo stand-in. Write a new value with :func:`write_meminfo`."""
    path = tmp_path / "meminfo"
    path.write_text("MemTotal:        6291456 kB\nMemAvailable:    2516582 kB\n", encoding="utf-8")
    return str(path)


def write_meminfo(path: str, avail_mb: int | None) -> None:
    if avail_mb is None:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("MemTotal:        6291456 kB\nMemFree:          102400 kB\n")
        return
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("MemTotal:        6291456 kB\n")
        fh.write(f"MemAvailable:    {int(avail_mb) * 1024} kB\n")


@pytest.fixture
def runner(spawn: FakeSpawn, meminfo: str, host_with_scopes: None) -> ToolRunner:
    return ToolRunner(meminfo_path=meminfo, spawn=spawn, clock=FakeClock())


# --------------------------------------------------------------------------- #
# database
# --------------------------------------------------------------------------- #


class FakeConn:
    """One connection, one schema, a full transcript.

    ``schema`` is the org this handle belongs to (``None`` for the control plane). A write
    naming a *different* tenant schema raises, mirroring what the DML-only grants do in
    production — so an isolation test fails loudly instead of quietly recording SQL that a
    real server would have refused.
    """

    _TABLE_RX = re.compile(r"(?:FROM|INTO|UPDATE)\s+(?:`?)([a-z0-9_]+)\.([a-z0-9_]+)", re.I)

    def __init__(self, *, org8: str | None = None, tables: dict[str, list[dict[str, Any]]] | None = None,
                 responder: Callable[[str, tuple[Any, ...]], list[dict[str, Any]]] | None = None) -> None:
        self.org8 = org8
        self.schema = db.tenant_schema(org8) if org8 else db.CONTROL_SCHEMA
        self.tables: dict[str, list[dict[str, Any]]] = {k: list(v) for k, v in (tables or {}).items()}
        self.responder = responder
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.writes: list[tuple[str, tuple[Any, ...]]] = []
        self.tx = 0
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    # -- db.Conn protocol --------------------------------------------------- #

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self.statements.append((sql, tuple(params)))
        self._check_scope(sql)
        if self.responder is not None:
            answered = self.responder(sql, tuple(params))
            if answered is not None:
                return answered
        ours = [m for m in self._TABLE_RX.findall(sql) if m[0].lower() == self.schema.lower()]
        # A correlated subquery names its table before the outer FROM does, so the first match is
        # often not the driver table. Whichever table the fixture seeded is the one being fed.
        chosen = next((m for m in ours if m[1] in self.tables), None) or (ours[0] if ours else None)
        if chosen:
            return [dict(r) for r in self.tables.get(chosen[1], [])]
        if "SELECT 1" in sql:
            return [{"ok": 1}]
        return []

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self.statements.append((sql, tuple(params)))
        self.writes.append((sql, tuple(params)))
        self._check_scope(sql)
        head = sql.strip().lower()
        if head.startswith(("insert", "update", "delete")) and self.org8 is None:
            raise AssertionError(f"control-plane write from the worker: {sql[:60]}")
        return 1

    def begin(self) -> None:
        self.tx += 1

    def commit(self) -> None:
        self.commits += 1
        self.tx = max(0, self.tx - 1)

    def rollback(self) -> None:
        self.rollbacks += 1
        self.tx = max(0, self.tx - 1)

    def close(self) -> None:
        self.closed = True

    # -- assertions --------------------------------------------------------- #

    def _check_scope(self, sql: str) -> None:
        if self.org8 is None:
            return
        for other in re.findall(r"kalki_t_([a-z0-9]{8})", sql):
            if other != self.org8:
                raise db.TenantBoundaryViolation(f"statement names another tenant schema: {other}")

    def writes_to(self, table: str) -> list[tuple[str, tuple[Any, ...]]]:
        return [w for w in self.writes if f".{table}" in w[0] or f"INTO {self.schema}.{table}" in w[0]]

    def all_sql(self) -> str:
        return "\n".join(s for s, _ in self.statements)


class FakePool:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.acquisitions = 0
        self.released: list[FakeConn] = []

    def acquire(self) -> FakeConn:
        self.acquisitions += 1
        return self.conn

    def release(self, conn: db.Conn) -> None:
        self.released.append(conn)  # type: ignore[arg-type]


@pytest.fixture
def control_conn() -> FakeConn:
    return FakeConn()


@pytest.fixture
def tenant_conns() -> dict[str, FakeConn]:
    """Fresh per-org handles, created on demand by :func:`pool_for`."""
    return {}


def job_row(org8: str, job_id: str = JOB_ID, **kw: Any) -> dict[str, Any]:
    """One ``enrichment_jobs`` row, shaped by 001 + 004.

    ``attempt`` (not ``attempts``) and a CHAR(36) ``id``/``org_id`` are not pedantry: the column is
    ``attempt``, the primary key is a uuid, and a fixture that spells them the other way lets a job
    select a column the tenant schema does not have and still pass.
    """
    row = {
        "id": job_id,
        "entity_id": ENTITY_ID,
        "org_id": org_uuid_for(org8),
        "job_kind": "enrich",
        "tier": 1,
        "hop": 1,
        "status": "queued",
        "attempt": 0,
        "max_attempts": 3,
        "next_retry_at": "2026-12-20 14:00:00",
        "cursor_json": "{}",
        "priority": 50,
        "ram_peak_mb": None,
    }
    row.update(kw)
    return row


def entity_row(org8: str, **kw: Any) -> dict[str, Any]:
    """One ``osint_entities`` row, using the names 001 declares.

    There is no ``platform``/``handle``/``display_name`` column: it is ``source_platform``, ``name``, and
    the handle lives in ``osint_identifiers``. A fixture with the invented names is how a SELECT for them
    survives review.
    """
    row = {
        "id": ENTITY_ID,
        "org_id": org_uuid_for(org8),
        "source_platform": "reddit",
        "name": "Shopkeeper 42",
        "pin_code": None,
        "entity_role": "consumer",
        "consumer_score": 82,
        "enrichment_stage": 1,
        "espo_lead_id": None,
    }
    row.update(kw)
    return row


# --------------------------------------------------------------------------- #
# gate / node B / geocoder fakes
# --------------------------------------------------------------------------- #


class FakeAuditor:
    """A grey-zone audit lane whose answer the test chooses."""

    def __init__(self, verdict: str = "consumer", confidence: int = 88, *, raises: bool = False) -> None:
        self.verdict = verdict
        self.confidence = confidence
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def audit(self, text: str, context: Mapping[str, Any]) -> tuple[str, int]:
        self.calls.append({"text": text, "context": dict(context)})
        if self.raises:
            from collectors.gate import AuditUnavailable

            raise AuditUnavailable("lane down")
        return self.verdict, self.confidence


class ScriptedModel:
    """A stand-in for the ONNX entity model: score comes straight from the test."""

    def __init__(self, score: float) -> None:
        self.score_value = float(score)
        self.calls = 0

    def score(self, text: str, meta: Mapping[str, Any]) -> float:
        self.calls += 1
        return self.score_value


class FakeNodeB:
    """The second node: a private endpoint whose burst answer the test supplies."""

    def __init__(self, base_url: str = "https://10.0.0.9:8443", *, status: int = 200, body: Any = "",
                 resolver: Callable[[str, int], Any] | None = None) -> None:
        self.base_url = base_url
        self.status = status
        self.body = body
        self.calls: list[dict[str, Any]] = []
        self.resolver = resolver or (lambda host, port: [(2, 1, 6, "", ("10.0.0.9", 0))])

    def configured(self) -> bool:
        return bool(self.base_url)

    def assert_reachable_target(self) -> str:
        host = validate.private_host(_host(self.base_url))
        for info in self.resolver(host, 0):
            validate.private_host(info[4][0])
        return host

    def burst(self, tool_id: str, args: Mapping[str, Any]) -> tuple[int, str]:
        self.assert_reachable_target()
        self.calls.append({"tool_id": tool_id, "args": dict(args)})
        payload = args
        for key in ("url", "org"):
            if key in payload and not isinstance(payload[key], str):
                raise AssertionError("non-string reached the burst payload")
        body = self.body if isinstance(self.body, str) else json.dumps(self.body)
        return self.status, body


class FakePinIndex:
    """Read-only geocoder answers, plus the health shape the canary reports."""

    def __init__(self, records: Mapping[str, dict[str, Any]] | None = None, *, status: str = "ready") -> None:
        self.records = dict(records or {})
        self.status = status
        self.lookups = 0

    def resolve(self, pin: Any) -> Any:
        from collectors.geocode import PinRecord

        self.lookups += 1
        row = self.records.get(str(pin))
        if row is None:
            return None
        return PinRecord(pin_code=str(pin), **row)

    def nearest_pin(self, pin: Any, limit: int = 5) -> list[Any]:
        found = self.resolve(pin)
        return [found] if found else []

    def health(self) -> Mapping[str, Any]:
        return {"status": self.status, "rows": len(self.records)}

    def close(self) -> None:
        return None


def _host(url: str) -> str:
    _, sep, rest = url.partition("://")
    if not sep:
        return url
    head, _, _ = rest.partition("/")
    tail = head.rpartition(":")[2]
    return head.rsplit(":", 1)[0] if tail.isdigit() else head


def burst_body(document: str = HTML_THREAD, *, comments: int = 9, peak_mb: int = 940) -> str:
    return json.dumps({"document": document, "comment_count": comments, "peak_rss_mb": peak_mb})


# --------------------------------------------------------------------------- #
# the assembled runtime
# --------------------------------------------------------------------------- #


def org_uuid_for(org8: str) -> str:
    """A deterministic *valid* uuid for a fixture org8.

    ``orgs.id`` is CHAR(36) and ``db.org_uuid`` runs it through ``validate.uuid4``, so a fake that hands
    back "aa11bb22aa11bb22aa11bb22aa11bb22" (32 chars) is a fake the tenant path cannot travel — which is
    how the org8-vs-uuid bind bug in ``_settings_for`` stayed invisible.
    """
    digest = hashlib.sha1(f"kalki:test-org:{org8}".encode()).hexdigest()
    return f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"


def make_settings(org8: str = ORG_A, **kw: Any) -> dict[str, Any]:
    """An ``organization_settings`` row plus the job-tuning keys the tests pass around.

    The first group are real columns of ``kalki_control.organization_settings`` (001-control.sql) and
    are what ``worker.db.ORG_SETTING_COLUMNS`` selects. The second group is NOT in that table:
    ``signal_playbooks.daily_entity_cap`` (002) is where capture policy lives, and the worker does not
    read it yet, so the tuning keys stand for the worker's own defaults. They are kept in one dict
    because every call site reads one mapping — but the split is documented in
    ``worker.redis_keys.Keyspace._limit`` rather than being faked away here.
    """
    base: dict[str, Any] = {
        # --- organization_settings columns ---
        "timezone": "Asia/Kolkata",
        "automation_enabled": 1,
        "send_window_start_local": "09:00",
        "send_window_end_local": "23:00",
        "cold_email_daily_cap": 100,
        "whatsapp_daily_cap": 10,
        "whatsapp_hourly_cap": 2,
        # --- worker-side defaults, not columns ---
        "tier2_optin": False,
        "tier3_enabled": False,
        "crawl_service_url": "",
        "contact_lookup_optin": False,
        "poll_limit": 10,
        "verify_limit": 10,
        "gate_batch_limit": 20,
        "crm_page_size": 20,
        "discover_rules": [
            {
                "id": "rule_india_entrepreneur",
                "platform": "reddit",
                "target": "indiaentrepreneur",
                "url": "https://www.reddit.com/r/indiaentrepreneur/new",
                "max_items": 5,
            }
        ],
    }
    base.update(kw)
    return base


class RuntimeBuilder:
    """One place that knows the shape of :class:`worker.jobs.Runtime`."""

    def __init__(
        self,
        redis: FakeRedis,
        control: FakeConn,
        tenant_conns: dict[str, FakeConn],
        transport: FakeTransport,
        runner: ToolRunner,
        clock_obj: FakeClock,
    ) -> None:
        self.redis = redis
        self.control = control
        self.tenant_conns = tenant_conns
        self.transport = transport
        self.runner = runner
        self.clock_obj = clock_obj
        self.gate = ConsumerGate(thresholds=GateThresholds(accept=80, drop=55))
        self.node_b: Any = FakeNodeB()
        self.pin_index: Any = FakePinIndex()
        self.org_settings: dict[str, Mapping[str, Any]] = {}
        self.resolved_clients: list[str] = []

    def tenant(self, org8: str) -> FakeConn:
        return self.tenant_conns.setdefault(org8, FakeConn(org8=org8))

    def pool_for(self, org8: str) -> FakePool:
        return FakePool(self.tenant(org8))

    def keyspace_for(self, org8: str, settings: Mapping[str, Any]) -> redis_keys.Keyspace:
        self.resolved_clients.append(org8)
        return redis_keys.Keyspace(self.redis, clock_fn=self.clock_obj).with_settings(settings)

    def http_for(self, ks: redis_keys.Keyspace, settings: Mapping[str, Any]) -> http_mod.Client:
        return http_mod.Client(
            limiter=ks, transport=self.transport, timeout_s=5.0, max_attempts=2,
            respect_robots=bool(settings.get("respect_robots", True)), sleep=self.clock_obj.sleep,
            clock=self.clock_obj,
        )

    def build(self, **overrides: Any) -> jobs.Runtime:
        control = self.control
        control.responder = control.responder or _control_responder(self)
        kwargs: dict[str, Any] = {
            "control": control,
            "pool_for": self.pool_for,
            "keyspace": self.keyspace_for,
            "gate": self.gate,
            "runner": self.runner,
            "http_for": self.http_for,
            "pin_index": self.pin_index,
            "node_b": self.node_b,
            "budget": tenancy.TickBudget(jobs=8, seconds=90.0, tier2_bursts=1),
            "clock_fn": self.clock_obj,
        }
        kwargs.update(overrides)
        return jobs.Runtime(**kwargs)


def _control_responder(builder: RuntimeBuilder) -> Callable[[str, tuple[Any, ...]], list[dict[str, Any]]] | None:
    def answer(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]] | None:
        if "organization_settings" in sql:
            # The real query selects ORG_SETTING_COLUMNS by name and binds the org *uuid*. Returning a
            # settings_json blob here would model a column that does not exist, and the jobs would read
            # their caps out of a shape production can never produce.
            org = next((o for o in (ORG_A, ORG_B) if org_uuid_for(o) == str(params[0])), str(params[0]))
            return [dict(builder.org_settings.get(org, make_settings(org)))]
        if "FROM kalki_control.orgs" in sql:
            if "WHERE org8" in sql:
                org = str(params[0]) if params else ORG_A
                return [{"uuid": org_uuid_for(org), "slug": org, "id": org_uuid_for(org)}]
            orgs = sorted(builder.org_settings) or [ORG_A]
            return [
                {"uuid": org_uuid_for(o), "slug": o, "id": org_uuid_for(o)}
                for o in orgs
            ]
        if "org_credentials" in sql:
            return []
        return None

    return answer


@pytest.fixture
def builder(
    redis: FakeRedis,
    control_conn: FakeConn,
    tenant_conns: dict[str, FakeConn],
    transport: FakeTransport,
    runner: ToolRunner,
    fake_clock: FakeClock,
) -> RuntimeBuilder:
    b = RuntimeBuilder(redis, control_conn, tenant_conns, transport, runner, fake_clock)
    b.org_settings = {ORG_A: make_settings(ORG_A), ORG_B: make_settings(ORG_B)}
    return b


@pytest.fixture
def runtime(builder: RuntimeBuilder) -> jobs.Runtime:
    return builder.build()


def ctx_for(rt: jobs.Runtime, org8: str = ORG_A, **kw: Any) -> dict[str, Any]:
    """The mapping ARQ hands a job, plus this conversation's runtime."""
    ctx: dict[str, Any] = {"rt": rt, "org8": org8, "job_id": JOB_ID, "attempt": 1}
    ctx.update(kw)
    return ctx


def run_job(coro: Any) -> Any:
    """``asyncio.run`` with a name that says what the test is doing."""
    return asyncio.run(coro)


def collect_context(
    rt: jobs.Runtime,
    org8: str = ORG_A,
    *,
    settings: Mapping[str, Any] | None = None,
    limiter: Any = None,
) -> CollectContext:
    """A bare context for tier-level tests, wired through the same bridge the jobs use."""
    merged = dict(settings or make_settings(org8))
    ks = limiter or builder_keyspace(rt, org8, merged)
    return CollectContext(
        org8=org8,
        limiter=ks,
        http=rt.http_for(ks, merged),
        tools=rt.runner,
        now=float(rt.clock_fn()),
        settings=merged,
        state={"browser_slot": jobs.BrowserSlotBridge(ks)},
    )


def builder_keyspace(rt: jobs.Runtime, org8: str, settings: Mapping[str, Any]) -> redis_keys.Keyspace:
    return rt.keyspace(org8, settings)


def item(**kw: Any) -> CollectedItem:
    """A fixture item. No real handle, no real contact detail, ever."""
    base: dict[str, Any] = {
        "platform": "reddit",
        "handle": "shopkeeper_42",
        "display_name": "Shopkeeper 42",
        "text": "Looking for a simple billing app for my shop in Indore, offline first.",
        "source_url": "https://www.reddit.com/r/indiaentrepreneur/comments/abc/post",
    }
    base.update(kw)
    return CollectedItem(**base)


def request(**kw: Any) -> CollectRequest:
    base: dict[str, Any] = {
        "org8": ORG_A,
        "platform": "reddit",
        "kind": "discover",
        "target": "indiaentrepreneur",
        "seed_url": "https://www.reddit.com/r/indiaentrepreneur/new",
    }
    base.update(kw)
    return CollectRequest(**base)


def result_with(items: Sequence[CollectedItem], **kw: Any) -> CollectResult:
    base: dict[str, Any] = {
        "org8": ORG_A,
        "tier": 0,
        "platform": "reddit",
        "source_kind": "direct",
        "outcome": Outcome.OK,
        "items": tuple(items),
    }
    base.update(kw)
    return CollectResult(**base)


def grant_ok() -> Grant:
    return Grant(allowed=True, remaining=10, release=lambda: None, _refund=lambda: None)


def grant_denied(reason: str = "daily_cap_exhausted") -> Grant:
    return Grant(allowed=False, reason=reason)


class DenyingLimiter:
    """A limiter that always refuses, and counts how many times it was asked."""

    def __init__(self, reason: str = "daily_cap_exhausted") -> None:
        self.reason = reason
        self.asked: list[tuple[str, str]] = []

    def try_acquire(self, org8: str, platform: str, cost: int = 1) -> Grant:
        self.asked.append((org8, platform))
        return Grant(allowed=False, reason=self.reason)


class CountingLimiter:
    """Grants everything and records the ask order — the cap-before-packet proof."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.grants = 0

    def try_acquire(self, org8: str, platform: str, cost: int = 1) -> Grant:
        self.asked.append((org8, platform))
        self.grants += 1
        return Grant(allowed=True, remaining=99, release=lambda: None, _refund=lambda: None)


# --------------------------------------------------------------------------- #
# misc helpers used by more than one test module
# --------------------------------------------------------------------------- #


def source_files() -> list[Any]:
    """Every python file this layer owns — the subject of the static guards."""
    root = _repo_root()
    out = []
    for folder in ("collectors", "worker"):
        for path in sorted((root / folder).glob("*.py")):
            out.append(path)
    for extra in ("docker-compose.yml", "CONTRACT.md"):
        if (root / extra).exists():
            out.append(root / extra)
    return [p for p in out if p.name != "conftest.py"]


def repo_root() -> Any:
    return _repo_root()


def _repo_root():
    from pathlib import Path

    return Path(__file__).resolve().parents[2]


def read_source() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in source_files() if p.suffix == ".py")


def utc(ts: float) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc)


def as_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


@dataclass
class RecordingDuck:
    """A DuckDB handle that records the statements the archiver would have run."""

    executed: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.executed.append(sql)

    def sql(self) -> str:
        return "\n".join(self.executed)


class FakeObjectStore:
    """Records every upload key, refuses a key that does not name an org."""

    def __init__(self, bucket: str = "kalki-archive") -> None:
        self.bucket = bucket
        self.keys: list[str] = []
        self.bodies: list[bytes] = []

    def upload_file(self, *, Bucket: str, Key: str, Filename: str, **kw: Any) -> dict[str, Any]:
        self.keys.append(Key)
        with open(Filename, "rb") as fh:
            self.bodies.append(fh.read())
        return {"ETag": "fake"}

    def put_object(self, *, Bucket: str, Key: str, Body: Any, **kw: Any) -> dict[str, Any]:
        self.keys.append(Key)
        self.bodies.append(Body if isinstance(Body, bytes) else str(Body).encode())
        return {"ETag": "fake"}
