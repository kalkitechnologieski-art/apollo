"""Guard: the event loop must never execute a synchronous blocking call.

The 2026-12-23 freezes were not a slow dependency -- they were the whole
interpreter parking. The frozen worker had every thread waiting on a futex
inside ``_PyRuntime`` (the GIL runtime state), so no coroutine, no job timeout
and no ``asyncio.wait_for`` could run. The worker shares synchronous DB/Redis
clients, and a synchronous call on the loop cannot be cancelled by a timeout:
the loop only regains control when the call returns.

Two checks, because a static one alone can be argued with:
* the source scan refuses sync DB/Redis/IO calls made directly in the async
  functions of the loop-facing modules;
* the behavioural tests prove the loop keeps turning while the sync call is
  blocked -- which is exactly what fails if the call moves back onto the loop.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import threading
import time

import pytest

from collectors.tests.conftest import ORG_A, FakeConn, ctx_for, run_job
from worker import agents, settings, tenancy

# --------------------------------------------------------------------------- #
# static guard
# --------------------------------------------------------------------------- #

#: Dotted call targets that block wherever they appear.
_BLOCKING_TARGETS = {
    "time.sleep",
    "subprocess.run",
    "subprocess.call",
    "subprocess.check_output",
    "subprocess.Popen",
    "urllib.request.urlopen",
    "requests.get",
    "requests.post",
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "os.system",
    "ort.InferenceSession",
    "onnxruntime.InferenceSession",
    "tenancy.active_orgs",
    "tenancy.read_cursor",
    "tenancy.write_cursor",
    "redis_keys.beat",
    "redis_keys.tick_age_s",
    "db.active_orgs",
    "db.org_uuid",
    "db.org_settings",
}

#: Receiver -> methods that block on it. The receiver is any segment of the
#: dotted call chain, so ``rt.control.query`` and ``keyspace.redis.get`` match.
_BLOCKING_METHODS = {
    "tenant": {"query", "execute", "begin", "commit", "rollback"},
    "control": {"query", "execute", "begin", "commit", "rollback"},
    "conn": {"query", "execute", "begin", "commit", "rollback"},
    "cursor": {"execute", "fetchall", "fetchone"},
    "redis": {
        "get", "set", "setex", "delete", "exists", "incr", "incrby", "ping",
        "publish", "eval", "hget", "hset", "lpush", "lpop",
    },
    "keyspace": {
        "claim_idempotent", "try_acquire", "acquire_browser_slot", "release_browser_slot",
        "publish", "note_signal", "claim_job_lock", "release_job_lock", "record_ram_peak", "set_backoff",
    },
    "runner": {"run", "available", "available_memory_mb", "has_scope_mechanism", "assert_tier2_admissible"},
    "pin_index": {"open", "health", "lookup", "query", "close"},
    "gate": {"classify"},
    "session": {"run", "get_inputs"},
    "proc": {"communicate", "wait", "poll", "kill"},
}

#: Sync helpers defined in the worker: a direct call from async code blocks.
_BLOCKING_HELPERS = {"_tenant", "_settings_for", "_org_id", "_org_uuid", "_tier2_boot_state", "_close_runtime"}


def _chain(node: ast.AST) -> str:
    """Dotted text of a call target, treating a nested call as its function."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Call):
        parts.append(_chain(node.func))
    elif isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _blocking_kind(chain: str) -> str | None:
    if chain in _BLOCKING_TARGETS:
        return chain
    parts = chain.split(".")
    for index, part in enumerate(parts[:-1]):
        if parts[index + 1] in _BLOCKING_METHODS.get(part, ()):  # type: ignore[arg-type]
            return f"{part}.{parts[index + 1]}"
    if parts[-1] in _BLOCKING_HELPERS:
        return parts[-1]
    return None


class _LoopBlockScanner(ast.NodeVisitor):
    """Collect blocking calls made directly inside ``async def`` bodies.

    A correctly offloaded call appears as a *reference* (``to_thread(tenant.query, sql)``),
    never as a call, so every matching Call node is a violation.
    """

    def __init__(self) -> None:
        self.violations: list[tuple[int, str, str]] = []
        self._async_stack: list[str] = []

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._async_stack.append(node.name)
        self.generic_visit(node)
        self._async_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.generic_visit(node)  # sync helpers may block; only async bodies are the loop's

    def visit_Call(self, node: ast.Call) -> None:
        if self._async_stack:
            chain = _chain(node.func)
            kind = _blocking_kind(chain)
            if kind is not None:
                self.violations.append((node.lineno, kind, " > ".join(self._async_stack)))
        self.generic_visit(node)


