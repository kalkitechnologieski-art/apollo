"""Common shapes for the four collection tiers.

The waterfall is a *cost* ladder, not a preference ladder. Tier0 is the cheapest
work the box can do (no browser, no login, no cookie). Tier3 is the most
expensive. Because every tier returns the same :class:`CollectResult` and stamps
the same provenance record, a lead's lineage reads identically whether a JSON
API produced it in the worker container or a logged-in burst produced it on the
second node.

Nothing here sends, posts or spends. The Tap Law lives in the api (CONTRACT §8.1)
and there is deliberately no outbox import anywhere in this package.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping, Protocol, Sequence

TIER0: int = 0
TIER1: int = 1
TIER2: int = 2
TIER3: int = 3

ALL_TIERS: tuple[int, ...] = (TIER0, TIER1, TIER2, TIER3)

# Neutral labels. These strings are what a job row and the console see; the
# underlying software names stay inside the executable allowlist (memory.py).
_TIER_LABELS: dict[int, str] = {
    TIER0: "direct",
    TIER1: "rendered",
    TIER2: "attested",
    TIER3: "crawled",
}


def tier_label(tier: int) -> str:
    try:
        return _TIER_LABELS[int(tier)]
    except (KeyError, ValueError, TypeError) as exc:  # a bad tier is a bug, not data
        raise ValueError(f"unknown collection tier: {tier!r}") from exc


def next_tier_down(tier: int) -> int:
    """Cheaper tier to retry on.

    Tier2 is the only tier that is *physically* bounded by memory, so falling
    back from it means falling to Tier1 (rendered, in-container, no login).
    Tier3 is the crawl farm: it falls back to Tier2 only when Tier2 is enabled,
    otherwise straight to Tier1 — that decision belongs to the caller, which
    knows the org's opt-ins, so we return the naive step and let the caller
    short-circuit.
    """
    if tier <= TIER0:
        return TIER0
    return tier - 1


class Outcome(str, Enum):
    """Machine-readable result of one tier attempt. Never free text."""

    OK = "ok"                      # items collected
    EMPTY = "empty"                # ran clean, nothing new (a legit answer)
    THROTTLED = "throttled"        # platform said slow down; backoff recorded
    BLOCKED = "blocked"            # 403/login-wall/consent wall
    DENIED = "denied"              # our own cap/lock/ToS posture refused the call
    UNAVAILABLE = "unavailable"    # runtime dep or executable missing -> degrade
    UNSAFE = "unsafe"              # input failed validation -> refused, not run
    MEMORY = "memory"              # cgroup sniped it -> retry one tier cheaper
    FAILED = "failed"              # anything else; reason token required


@dataclass(frozen=True, slots=True)
class CostRecord:
    """What this attempt actually cost. Enrichment records this per hop.

    ``ram_peak_mb`` is 0 for in-process work: only scoped subprocesses get a
    real peak, and a 0 there means "not measured", never "used nothing".
    """

    elapsed_ms: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    requests: int = 0
    tool_calls: int = 0
    ram_peak_mb: int = 0

    def plus(self, other: "CostRecord") -> "CostRecord":
        return CostRecord(
            elapsed_ms=self.elapsed_ms + other.elapsed_ms,
            bytes_in=self.bytes_in + other.bytes_in,
            bytes_out=self.bytes_out + other.bytes_out,
            requests=self.requests + other.requests,
            tool_calls=self.tool_calls + other.tool_calls,
            ram_peak_mb=max(self.ram_peak_mb, other.ram_peak_mb),
        )


_CONTACT_KEYS: frozenset[str] = frozenset(
    {"phone", "mobile", "whatsapp", "email", "contact", "address", "dob"}
)

_PHONEISH = re.compile(r"(\+?\d[\d \-().]{6,}\d)")
_SENSITIVE_KV = re.compile(
    r"(?i)\b(token|secret|api[_-]?key|password|passwd|cookie|authorization|session)\b\s*[:=]\s*\S+"
)


def mask_phone(value: str) -> str:
    """`+919876543210` -> `+91*****3210`.

    Phone numbers are the single most dangerous thing to put in a log line on a
    box whose logs get shipped: it is personal data, and it is also the key a
    competitor could use to reconstruct our whole lead set.
    """
    digits = re.sub(r"\D", "", value)
    if len(digits) < 6:
        return "*" * min(len(value), 10)
    prefix = value[:1] if value.startswith("+") else ""
    return f"{prefix}{'*' * (len(digits) - 6)}{digits[-4:]}"


def redact_text(text: str) -> str:
    """Last-line defence for any string that may reach a log or an exception."""
    if not text:
        return text
    out = _SENSITIVE_KV.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    out = _PHONEISH.sub(lambda m: mask_phone(m.group(1)), out)
    return out


@dataclass(frozen=True, slots=True)
class CollectedItem:
    """One candidate fact about one candidate person/organisation.

    Every field below came off a wire. Treat it as hostile until it has passed
    through :mod:`collectors.validate`. ``secure`` holds contact values and is
    excluded from every repr/log view on purpose.
    """

    platform: str
    handle: str
    display_name: str = ""
    text: str = ""
    source_url: str | None = None
    followers: int | None = None
    following: int | None = None
    comment_count: int | None = None
    posted_at: str | None = None
    tags: tuple[str, ...] = ()
    secure: Mapping[str, str] = field(default_factory=dict, compare=False, repr=False)
    # Free-form structured payload already validated by the tier (no secrets).
    meta: Mapping[str, Any] = field(default_factory=dict)

    def log_view(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "handle": self.handle,
            "url": self.source_url,
            "tags": list(self.tags),
            "secure_keys": sorted(self.secure),
            "secure_values": "<withheld>",
        }


@dataclass(frozen=True, slots=True)
class CollectRequest:
    """What the worker is asking a tier to go and look at."""

    org8: str
    platform: str
    kind: str                    # discover | poll | enrich
    target: str                  # handle / subreddit / query, already validated
    seed_url: str | None = None
    prior: Mapping[str, Any] = field(default_factory=dict)   # e.g. last comment count
    limits: Mapping[str, int] = field(default_factory=dict)  # max_items, max_bytes...


@dataclass(frozen=True, slots=True)
class CollectResult:
    """The one shape every tier returns. Identical lineage, whoever collected."""

    org8: str
    tier: int
    platform: str
    source_kind: str
    outcome: Outcome
    items: tuple[CollectedItem, ...] = ()
    reason: str = ""             # machine token, redacted, never contains PII
    cost: CostRecord = CostRecord()
    degrade_to: int | None = None
    warnings: tuple[str, ...] = ()
    observed: Mapping[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return self.outcome is Outcome.OK and bool(self.items)

    def is_degradable(self) -> bool:
        """Worth trying a cheaper tier, as opposed to a hard stop."""
        return self.outcome in (
            Outcome.UNAVAILABLE,
            Outcome.BLOCKED,
            Outcome.MEMORY,
            Outcome.FAILED,
        )

    def with_reason(self, reason: str, **kw: Any) -> "CollectResult":
        clean = redact_text(reason)[:200]
        return CollectResult(
            org8=self.org8,
            tier=self.tier,
            platform=self.platform,
            source_kind=self.source_kind,
            outcome=kw.pop("outcome", self.outcome),
            items=kw.pop("items", self.items),
            reason=clean,
            cost=kw.pop("cost", self.cost),
            degrade_to=kw.pop("degrade_to", self.degrade_to),
            warnings=tuple(kw.pop("warnings", self.warnings)),
            observed=kw.pop("observed", self.observed),
        )

    def log_view(self) -> dict[str, Any]:
        return {
            "org8": self.org8,
            "tier": tier_label(self.tier),
            "platform": self.platform,
            "source_kind": self.source_kind,
            "outcome": self.outcome.value,
            "items": len(self.items),
            "reason": self.reason,
            "cost": self.cost.__dict__,
        }


class Limiter(Protocol):
    """Sync throttle facade implemented by ``worker.redis_keys``.

    Passed *into* a collector so the collector stays importable without Redis
    installed, and so the cap decision is testable in one place.
    """

    def try_acquire(self, org8: str, platform: str, cost: int = 1) -> "Grant": ...


@dataclass(frozen=True, slots=True)
class Grant:
    """Proof that the budget was spent *before* the request went out.

    ``refund`` exists because a 429 means the platform answered without doing the
    work we paid for; giving the unit back keeps a throttled org from burning its
    entire daily allowance on refusals.
    """

    allowed: bool
    remaining: int = 0
    reason: str = ""
    release: Callable[[], None] | None = None
    _refund: Callable[[], None] | None = None

    def drop(self) -> None:
        if self.release is not None:
            self.release()

    def refund(self) -> None:
        if self._refund is not None:
            self._refund()


@dataclass(slots=True)
class CollectContext:
    """Everything a tier is allowed to touch, injected by the worker.

    ``tools`` is the only way to run an executable and ``http`` the only way to
    reach the network, which is what makes both faked-able in tests and what
    makes "no shell, no unlisted binary, cap checked first" a structural
    property rather than a code-review hope.
    """

    org8: str
    limiter: Limiter
    http: Any                    # collectors.http.Client
    tools: Any                   # collectors.memory.ToolRunner
    now: float                   # epoch seconds, injected so clock is testable
    settings: Mapping[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    audit: list[dict[str, Any]] = field(default_factory=list)

    def note(self, event: str, **fields: Any) -> None:
        """Append a redacted audit line. Never raises, never logs PII."""
        safe: dict[str, Any] = {"event": event}
        for key, value in fields.items():
            if key in _CONTACT_KEYS or key.lower() in ("secret", "token", "password"):
                safe[key] = "<withheld>"
            elif isinstance(value, str):
                safe[key] = redact_text(value)[:200]
            else:
                safe[key] = value
        self.audit.append(safe)


def entropy_of(value: str) -> float:
    """Shannon entropy per char — the cheapest bot-handle signal we have.

    Random handles (`a9x2kq71z`) cluster near 3.6-4.0 bits/char; real words sit
    under ~2.8. Used by the gate, never as a sole reason.
    """
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(value)
    ent = -sum((c / n) * math.log2(c / n) for c in counts.values())
    return round(ent, 3)
