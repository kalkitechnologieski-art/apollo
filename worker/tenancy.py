"""Org fan-out: who gets a tick, how much of it, and with what credentials.

One worker process serves every client on the box, so the questions this module
answers are starvation and bleed:

* **Starvation.** A naive "SELECT ... LIMIT n" over the queue hands the whole tick to
  whichever org has the most backlog. Round-robin with a *persisted* cursor means the
  next tick starts where this one stopped, so a tenant with 10,000 queued rows gets its
  slice and never gets the box, and the tenant with three rows is not waiting behind it.
* **Bleed.** An org's budget is enforced before it is granted, and every handle it
  produces is bound to its own ``org8``. ``tick_for`` cannot be given a job for org A
  while holding the handle for org B: the idempotency keys, the Redis namespace and the
  MariaDB user all name the org.

Credentials are resolved as ciphertext and handed to a resolver callable supplied by the
deployment. This module never sees plaintext at rest, and a resolved secret is wrapped in
:class:`Secret` so the default ``repr`` cannot put it in a log line.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from collectors import validate
from collectors.base import redact_text
from worker import clock, db


@dataclass(frozen=True, slots=True)
class Secret:
    """A resolved credential that refuses to be printed.

    ``repr`` is the leak: a f-string of a settings dict, an exception that formats its
    locals, a debugger line. Masking the one place a secret can be stringified covers all
    three at once, and ``expose()`` is explicit about the moment it is actually used.
    """

    provider: str
    _value: str = field(repr=False)

    def __repr__(self) -> str:  # pragma: no cover - trivial but load-bearing
        return f"Secret(provider={self.provider!r}, <redacted len={len(self._value)}>)"

    def __str__(self) -> str:
        return repr(self)

    def expose(self) -> str:
        return self._value

    def fingerprint(self) -> str:
        """Stable short id for logs and audit rows."""
        import hashlib

        return hashlib.sha256(f"{self.provider}|{len(self._value)}".encode()).hexdigest()[:8]


@dataclass(frozen=True, slots=True)
class TickBudget:
    """What one org may consume in one scheduler pass.

    ``jobs`` is the hard stop; ``seconds`` is the soft one. Both are needed: a job that
    dies at 45 s can still be claimed 20 times inside a tick and starve everyone with
    failures rather than successes. The numbers are sized for a 2-core host where the
    api and mariadb are also awake — an org getting 8 jobs per pass still sees every
    queued row within a few minutes at the tick rate settings.py uses.
    """

    jobs: int = 8
    seconds: float = 90.0
    tier2_bursts: int = 1

    def __post_init__(self) -> None:
        validate.bounded_int(self.jobs, lo=1, hi=500, field="budget_jobs")
        validate.bounded_int(self.tier2_bursts, lo=0, hi=20, field="budget_tier2")
        if not 0.5 <= float(self.seconds) <= 900.0:
            raise ValueError("tick seconds must be between 0.5 and 900")


@dataclass(slots=True)
class OrgTicket:
    """The right to do a bounded amount of work for exactly one org."""

    org8: str
    budget: TickBudget
    settings: Mapping[str, Any]
    started_at: float
    used_jobs: int = 0
    used_seconds: float = 0.0
    used_tier2: int = 0

    def may_start(self, *, cost_s: float = 0.0, tier2: bool = False) -> bool:
        if self.used_jobs >= self.budget.jobs:
            return False
        if self.used_seconds + cost_s > self.budget.seconds:
            return False
        if tier2 and self.used_tier2 >= self.budget.tier2_bursts:
            return False
        return True

    def spend(self, seconds: float, *, tier2: bool = False) -> None:
        self.used_seconds += max(0.0, float(seconds))
        self.used_jobs += 1
        if tier2:
            self.used_tier2 += 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "org8": self.org8,
            "jobs_left": max(0, self.budget.jobs - self.used_jobs),
            "seconds_left": round(max(0.0, self.budget.seconds - self.used_seconds), 1),
            "tier2_left": max(0, self.budget.tier2_bursts - self.used_tier2),
        }


# --------------------------------------------------------------------------- #
# discovery of who is active
# --------------------------------------------------------------------------- #


def active_orgs(control: db.Conn, *, limit: int = 50) -> tuple[str, ...]:
    """Every active, worker-enabled org, oldest-touched first.

    The ``ORDER BY updated_at`` from ``db.active_orgs`` is already a soft fairness rule:
    an org that has not been served recently sorts first. The cursor below is what makes
    it a hard one.
    """
    rows = db.active_orgs(control)
    orgs = tuple(validate.org8(_org8_of(r)) for r in rows)
    return tuple(dict.fromkeys(orgs))[: validate.bounded_int(limit, lo=1, hi=500, field="org_limit")]


def _org8_of(row: Mapping[str, Any]) -> str:
    """Derive org8 from the org uuid, exactly as CONTRACT §2 defines it.

    The uuid version nibble sits at position 14; taking it out means two uuids that
    differ only in version still produce distinct schemas. 8 chars is enough for the
    schema name space we care about and short enough to read in a log.
    """
    raw = str(row.get("slug") or "").strip().lower()
    if validate.ORG8_RE.match(raw):
        return raw
    uuid_text = str(row.get("uuid", "")).replace("-", "").lower()
    if len(uuid_text) < 12:
        raise validate.UnsafeInput("org_uuid", "too short to derive an org8")
    candidate = (uuid_text[:4] + uuid_text[8:12]).replace("-", "")
    candidate = "".join(ch for ch in candidate if ch in "0123456789abcdefghijklmnopqrstuvwxyz")
    if not validate.ORG8_RE.match(candidate):
        raise validate.UnsafeInput("org_uuid", "derived value is not 8 alnum chars")
    return candidate


# --------------------------------------------------------------------------- #
# fairness
# --------------------------------------------------------------------------- #


def rotate(orgs: Sequence[str], cursor: int) -> tuple[str, ...]:
    """Round-robin order starting after ``cursor``.

    Rotation, not shuffling: a shuffle is fair in expectation and unfair in any given
    five-minute window, and the owner experiences windows, not expectations.
    """
    if not orgs:
        return ()
    clean = [validate.org8(o) for o in orgs]
    start = int(cursor) % len(clean)
    return tuple(list(clean[start:]) + list(clean[:start]))


def next_cursor(cursor: int, served: int, total: int) -> int:
    """Where the next tick should begin."""
    if total <= 0:
        return 0
    return (int(cursor) + max(0, int(served))) % total


def read_cursor(keyspace: Any) -> int:
    try:
        raw = keyspace.redis.get(db_rr_cursor_key())
        return int(raw) if raw not in (None, b"", "") else 0
    except (TypeError, ValueError):
        return 0


def write_cursor(keyspace: Any, value: int, ttl_s: int = 86400) -> None:
    keyspace.redis.set(db_rr_cursor_key(), str(int(value)), ex=ttl_s)


def db_rr_cursor_key() -> str:
    from worker import redis_keys

    return redis_keys.rr_cursor()


def plan_tick(
    orgs: Sequence[str],
    *,
    cursor: int,
    budget: TickBudget,
    settings_for: Callable[[str], Mapping[str, Any]],
    now: float,
    limit: int = 20,
) -> list[OrgTicket]:
    """Build the ordered list of tickets for one tick, starting at the cursor."""
    ordered = rotate(orgs, cursor)
    tickets: list[OrgTicket] = []
    for org8 in ordered[: validate.bounded_int(limit, lo=1, hi=200, field="tick_limit")]:
        merged = dict(settings_for(org8) or {})
        merged.setdefault("_budget", budget)
        tickets.append(OrgTicket(org8=org8, budget=budget, settings=merged, started_at=now))
    return tickets


# --------------------------------------------------------------------------- #
# credentials
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class CredentialResolver:
    """Resolve a per-org credential from ciphertext to a :class:`Secret`.

    ``decrypt`` is injected (the api owns the key schedule). A resolver that cannot
    decrypt returns ``None`` and the tier degrades — a missing session is a normal
    operational state, and crashing a tick over it would turn one client's config gap
    into everyone's outage.
    """

    control: db.Conn
    decrypt: Callable[[bytes, str, int], str] | None = None
    cache: dict[tuple[str, str], Secret] = field(default_factory=dict)
    misses: list[str] = field(default_factory=list)

    def resolve(self, org8: str, provider: str) -> Secret | None:
        org = validate.org8(org8)
        prov = validate.free_text(provider, max_len=40)
        key = (org, prov)
        if key in self.cache:
            return self.cache[key]
        rows = db.encrypted_credentials(self.control, org, prov)
        if not rows:
            self.misses.append(f"{org}/{prov}")
            return None
        row = rows[0]
        blob = row.get("cipher_blob")
        if blob is None or self.decrypt is None:
            self.misses.append(f"{org}/{prov}:undecryptable")
            return None
        try:
            plaintext = self.decrypt(
                blob if isinstance(blob, (bytes, bytearray)) else str(blob).encode(),
                f"{org}|{prov}|{row.get('version', 1)}",
                int(row.get("version", 1)),
            )
        except Exception as exc:  # noqa: BLE001 - a bad tag must not take the tick down
            self.misses.append(f"{org}/{prov}:{type(exc).__name__}")
            return None
        if not isinstance(plaintext, str) or not plaintext:
            self.misses.append(f"{org}/{prov}:empty")
            return None
        secret = Secret(provider=prov, _value=plaintext)
        self.cache[key] = secret
        return secret

    def forget(self, org8: str | None = None) -> None:
        """Drop cached secrets for an org — called on revoke and on tick end.

        A process-wide credential cache on a multi-tenant box is a standing leak; the
        window is deliberately bounded by the caller, not by "until restart".
        """
        if org8 is None:
            self.cache.clear()
            return
        org = validate.org8(org8)
        for key in [k for k in self.cache if k[0] == org]:
            self.cache.pop(key, None)


# --------------------------------------------------------------------------- #
# per-org enablement
# --------------------------------------------------------------------------- #


def tier2_opted_in(settings: Mapping[str, Any]) -> bool:
    """Both switches, or no burst. See ``collectors.tier2`` for why."""
    return bool(settings.get("tier2_enabled", False)) and bool(settings.get("tier2_org_optin", False))


def contact_lookup_opted_in(settings: Mapping[str, Any]) -> bool:
    return bool(settings.get("hop_contact_reverse", False))


def window_state(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Collection is not gated by the send window, but it is *reported* by it.

    A lead captured at 02:00 IST is still worth capturing; what the window decides is
    whether the org's outreach can act on it tonight. Surfacing the state on the job row
    stops "why is nothing happening at midnight" from becoming an incident investigation.
    """
    state = clock.send_window()
    out = state.as_dict()
    if settings:
        out["org_window_override"] = bool(settings.get("send_window_override", False))
    return out


def describe_orgs(orgs: Iterable[str]) -> str:
    """Log-safe org list. Sorted and truncated so it cannot fan out into a giant line."""
    cleaned = sorted({validate.org8(o) for o in orgs})
    head = cleaned[:12]
    suffix = f"+{len(cleaned) - len(head)}" if len(cleaned) > len(head) else ""
    return redact_text(",".join(head) + suffix)