def _scan(module: object) -> list[tuple[int, str, str]]:
    tree = ast.parse(inspect.getsource(module))
    scanner = _LoopBlockScanner()
    scanner.visit(tree)
    return scanner.violations


@pytest.mark.guard
@pytest.mark.parametrize("module", [agents, settings], ids=lambda m: m.__name__)
def test_no_sync_blocking_call_on_the_event_loop(module: object) -> None:
    violations = _scan(module)
    assert not violations, "\n".join(f"line {n}: {kind} in {where}" for n, kind, where in violations)


@pytest.mark.guard
def test_the_scanner_actually_sees_a_blocking_call() -> None:
    """Meta-check: a detector that never fires would pass the guard above vacuously."""
    tree = ast.parse(
        "import asyncio\n"
        "async def tick(rt):\n"
        "    rt.control.query('SELECT 1')\n"
        "    await asyncio.wait_for(rt.redis.get('k'), timeout=1)\n"
    )
    scanner = _LoopBlockScanner()
    scanner.visit(tree)
    kinds = {kind for _, kind, _ in scanner.violations}
    assert kinds == {"control.query", "redis.get"}


# --------------------------------------------------------------------------- #
# behavioural guard: a blocked sync call must not stop the loop
# --------------------------------------------------------------------------- #


async def _ticks_while_blocked(blocked: "threading.Event", entered: "threading.Event", work: object) -> int:
    """Start ``work``, hold its sync call blocked, and count loop turns meanwhile.

    The count is sampled from a plain thread, not from a coroutine: if the blocking
    call sits on the event loop, no coroutine (including this one) can run until it
    returns, and a loop-side sample would silently measure the time *after* the block.
    """
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    samples: list[int] = []

    def sample() -> None:
        if not entered.wait(5):
            return
        before = ticks
        time.sleep(0.2)  # wall clock: independent of the event loop
        samples.append(ticks - before)
        blocked.set()

    tick_task = asyncio.create_task(ticker())
    work_task = asyncio.create_task(work)  # type: ignore[arg-type]
    sampler = threading.Thread(target=sample)
    sampler.start()
    try:
        await asyncio.wait_for(work_task, timeout=10)
    finally:
        blocked.set()
        tick_task.cancel()
        sampler.join(timeout=5)
    assert samples, "the sync call was never reached"
    return samples[0]


@pytest.mark.tenancy
def test_sentinel_keeps_the_loop_turning_when_the_control_query_blocks(runtime) -> None:
    release = threading.Event()
    entered = threading.Event()
    original = runtime.control.query

    def blocking_query(sql: str, params: tuple = ()) -> list:
        if "organization_settings" in sql:
            entered.set()
            release.wait(5)
        return original(sql, params)

    runtime.control.query = blocking_query  # type: ignore[method-assign]

    ticks = run_job(_ticks_while_blocked(release, entered, agents.sentinel(ctx_for(runtime))))
    assert ticks >= 5, "the event loop was blocked by the synchronous control query"


@pytest.mark.tenancy
def test_fanout_keeps_the_loop_turning_when_listing_orgs_blocks(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    entered = threading.Event()

    def blocking_active_orgs(control: object, **kw: object) -> tuple[str, ...]:
        entered.set()
        release.wait(5)
        return (ORG_A,)

    monkeypatch.setattr(tenancy, "active_orgs", blocking_active_orgs)
    tick = settings.fanout("canary_probe")

    ticks = run_job(_ticks_while_blocked(release, entered, tick(ctx_for(runtime))))
    assert ticks >= 5, "the event loop was blocked by the synchronous tenant listing"


# --------------------------------------------------------------------------- #
# the control connection is per thread
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_thread_local_conn_never_shares_a_connection_across_threads() -> None:
    made: list[FakeConn] = []

    def factory() -> FakeConn:
        conn = FakeConn()
        made.append(conn)
        return conn

    conn = settings.ThreadLocalConn(factory)

    def use() -> None:
        conn.query("SELECT 1")

    threads = [threading.Thread(target=use) for _ in range(2)]
    for thread in threads:
        thread.start()
    conn.query("SELECT 1")  # the event loop's own connection
    for thread in threads:
        thread.join(timeout=5)

    assert len(made) == 3, "one connection per calling thread"
    assert len({id(c) for c in made}) == 3, "no two threads may share a DBAPI connection"
    assert all(len(c.statements) == 1 for c in made)

    conn.close()
    assert all(c.closed for c in made), "close() must close every thread's connection"
