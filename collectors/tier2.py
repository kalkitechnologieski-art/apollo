"""Tier2 — logged-in burst. ~10% of rows, and **OFF until the owner turns it on**.

Read this before enabling it. Everything below is real capability, which is why the
default is closed:

* **Terms of service.** Every consumer platform's terms prohibit automated access
  through anything other than their official API, and most prohibit account sharing
  and scripted browsing outright. A logged-in burst is, by construction, a breach of
  the platform's terms. Robots.txt is not the relevant document here.
* **Account-ban risk is the client's, not ours.** The session being used belongs to a
  client org. A ban destroys a business's ability to answer its own customers, and
  no amount of lead volume we generate repays that. So the opt-in is per-org and
  explicit, and the browser slot is *one at a time* — a burst that overlaps itself is
  the behavioural signature their abuse detection looks for.
* **Memory.** A real browser engine plus a page is 400-900 MB. On a 2-core / 6 GB host
  with swap full, that is the difference between a tick and an OOM that takes mariadb
  with it. Hence: cgroup scope, ``MemoryMax=1100M``, and a refusal below 1100 MB
  measured-available before we fork.
* **Location.** Per CONTRACT, Tier2 physically runs on the second node, reached over
  a **private address only**. Two reasons: the workstation has the RAM headroom the
  VPS does not, and the residential/office egress IP is what makes a logged-in session
  look like its owner. A public hop would send that org's cookies over the open
  internet — ``_assert_private`` refuses such a target even if config names one.

Nothing in this module can send. The burst returns page state; outbox is a table the
api owns.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from collectors import sessions, validate
from collectors.base import (
    TIER0,
    TIER1,
    TIER2,
    CollectContext,
    CollectRequest,
    CollectResult,
    CostRecord,
    Outcome,
)
from collectors.http import item_from
from collectors.memory import (
    TIER2_MEM_FLOOR_MB,
    TIER2_MEMORY_MAX_MB,
    MemoryFloorRefused,
    ScopeUnsupported,
    UnknownTool,
)
from collectors.tier0 import extract_article
from collectors.tier1 import Tier1

#: The switch. Off. An org additionally needs ``tier2_optin`` in its settings, so a
#: single forgotten env var on the host cannot start using a client's account.
TIER2_ENABLED_DEFAULT: bool = False

#: One logged-in session at a time, network-wide per org. 260 s outlives a normal
#: burst (~90 s) with room for a slow page, and expires on a crashed worker so a
#: dead process can never hold the account hostage past ~4 minutes.
BROWSER_SLOT_TTL_S: int = 260


class SlotGrant(Protocol):
    def release(self) -> None: ...


@dataclass(slots=True)
class SlotHandle:
    """Release-once wrapper around the Redis browser lock."""

    token: str
    _release: Any
    released: bool = False

    def release(self) -> None:
        if not self.released:
            self.released = True
            self._release()


@dataclass(slots=True)
class NodeBClient:
    """Dispatch a burst to the second node over the private link.

    The endpoint returns a rendered document; it never receives a cookie. The
    session lives on the node, and what crosses the wire is page text — that is the
    whole design, and why a public address is a hard refusal rather than a warning.
    """

    base_url: str = ""
    transport: Any = None
    timeout_s: float = 45.0
    resolver: Any = None
    last_error: str = ""

    def configured(self) -> bool:
        return bool(self.base_url)

    def assert_reachable_target(self) -> str:
        """Validate the host, and if it is a literal address, that it is private."""
        if not self.base_url:
            raise ScopeUnsupported("second node endpoint not configured")
        host = validate.private_host(_host_of(self.base_url))
        resolver = self.resolver or socket.getaddrinfo
        try:
            infos = resolver(host, 0)
        except OSError as exc:
            raise ScopeUnsupported("second node target does not resolve") from exc
        for info in infos:
            addr = info[4][0]
            try:
                validate.private_host(addr)
            except validate.UnsafeInput as exc:
                # A hostname that resolves to a public IP is the bypass we are
                # defending against, so this is fatal, not advisory.
                raise ScopeUnsupported("second node resolves to a public address") from exc
        return host

    def burst(self, tool_id: str, args: Mapping[str, Any]) -> tuple[int, str]:
        """Ask the node to run one scoped burst. Returns (status, body)."""
        if self.transport is None:
            raise ScopeUnsupported("no dispatch transport")
        self.assert_reachable_target()
        safe_args = {
            str(k)[:32]: validate.argv_value(v, field=str(k)[:32]) for k, v in list(args.items())[:12]
        }
        return self.transport(self.base_url.rstrip("/") + "/burst", tool_id, safe_args, self.timeout_s)


@dataclass(frozen=True, slots=True)
class Tier2:
    tier: int = TIER2

    def enabled_for(self, req: CollectRequest, ctx: CollectContext) -> tuple[bool, str]:
        """Two switches, both required: host capability and the org's own consent."""
        host_flag = bool(ctx.settings.get("tier2_enabled", TIER2_ENABLED_DEFAULT))
        org_flag = bool(ctx.settings.get("tier2_org_optin", False))
        if not host_flag:
            return False, "disabled_by_default"
        if not org_flag:
            return False, "org_optin_absent"
        return True, ""

    def collect(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        on, why = self.enabled_for(req, ctx)
        if not on:
            # DENIED (our own posture refused) rather than FAILED: nothing went wrong,
            # and the reason must survive into the job row so the owner can see the
            # exact switch that would have changed the outcome.
            return self._result(req, Outcome.DENIED, reason=why, degrade_to=TIER1)

        runner = ctx.tools
        # ---- memory gate: measured, before any fork ------------------------ #
        if runner is not None:
            try:
                runner.assert_tier2_admissible()
            except MemoryFloorRefused as exc:
                ctx.note("tier2_refused_memory", available_mb=exc.available_mb, floor_mb=exc.floor_mb)
                return self._result(
                    req, Outcome.MEMORY, reason=f"below_floor:{exc.available_mb}", degrade_to=TIER1
                )
            if not runner.has_scope_mechanism():
                return self._result(req, Outcome.UNAVAILABLE, reason="scope_unsupported", degrade_to=TIER1)

        # ---- optional platform-session preflight ---------------------------- #
        # Wired by the worker only when this org has handed over a session
        # (ctx.state["platform_sessions"]). Absent means the tier behaves exactly as
        # before: no canary request, no budget, no extra lock. Present means the
        # session layer gets the first word and the last: its single-flight lease
        # spans the burst, and a canary challenge refuses the run before a browser is
        # forked. The policy module cannot send anything; the probe is a GET.
        guard = ctx.state.get("platform_sessions")
        lease: sessions.SessionLease | None = None
        if guard is not None:
            probe = (
                sessions.HttpCanaryProbe(ctx.http, req.org8, req.platform)
                if ctx.http is not None
                else None
            )
            verdict = guard.preflight(req.org8, req.platform, probe)
            if not verdict.allowed:
                ctx.note(
                    "tier2_session_refused",
                    reason=verdict.reason,
                    retry_after_s=verdict.retry_after_s,
                )
                return self._result(
                    req, Outcome.DENIED, reason=f"session_{verdict.reason}", degrade_to=TIER1
                )
            lease = verdict.lease
        try:
            # ---- one session at a time ------------------------------------- #
            # The bridge is supplied by the worker (Redis SET NX EX 260). Its absence is a
            # wiring bug, and the safe reading of a wiring bug on a client's own account is to
            # refuse: concurrent bursts on one logged-in session is how an account gets
            # restricted, which is the outcome this tier exists to avoid.
            slot = ctx.state.get("browser_slot")
            if slot is None:
                ctx.note("tier2_refused_no_slot_bridge")
                return self._result(req, Outcome.DENIED, reason="browser_slot_unwired", degrade_to=TIER1)
            token = slot.acquire(req.org8, ttl_s=BROWSER_SLOT_TTL_S)
            if not token:
                return self._result(req, Outcome.DENIED, reason="browser_slot_held", degrade_to=TIER1)
            handle = SlotHandle(token=token, _release=lambda: slot.release(req.org8, token))
            try:
                return self._run_burst(req, ctx, runner, handle, lease)
            finally:
                handle.release()
        finally:
            if lease is not None:
                lease.release()

    # ------------------------------------------------------------------ #

    def _run_burst(
        self,
        req: CollectRequest,
        ctx: CollectContext,
        runner: Any,
        handle: SlotHandle | None,
        lease: sessions.SessionLease | None = None,
    ) -> CollectResult:
        node: NodeBClient | None = ctx.settings.get("node_b")
        if node is None or not node.configured():
            # The node owns the logged-in session, so its absence is normally terminal for
            # this tier. The one supported exception is a host that *is* the second node:
            # same image, local browser, and the burst then runs in this process's own
            # cgroup scope. That switch is off by default and, when on, still cannot
            # execute unscoped — run_tool(tier=2) builds the MemoryMax argv or raises.
            if ctx.settings.get("tier2_local_executor", False) and runner is not None:
                return self._run_local(req, ctx, runner, handle, lease)
            return self._result(req, Outcome.UNAVAILABLE, reason="second_node_absent", degrade_to=TIER1)
        grant = ctx.limiter.try_acquire(req.org8, req.platform)
        if not grant.allowed:
            return self._result(req, Outcome.DENIED, reason=grant.reason or "cap_exhausted", degrade_to=TIER1)
        try:
            url = validate.http_url(req.seed_url or req.target)
        except validate.UnsafeInput as exc:
            return self._result(req, Outcome.UNSAFE, reason=f"unsafe_input:{exc.field}", degrade_to=TIER1)

        started = time.monotonic()
        try:
            status, body = node.burst("attest", {"url": url, "org": validate.org8(req.org8)})
        except (ScopeUnsupported, validate.UnsafeInput, OSError) as exc:
            ctx.note("tier2_dispatch_refused", kind=type(exc).__name__)
            return self._result(req, Outcome.UNAVAILABLE, reason="dispatch_refused", degrade_to=TIER1)
        cost = CostRecord(elapsed_ms=int((time.monotonic() - started) * 1000), requests=1)

        if status == 137 or status == -9:
            # The node's cgroup sniped the burst. Same contract as a local OOM:
            # not dropped, retried one tier cheaper.
            return self._result(req, Outcome.MEMORY, reason="scoped_kill", degrade_to=TIER1, cost=cost)
        if status == 429:
            if lease is not None:
                lease.note_challenge("http_429")
            return self._result(req, Outcome.THROTTLED, reason="throttled:429", degrade_to=TIER1, cost=cost)
        if status >= 400:
            if status in (401, 403) and lease is not None:
                lease.note_challenge(f"http_{status}")
            return self._result(req, Outcome.BLOCKED, reason=f"burst_status_{status}", degrade_to=TIER1, cost=cost)

        document = _burst_document(body)
        if not document:
            return self._result(req, Outcome.FAILED, reason="burst_unparseable", degrade_to=TIER1, cost=cost)
        title, text = extract_article(document)
        comments = _burst_comment_count(body)
        if not text and comments is None:
            return self._result(req, Outcome.EMPTY, reason="wall_not_content", degrade_to=TIER1, cost=cost)
        delta = Tier1.comment_delta(comments, req.prior.get("comment_count"))
        item = item_from(
            platform=req.platform,
            handle=validate.free_text(req.target, max_len=80) or "burst",
            display_name=title,
            text=text,
            source_url=url,
            comment_count=comments,
            meta={"has_conversation": bool(delta and delta >= 1), "attested": True},
        )
        peak = _burst_peak_mb(body, fallback=TIER2_MEMORY_MAX_MB)
        return CollectResult(
            org8=req.org8,
            tier=TIER2,
            platform=req.platform,
            source_kind="attested",
            outcome=Outcome.OK,
            items=(item,),
            reason="",
            cost=cost.plus(CostRecord(ram_peak_mb=peak)),
            degrade_to=None,
            observed={"comment_delta": delta, "ram_peak_mb": peak, "slot": bool(handle)},
        )

    def _run_local(
        self,
        req: CollectRequest,
        ctx: CollectContext,
        runner: Any,
        handle: SlotHandle | None,
        lease: sessions.SessionLease | None = None,
    ) -> CollectResult:
        """A scoped, in-process burst. Identical record out, whatever path executed it."""
        grant = ctx.limiter.try_acquire(req.org8, req.platform)
        if not grant.allowed:
            return self._result(req, Outcome.DENIED, reason=grant.reason or "cap_exhausted", degrade_to=TIER1)
        try:
            url = validate.http_url(req.seed_url or req.target)
        except validate.UnsafeInput as exc:
            return self._result(req, Outcome.UNSAFE, reason=f"unsafe_input:{exc.field}", degrade_to=TIER1)
        started = time.monotonic()
        try:
            # tier=2 is not a hint: memory.run_tool refuses to build an unscoped argv for
            # it, refuses below the measured floor, and raises if the host has no cgroup.
            run = runner.run_tool("attest", ["--url", url, "--org", validate.org8(req.org8)], tier=2)
        except (UnknownTool, ScopeUnsupported) as exc:
            grant.refund()
            ctx.note("tier2_local_refused", kind=type(exc).__name__)
            return self._result(req, Outcome.UNAVAILABLE, reason="local_scope_refused", degrade_to=TIER1)
        except MemoryFloorRefused as exc:
            grant.refund()
            ctx.note("tier2_refused_memory", available_mb=exc.available_mb, floor_mb=exc.floor_mb)
            return self._result(req, Outcome.MEMORY, reason=f"below_floor:{exc.available_mb}", degrade_to=TIER1)
        except FileNotFoundError:
            grant.refund()
            return self._result(req, Outcome.UNAVAILABLE, reason="runtime_absent", degrade_to=TIER1)
        except OSError as exc:
            ctx.note("tier2_local_error", kind=type(exc).__name__)
            return self._result(req, Outcome.FAILED, reason="local_spawn_error", degrade_to=TIER1)
        cost = CostRecord(
            elapsed_ms=int((time.monotonic() - started) * 1000), requests=1, tool_calls=1,
            ram_peak_mb=int(run.peak_rss_mb or 0),
        )
        outcome = runner.outcome_for(run)
        if outcome is Outcome.MEMORY:
            # Sniped by our own cgroup: the job is re-tiered, never discarded.
            return self._result(req, Outcome.MEMORY, reason="scoped_kill", degrade_to=TIER1, cost=cost)
        if outcome is Outcome.THROTTLED:
            if lease is not None:
                lease.note_challenge("local_throttled")
            return self._result(req, Outcome.THROTTLED, reason="timeout_budget", degrade_to=TIER1, cost=cost)
        if outcome is not Outcome.OK:
            return self._result(req, outcome, reason=f"local_{outcome.value}", degrade_to=TIER1, cost=cost)

        document = _burst_document(run.stdout)
        if not document:
            return self._result(req, Outcome.FAILED, reason="burst_unparseable", degrade_to=TIER1, cost=cost)
        title, text = extract_article(document)
        comments = _burst_comment_count(run.stdout)
        if not text and comments is None:
            return self._result(req, Outcome.EMPTY, reason="wall_not_content", degrade_to=TIER1, cost=cost)
        delta = Tier1.comment_delta(comments, req.prior.get("comment_count"))
        item = item_from(
            platform=req.platform,
            handle=validate.free_text(req.target, max_len=80) or "burst",
            display_name=title,
            text=text,
            source_url=url,
            comment_count=comments,
            meta={"has_conversation": bool(delta and delta >= 1), "attested": True},
        )
        peak = int(run.peak_rss_mb) or _burst_peak_mb(run.stdout, fallback=TIER2_MEMORY_MAX_MB)
        return CollectResult(
            org8=req.org8,
            tier=TIER2,
            platform=req.platform,
            source_kind="attested",
            outcome=Outcome.OK,
            items=(item,),
            reason="",
            cost=cost.plus(CostRecord(ram_peak_mb=peak)),
            degrade_to=None,
            observed={"comment_delta": delta, "ram_peak_mb": peak, "slot": bool(handle), "local": True},
        )

    def _result(
        self,
        req: CollectRequest,
        outcome: Outcome,
        *,
        reason: str = "",
        degrade_to: int | None = None,
        cost: CostRecord | None = None,
    ) -> CollectResult:
        return CollectResult(
            org8=req.org8,
            tier=TIER2,
            platform=req.platform,
            source_kind="attested",
            outcome=outcome,
            reason=reason[:200],
            cost=cost or CostRecord(),
            degrade_to=degrade_to,
        )


# --------------------------------------------------------------------------- #
# burst payload parsing (the node returns JSON; a raw document is also accepted)
# --------------------------------------------------------------------------- #


def _burst_json(body: str) -> Mapping[str, Any]:
    try:
        data = json.loads(body or "{}")
        return data if isinstance(data, Mapping) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def _burst_document(body: str) -> str:
    data = _burst_json(body)
    return str(data.get("document") or data.get("html") or body or "")


def _burst_comment_count(body: str) -> int | None:
    data = _burst_json(body)
    raw = data.get("comment_count")
    if isinstance(raw, int):
        return raw
    from collectors.http import extract_comment_count

    return extract_comment_count(_burst_document(body))


def _burst_peak_mb(body: str, *, fallback: int) -> int:
    data = _burst_json(body)
    try:
        return max(0, int(data.get("peak_rss_mb", 0))) or fallback
    except (TypeError, ValueError):
        return fallback


def _host_of(url: str) -> str:
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    host, _, _ = rest.partition("/")
    return host.rsplit(":", 1)[0] if _maybe_port(host) else host


def _maybe_port(host: str) -> bool:
    tail = host.rpartition(":")[2]
    return bool(tail) and tail.isdigit()


def is_private_address(value: str) -> bool:
    """Public helper the worker uses to validate config before Tier2 ever runs."""
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(addr.is_private)


TIER2_COLLECTOR = Tier2()
collect = TIER2_COLLECTOR.collect

#: Exposed so a test and the canary probe can assert the ceiling actually used.
MEMORY_CEILING_MB = TIER2_MEMORY_MAX_MB
MEMORY_FLOOR_MB = TIER2_MEM_FLOOR_MB
#: A Tier2 row is never lost: an OOM or a refused scope sends it one step cheaper.
FALLBACK_TIER_ON_OOM = TIER1
