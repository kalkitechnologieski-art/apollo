"""Subprocess execution under a hard memory ceiling.

Two laws, both physical rather than advisory:

1. **No shell, ever.** Every invocation is an argv *tuple* whose executable came
   from :data:`TOOL_ALLOWLIST`. Asking the spawner to interpret a command string is
   the one choice that turns "we parse untrusted web content" into "we run
   untrusted web content", so this module is the single choke point and it refuses.
2. **Nothing heavy runs unscoped.** The box is 2 cores / 6 GB with swap already
   full; a browser that grows without limit does not slow down, it OOM-kills
   mariadb or lead-engine (CONTRACT §7: ``MemoryMax=1100M`` on the Tier2 scope).
   ``systemd-run --scope`` is a cgroup the kernel enforces for us — cheaper and
   more reliable than any in-process watchdog we could write in Python.

If ``systemd-run`` is missing (a dev box, a container without the host cgroup),
the scoped tiers refuse instead of running unbounded. Failing closed costs a
tick; falling open costs the host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Final, Mapping, Sequence

from collectors import validate
from collectors.base import CostRecord, Outcome, redact_text

# --------------------------------------------------------------------------- #
# the numbers, and where they come from
# --------------------------------------------------------------------------- #

#: CONTRACT §7 resource law, verbatim. A Tier2 scope may not exceed this.
TIER2_MEMORY_MAX_MB: Final = 1100

#: The project's own build charter: no new workload starts unless >= 1.1 GB is
#: measured free, because the host has ~2.4 GB available of 6 GB and lead-engine
#: must survive us. Since a Tier2 scope is *permitted* to grow to exactly 1100 MB,
#: 1100 MB measured-available is the floor below which we refuse rather than
#: start a job whose ceiling equals the room we have.
TIER2_MEM_FLOOR_MB: Final = 1100

#: Tier1 renders in a second process for the same reason, but never holds a
#: logged-in session, so it gets a smaller share of a smaller risk.
TIER1_MEMORY_MAX_MB: Final = 420

#: Tier3 crawl farms fan out; the cap is what stops one site from eating the box.
TIER3_MEMORY_MAX_MB: Final = 700

#: CPU quota for a scoped burst. The box has 2 cores; the api gets 1.5 and mariadb
#: 1.0, so a browser taking both cores starves the control plane at exactly the
#: moment a human is looking at the console.
SCOPE_CPU_QUOTA: Final = "100%"

_OOM_EXIT_CODES: Final[frozenset[int]] = frozenset({137, -9})


class MemoryFloorRefused(RuntimeError):
    """Tier2 not started because measured available memory is under the floor."""

    def __init__(self, available_mb: int | None, floor_mb: int) -> None:
        self.available_mb = available_mb
        self.floor_mb = floor_mb
        super().__init__(
            f"tier2 refused: available_mb={available_mb if available_mb is not None else 'unknown'}"
            f" floor_mb={floor_mb}"
        )


class ScopeUnsupported(RuntimeError):
    """No cgroup mechanism here; the scoped tier will not run unbounded."""


# --------------------------------------------------------------------------- #
# executable allowlist
# --------------------------------------------------------------------------- #

#: Internal slot id -> executable basename. Tool names exist *only* here: they are
#: our instruments, not a reseller, and none of them may reach a user-visible
#: string. Everything above this layer speaks ``tool_id``.
TOOL_ALLOWLIST: Final[Mapping[str, str]] = {
    # tier1 render
    "render": "lp-render",
    # tier2 attested burst (dispatched to the second node, see tier2.py)
    "attest": "burst-attest",
    "driver": "burst-driver",
    "media_meta": "media-probe",
    # tier3 crawl farm
    "farm": "crawl-farm",
    "harvest": "harvest-daq",
    # enrichment arsenal
    "handle_sweep": "socid",
    "handle_sweep_b": "uscan",
    "profile_mirror": "mirror-prof",
    "graph_walk": "namint",
    "fingerprint": "blackbird",
    "presence_email": "presence-e",
    "presence_phone": "presence-p",
    "account_intel": "acct-intel",
    "numb_reverse": "numbrev",
    "phone_meta": "phonemeta",
    "web_crossmatch": "meta-search",
    "domain_harvest": "domain-harvest",
    # archival / utility
    "parquet_load": "duckdb",
}

#: tool_id -> the option tokens our call sites pass it. validate.argv treats an element
#: as a flag ONLY if it appears here, which is the counterpart of the executable
#: allowlist: the executable says what we may run, this says how we may call it. A shape
#: rule would not do — "--no-sandbox" is a well-formed long option and a catastrophic
#: thing to hand a browser if it arrived from page content. Adding an option at a call
#: site without adding it here fails closed: the run is refused at build time.
_ENRICH_FLAGS: Final[frozenset[str]] = frozenset(
    {"--target", "--username", "--region", "--json", "--timeout"})

TOOL_FLAGS: Final[Mapping[str, frozenset[str]]] = {
    "render": frozenset({"--dump", "--timeout"}),
    "attest": frozenset({"--url", "--org"}),
    # An empty set is not "any option is fine" — it means no call site passes options yet,
    # so the tool may be invoked with positional data only. First caller to want a flag
    # declares it here.
    "driver": frozenset(),
    "media_meta": frozenset({"--dump-json", "--no-download"}),
    "farm": frozenset(),
    "harvest": frozenset({"--domain", "--json", "--limit"}),
    "handle_sweep": _ENRICH_FLAGS,
    "handle_sweep_b": _ENRICH_FLAGS,
    "profile_mirror": _ENRICH_FLAGS,
    "graph_walk": _ENRICH_FLAGS,
    "fingerprint": _ENRICH_FLAGS,
    "presence_email": _ENRICH_FLAGS,
    "presence_phone": _ENRICH_FLAGS,
    "account_intel": _ENRICH_FLAGS,
    "numb_reverse": _ENRICH_FLAGS,
    "phone_meta": _ENRICH_FLAGS,
    "web_crossmatch": _ENRICH_FLAGS,
    "domain_harvest": _ENRICH_FLAGS,
    "parquet_load": frozenset(),
}

# Totality, checked at import: a tool id that drifts out of one table while staying in the
# other means either a tool nobody can call with its own options or a vocabulary entry for
# a binary we refuse to run. Both surface as a refusal at the worst possible hour.
assert set(TOOL_FLAGS) == set(TOOL_ALLOWLIST), (
    f"flag vocabulary and executable allowlist disagree: "
    f"{sorted(set(TOOL_FLAGS) ^ set(TOOL_ALLOWLIST))}")


class UnknownTool(KeyError):
    def __init__(self, tool_id: str) -> None:
        self.tool_id = tool_id
        super().__init__(f"tool id not in the allowlist: {tool_id!r}")


def resolve_executable(tool_id: str, *, which: Any = shutil.which) -> str:
    """tool_id -> absolute path. Raises rather than running anything else."""
    try:
        exe = TOOL_ALLOWLIST[tool_id]
    except KeyError as exc:
        raise UnknownTool(str(tool_id)) from exc
    # validate.argv_value on the name too: an allowlist entry is trusted, but the
    # lookup must not be reachable with a crafted id like "../bin/sh".
    validate.argv_value(exe, field="executable")
    path = which(exe)
    if not path:
        raise FileNotFoundError(exe)
    return path


# --------------------------------------------------------------------------- #
# memory measurement
# --------------------------------------------------------------------------- #


def read_mem_available_mb(meminfo_path: str = "/proc/meminfo") -> int | None:
    """MemAvailable in MB, or ``None`` when this platform does not tell us.

    MemAvailable (not MemFree) is the honest number: reclaimable page cache is
    ours to use. On a 6 GB box the difference between the two is several hundred
    MB, which is the difference between running a burst and refusing one.
    """
    try:
        with open(meminfo_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb // 1024
    except OSError:
        return None
    except (IndexError, ValueError):
        return None
    return None


def peak_rss_mb_of(pid: int, proc_root: str = "/proc") -> int | None:
    try:
        with open(f"{proc_root}/{pid}/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except (OSError, IndexError, ValueError):
        return None
    return None


def oom_killed_events(cgroup_dir: str = "/sys/fs/cgroup") -> int | None:
    """Host-wide oom_kill counter delta, when the kernel exposes it."""
    for candidate in (f"{cgroup_dir}/memory.events", f"{cgroup_dir}/memory.events.local"):
        try:
            with open(candidate, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("oom_kill"):
                        return int(line.split()[1])
        except (OSError, IndexError, ValueError):
            continue
    return None


# --------------------------------------------------------------------------- #
# argv construction (pure — this is what the tests assert on)
# --------------------------------------------------------------------------- #


def build_scope_argv(
    tool_id: str,
    args: Sequence[Any],
    *,
    memory_max_mb: int,
    exe_path: str | None = None,
    property_overrides: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """`systemd-run --scope -p MemoryMax=... -p CPUQuota=... <exe> <args...>`.

    ``--scope`` (not ``--unit``) matters: the scope dies with us, so an orphaned
    renderer cannot outlive the job and keep 900 MB hostage between ticks.
    """
    validate.bounded_int(memory_max_mb, lo=64, hi=4096, field="memory_max_mb")
    path = exe_path or resolve_executable(tool_id)
    parts: list[str] = [
        "systemd-run",
        "--quiet",
        "--scope",
        "-p",
        f"MemoryMax={int(memory_max_mb)}M",
        "-p",
        f"CPUQuota={SCOPE_CPU_QUOTA}",
        "-p",
        "OOMPolicy=kill",
    ]
    for key, value in (property_overrides or {}).items():
        if key not in {"TaskMax", "MemorySwapMax", "Nice", "IOSchedulingClass"}:
            raise ValueError(f"scope property not permitted: {key!r}")
        parts += ["-p", f"{key}={validate.argv_value(value, field='scope_prop')}"]
    parts += ["--"]
    parts += list(validate.argv(path, args, flags=TOOL_FLAGS[tool_id]))
    return tuple(parts)


def build_plain_argv(tool_id: str, args: Sequence[Any], *, exe_path: str | None = None) -> tuple[str, ...]:
    """Unscoped argv, for Tier0 helpers only (no browser, no login)."""
    return tuple(validate.argv(exe_path or resolve_executable(tool_id), args,
                               flags=TOOL_FLAGS[tool_id]))


# --------------------------------------------------------------------------- #
# results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ToolRun:
    tool_id: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    peak_rss_mb: int = 0
    scoped: bool = False
    sniped_oom: bool = False
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.sniped_oom

    def cost(self, tool_calls: int = 1) -> CostRecord:
        return CostRecord(
            elapsed_ms=self.duration_ms,
            tool_calls=tool_calls,
            ram_peak_mb=self.peak_rss_mb,
            bytes_out=len(self.stdout.encode("utf-8", "ignore")),
        )

    def safe_tail(self, limit: int = 200) -> str:
        return redact_text((self.stderr or self.stdout).strip()[-limit:])


# --------------------------------------------------------------------------- #
# the runner
# --------------------------------------------------------------------------- #


class _PeakSampler(threading.Thread):
    """Poll the child's RSS so we have a number for ``ram_peak_mb``.

    cgroups give us the *limit*; only sampling gives us the truth we archive.
    100 ms is fine on 2 cores: 10 reads/s of a 300-byte proc file is noise
    compared to the render itself, and a coarser interval under-reports spikes
    that are exactly the ones we care about.
    """

    def __init__(self, pid: int, interval: float = 0.1, reader: Any = None) -> None:
        super().__init__(daemon=True, name="peak-rss")
        self._pid = pid
        self._interval = interval
        self._reader = reader or peak_rss_mb_of
        self._stop = threading.Event()
        self.peak_mb = 0
        self.samples = 0

    def run(self) -> None:  # pragma: no cover - exercised via run_tool with a fake reader
        while not self._stop.is_set():
            value = self._reader(self._pid)
            if value:
                self.peak_mb = max(self.peak_mb, int(value))
                self.samples += 1
            self._stop.wait(self._interval)

    def stop(self) -> None:
        self._stop.set()


@dataclass(slots=True)
class ToolRunner:
    """Everything a tier may execute, in one auditable place.

    ``spawn`` is injectable so tests never touch a real process; the production
    default is :func:`subprocess.run` with argv lists and no shell.
    """

    allowed_tools: frozenset[str] = frozenset(TOOL_ALLOWLIST)
    mem_floor_mb: int = TIER2_MEM_FLOOR_MB
    mem_max_tier2_mb: int = TIER2_MEMORY_MAX_MB
    meminfo_path: str = "/proc/meminfo"
    spawn: Any = None
    sampler: Any = None
    #: PATH lookup seam, injectable for the same reason ``spawn`` is: a unit test that
    #: resolves against the real host only passes on a box with the Tier tools installed,
    #: and a test that fails on a clean machine is evidence of nothing. ``None`` means
    #: "look it up now". The lookup is late-bound on purpose: a dataclass default captures
    #: the function object at class-creation time, so a test that monkeypatches
    #: ``collectors.memory.shutil.which`` would be patching something no instance calls.
    which: Any = None
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    clock: Any = time.monotonic
    last_error: str = ""

    # -- availability ------------------------------------------------------- #

    def _find(self, name: str, path: Any = None) -> str | None:
        # `path` is keyword because in modern CPython that is the only way to pass it:
        # shutil.which(cmd, mode, check_aliases, *, path) makes the second POSITIONAL the
        # executable mode, so a positional PATH arrives there and the lookup dies inside
        # _win_path_needs_curdir instead of finding nothing.
        return (self.which or shutil.which)(name, path=path if path is not None else self.env.get("PATH"))

    def has_scope_mechanism(self) -> bool:
        return self._find("systemd-run") is not None

    def available(self, tool_id: str) -> bool:
        if tool_id not in self.allowed_tools:
            return False
        try:
            resolve_executable(tool_id, which=self._find)
        except (UnknownTool, FileNotFoundError, validate.UnsafeInput):
            return False
        return True

    def available_memory_mb(self) -> int | None:
        return read_mem_available_mb(self.meminfo_path)

    def assert_tier2_admissible(self) -> int:
        """Refuse before we fork. Returns the measured available MB.

        Unknown is treated as *insufficient*: on a box this thin, guessing is
        the difference between a tick and a hard reset.
        """
        avail = self.available_memory_mb()
        if avail is None or avail < self.mem_floor_mb:
            raise MemoryFloorRefused(avail, self.mem_floor_mb)
        return avail

    # -- execution ---------------------------------------------------------- #

    def run_tool(
        self,
        tool_id: str,
        args: Sequence[Any],
        *,
        tier: int = 0,
        timeout_s: float = 120.0,
        scoped: bool | None = None,
        max_output_bytes: int = 2_000_000,
    ) -> ToolRun:
        """Run an allowlisted tool and report peak RSS + whether the cgroup sniped it.

        ``scoped`` defaults to True for any tier that can touch a browser, and
        *cannot* be turned off there — that is the whole point of the module.
        """
        self.last_error = ""
        if tool_id not in self.allowed_tools or tool_id not in TOOL_ALLOWLIST:
            # UnknownTool is a refusal, not a crash: the caller records it as
            # UNAVAILABLE and degrades one tier.
            self.last_error = f"tool {tool_id!r} is not allowlisted"
            raise UnknownTool(tool_id)
        try:
            exe_path = resolve_executable(tool_id, which=self._find)
        except FileNotFoundError:
            self.last_error = "runtime unavailable"
            raise
        except validate.UnsafeInput:
            self.last_error = "allowlist entry malformed"
            raise

        must_scope = tier >= 1
        # A scoped tier cannot opt out. The earlier form honoured a caller's
        # ``scoped=False`` and turned the guarantee into a convention; on this box a
        # convention is what a browser escapes through.
        use_scope = True if must_scope else (bool(scoped) and self.has_scope_mechanism())
        if must_scope and not self.has_scope_mechanism():
            self.last_error = "scope mechanism unsupported on this host"
            raise ScopeUnsupported("systemd-run is unavailable; a memory-heavy tier will not run unbounded")
        if use_scope:
            validate.bounded_int(tier, lo=0, hi=3, field="tier")
            if tier == 2:
                self.assert_tier2_admissible()
            ceiling = self.mem_max_tier2_mb if tier == 2 else (
                TIER3_MEMORY_MAX_MB if tier == 3 else TIER1_MEMORY_MAX_MB
            )
            argv = build_scope_argv(tool_id, args, memory_max_mb=ceiling, exe_path=exe_path)
        else:
            argv = build_plain_argv(tool_id, args, exe_path=exe_path)

        # Defence in depth: whatever the builders above did, no element is a shell
        # string and no element arrived unvalidated.
        if not isinstance(argv, tuple) or any(not isinstance(a, str) for a in argv):
            self.last_error = "argv construction invariant violated"
            raise ScopeUnsupported("argv must be a tuple of str")

        started = self.clock()
        spawn = self.spawn or self._default_spawn(max_output_bytes)
        try:
            completed = spawn(list(argv), timeout_s, use_scope)
        except FileNotFoundError:
            self.last_error = "runtime unavailable"
            raise
        except subprocess.TimeoutExpired:
            # A timeout is our budget firing, not the kernel's. Not an OOM.
            self.last_error = "timeout"
            return ToolRun(
                tool_id=tool_id,
                exit_code=124,
                peak_rss_mb=0,
                scoped=use_scope,
                sniped_oom=False,
                duration_ms=int((self.clock() - started) * 1000),
            )
        except OSError as exc:
            self.last_error = f"spawn refused: {type(exc).__name__}"
            return ToolRun(
                tool_id=tool_id,
                exit_code=-1,
                stderr=redact_text(str(exc))[:400],
                scoped=use_scope,
                duration_ms=int((self.clock() - started) * 1000),
            )

        duration_ms = int((self.clock() - started) * 1000)
        code = int(getattr(completed, "returncode", -1))
        peak = int(getattr(completed, "peak_rss_mb", 0) or 0)
        stdout = self._decode(getattr(completed, "stdout", b""))[: max_output_bytes // 2]
        stderr = self._decode(getattr(completed, "stderr", b""))[: 64_000]
        # 137 / -9 is the cgroup killing us. Exit 1 alone is the tool's own opinion.
        sniped = code in _OOM_EXIT_CODES or "Killed" in stderr[-400:]
        return ToolRun(
            tool_id=tool_id,
            exit_code=code,
            stdout=stdout,
            stderr=stderr,
            peak_rss_mb=max(peak, 0),
            scoped=use_scope,
            sniped_oom=bool(sniped),
            duration_ms=duration_ms,
        )

    def outcome_for(self, run: ToolRun) -> Outcome:
        """Map a process result onto the waterfall's shared vocabulary."""
        if run.sniped_oom:
            return Outcome.MEMORY
        if run.exit_code == 0:
            return Outcome.OK
        if run.exit_code in (6, 22):  # the two curl-ish "server said no" codes
            return Outcome.BLOCKED
        if run.exit_code == 124:
            return Outcome.THROTTLED
        return Outcome.FAILED

    # -- internals ---------------------------------------------------------- #

    def _default_spawn(self, max_output_bytes: int) -> Any:
        sampler_reader = self.sampler

        def _spawn(argv_list: list[str], timeout_s: float, use_scope: bool) -> Any:
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell, allowlisted exe
                argv_list,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                env=dict(self.env),
            )
            peak = 0
            stop = threading.Event()

            def _sample() -> None:
                nonlocal peak
                reader = sampler_reader or peak_rss_mb_of
                while not stop.is_set():
                    value = reader(proc.pid)
                    if value:
                        peak = max(peak, int(value))
                    stop.wait(0.1)

            watcher = threading.Thread(target=_sample, daemon=True)
            watcher.start()
            try:
                out, err = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
                stop.set()
                watcher.join(timeout=0.5)
                setattr(proc, "peak_rss_mb", peak)
                raise
            stop.set()
            watcher.join(timeout=0.5)
            setattr(proc, "peak_rss_mb", peak)
            # Cap retained output: a crawl dumping 400 MB into a pipe into a
            # container with 260 MB of memory is a self-inflicted incident.
            if out and len(out) > max_output_bytes:
                out = out[-max_output_bytes:]
            return subprocess.CompletedProcess(argv_list, proc.returncode, out, err)

        return _spawn

    @staticmethod
    def _decode(raw: Any) -> str:
        if raw is None:
            return ""
        if isinstance(raw, bytes):
            return raw.decode("utf-8", "replace")
        return str(raw)


#: One runner per worker process. Cheap, stateless apart from ``last_error``.
DEFAULT_RUNNER = ToolRunner()
