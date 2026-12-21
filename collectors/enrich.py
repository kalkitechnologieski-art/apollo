"""The enrichment arsenal, as five resumable hops.

A hop is a *budget unit*, not a function call. Each one declares what it needs, what
it produces, what it costs, and what its output's evidence class is. The chain is
resumable because the cursor lives in ``enrichment_jobs``: a tick that gets killed
mid-hop-3 resumes at hop-3, and a Tier2 snipe demotes the job rather than deleting
it. This is the property that makes the whole thing survivable on a box where OOM is
a Tuesday.

Ordering is by cost, and it is load-bearing:

  hop1  identity from the handle          (local tools, no contact data, cheap)
  hop2  contact reverse-lookup            (uses a phone/email; highest PII risk)
  hop3  open-web cross-match              (many origins, moderate bytes)
  hop4  India registries                  (gov sources: highest confidence per row)
  hop5  geography + normalisation         (local SQLite, no network)

Hop4 before hop5 because a registry row is what gives us a trustworthy PIN, and the
geocoder turns a PIN into coordinates — the reverse order produces inferred places.
Hop2 is last-but-not-least: it is the only hop that consumes contact data, so it is
the one hop that is *off* unless the org explicitly enabled contact reverse-lookup.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from collectors import validate
from collectors.base import (
    TIER0,
    TIER1,
    CollectContext,
    CostRecord,
    Outcome,
)
from collectors.http import FetchError
from collectors.memory import ScopeUnsupported, UnknownTool
from collectors.provenance import SourceTier

HOP_COUNT: int = 5
#: A hop's whole-life budget in ms. Chosen from what the tools actually take on the
#: pilot corpus (~8-25 s each) plus slack; without it one wedged subprocess holds the
#: job slot open and the org's tick budget drains on a single row.
HOP_BUDGET_MS: int = 45_000


# --------------------------------------------------------------------------- #
# hop specs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class HopSpec:
    index: int
    name: str
    tool_ids: tuple[str, ...]
    #: Whether this hop can touch a browser/session tier at all. 1 means pure local
    #: tooling, 2 means it may need the attested burst.
    min_tier: int
    source_tier: SourceTier
    produces: tuple[str, ...]
    #: Disabled unless the org says yes. See ``DEFAULT_OFF_HOPS``.
    consent_required: bool = False
    enabled: bool = True


#: Contact reverse-lookup is the compliance edge of this engine. Holehe/PhoneInfoga
#: style lookups query third-party breach and metadata services about a named
#: individual. Under India's DPDP Act, and under the terms of every service queried,
#: that is a processing decision the *owner* must make per client engagement. So the
#: hop ships off, and the reason must appear in the job row when it is skipped.
DEFAULT_OFF_HOPS: frozenset[str] = frozenset({"contact_reverse"})

HOPS: tuple[HopSpec, ...] = (
    HopSpec(
        1, "identity_from_handle", ("handle_sweep", "handle_sweep_b", "profile_mirror", "fingerprint"),
        TIER0, SourceTier.CROSS_MATCH, ("platforms", "display_names", "profile_urls"),
    ),
    HopSpec(
        2, "contact_reverse", ("presence_email", "presence_phone", "account_intel", "numb_reverse", "phone_meta"),
        TIER1, SourceTier.CROSS_MATCH, ("verified_contacts", "linked_accounts"),
        consent_required=True,
    ),
    HopSpec(
        3, "open_web_crossmatch", ("web_crossmatch", "graph_walk"),
        TIER1, SourceTier.CROSS_MATCH, ("mentions", "biography", "locations"),
    ),
    HopSpec(
        4, "india_registries", (),
        TIER0, SourceTier.OFFICIAL_GOV, ("gstin", "cin", "business_name", "registered_address", "pin_code"),
    ),
    HopSpec(
        5, "geography_normalisation", (),
        TIER0, SourceTier.OFFICIAL_GOV, ("lat", "lng", "district", "state", "pin_code"),
    ),
)

HOP_BY_NAME: Mapping[str, HopSpec] = {h.name: h for h in HOPS}


# --------------------------------------------------------------------------- #
# cursor
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class EnrichCursor:
    """Where a job is in the chain, and what each hop cost.

    ``enrichment_stage`` (0-4, per CONTRACT §6) is ``hops_done`` clamped: the DB
    column is the coarse progress bar the UI reads, the cursor is the exact truth we
    resume from.
    """

    hop: int = 1
    hops_done: tuple[str, ...] = ()
    costs: dict[str, CostRecord] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    produced: dict[str, Any] = field(default_factory=dict)

    @property
    def stage(self) -> int:
        return max(0, min(4, len(self.hops_done)))

    @property
    def complete(self) -> bool:
        return self.hop > HOP_COUNT

    def total_cost(self) -> CostRecord:
        acc = CostRecord()
        for record in self.costs.values():
            acc = acc.plus(record)
        return acc

    def to_json(self) -> str:
        return json.dumps(
            {
                "hop": self.hop,
                "hops_done": list(self.hops_done),
                "costs": {k: v.__dict__ for k, v in self.costs.items()},
                "skipped": self.skipped,
            },
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: Any) -> "EnrichCursor":
        if not raw:
            return cls()
        if isinstance(raw, cls):
            return raw
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return cls()
        costs = {
            name: CostRecord(**{k: int(v) for k, v in (c or {}).items() if k in CostRecord.__slots__})
            for name, c in (data.get("costs") or {}).items()
        }
        return cls(
            hop=int(data.get("hop", 1)),
            hops_done=tuple(data.get("hops_done") or ()),
            costs=costs,
            skipped=dict(data.get("skipped") or {}),
        )


@dataclass(frozen=True, slots=True)
class HopOutcome:
    hop: int
    name: str
    outcome: Outcome
    reason: str = ""
    findings: Mapping[str, Any] = field(default_factory=dict)
    cost: CostRecord = CostRecord()
    source_tier: SourceTier = SourceTier.CROSS_MATCH


@dataclass(frozen=True, slots=True)
class EnrichResult:
    entity_id: str
    cursor: EnrichCursor
    hops: tuple[HopOutcome, ...]
    outcome: Outcome
    reason: str = ""
    fields: Mapping[str, Any] = field(default_factory=dict)

    @property
    def stage(self) -> int:
        return self.cursor.stage

    def hop_cost_rows(self, job_id: str) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "job_id": job_id,
                "hop": h.hop,
                "hop_name": h.name,
                "status": h.outcome.value,
                "reason": h.reason[:200],
                "elapsed_ms": h.cost.elapsed_ms,
                "tool_calls": h.cost.tool_calls,
                "ram_peak_mb": h.cost.ram_peak_mb,
                "source_tier": h.source_tier.value,
            }
            for h in self.hops
        )


# --------------------------------------------------------------------------- #
# the chain
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Enricher:
    """Executes hops against injected capabilities and never throws on bad input."""

    hops: tuple[HopSpec, ...] = HOPS
    hop_budget_ms: int = HOP_BUDGET_MS
    #: org-level consent flags, e.g. {"contact_reverse": True}
    consent: Mapping[str, bool] = field(default_factory=dict)
    clock: Any = time.monotonic
    trace: list[dict[str, Any]] = field(default_factory=list)

    # -- entry -------------------------------------------------------------- #

    def run(
        self,
        entity: Mapping[str, Any],
        ctx: CollectContext,
        cursor: EnrichCursor | None = None,
        *,
        hard_kill: bool = False,
        max_tier: int = TIER1,
    ) -> EnrichResult:
        """Walk from ``cursor.hop`` to the end, or until something stops us.

        ``hard_kill`` (a rival-blacklist hit upstream) means we record the decision
        and return without executing a single hop — the entire point of doing the
        blacklist check before enrichment is that a competitor costs us nothing.
        """
        state = cursor or EnrichCursor()
        entity_id = validate.uuid4(entity.get("id", ""), "entity_id")
        if hard_kill:
            self.trace.append({"entity": entity_id, "event": "skipped_rival"})
            return EnrichResult(
                entity_id=entity_id,
                cursor=state,
                hops=(),
                outcome=Outcome.DENIED,
                reason="rival_hard_kill:no_enrichment",
                fields={"enrichment_stage": state.stage, "hard_kill": True},
            )
        results: list[HopOutcome] = []
        while state.hop <= HOP_COUNT:
            spec = self._spec(state.hop)
            if spec is None:
                state.skipped[str(state.hop)] = "unknown_hop"
                state.hop += 1
                continue
            if not self._permitted(spec):
                state.skipped[spec.name] = "consent_absent"
                state.hops_done = state.hops_done + (spec.name,)
                results.append(
                    HopOutcome(spec.index, spec.name, Outcome.DENIED, "consent_absent",
                               source_tier=spec.source_tier)
                )
                state.hop += 1
                continue
            if spec.min_tier > max_tier:
                # We are not allowed to go up to where this hop lives. Stop here and
                # leave the cursor pointed at it: the job can be re-run when a
                # session is available instead of silently finishing at stage 2.
                results.append(
                    HopOutcome(spec.index, spec.name, Outcome.DENIED, f"needs_tier{spec.min_tier}",
                               source_tier=spec.source_tier)
                )
                state.skipped[spec.name] = f"needs_tier{spec.min_tier}"
                break
            outcome = self._execute(spec, entity, ctx, state)
            results.append(outcome)
            state.costs[spec.name] = outcome.cost
            if outcome.findings:
                state.produced.update(dict(outcome.findings))
            if outcome.outcome in (Outcome.OK, Outcome.EMPTY):
                state.hops_done = state.hops_done + (spec.name,)
                state.hop = spec.index + 1
                continue
            if outcome.outcome is Outcome.MEMORY:
                # Sniped: leave the cursor *on* this hop so a resumed run at a lower
                # tier can do it, and tell the caller to drop a tier.
                state.skipped[spec.name] = "memory"
                return EnrichResult(
                    entity_id=entity_id, cursor=state, hops=tuple(results),
                    outcome=Outcome.MEMORY, reason=f"hop{spec.index}_scoped_kill",
                    fields={"enrichment_stage": state.stage, "degrade_to": max(TIER0, spec.min_tier - 1)},
                )
            if outcome.outcome is Outcome.UNSAFE:
                state.skipped[spec.name] = "unsafe_input"
                state.hop = spec.index + 1
                continue
            state.hop = spec.index + 1
        return EnrichResult(
            entity_id=entity_id,
            cursor=state,
            hops=tuple(results),
            outcome=Outcome.OK if state.hop > HOP_COUNT else Outcome.FAILED,
            reason="" if state.hop > HOP_COUNT else "chain_incomplete",
            fields=dict(state.produced) | {"enrichment_stage": state.stage},
        )

    # -- one hop ------------------------------------------------------------ #

    def _execute(
        self, spec: HopSpec, entity: Mapping[str, Any], ctx: CollectContext, state: EnrichCursor
    ) -> HopOutcome:
        started = self.clock()
        if spec.name == "india_registries":
            findings, reason, out = self._registries(entity, ctx)
            return HopOutcome(spec.index, spec.name, out, reason, findings,
                              CostRecord(elapsed_ms=self._ms(started, ctx), tool_calls=0),
                              spec.source_tier)
        if spec.name == "geography_normalisation":
            findings, reason, out = self._geo(entity, state, ctx)
            return HopOutcome(spec.index, spec.name, out, reason, findings,
                              CostRecord(elapsed_ms=self._ms(started, ctx)), spec.source_tier)
        findings: dict[str, Any] = {}
        calls = 0
        peak = 0
        blocked = False
        for tool_id in spec.tool_ids:
            args = self._args_for(spec, entity, tool_id)
            if args is None:
                continue
            run = self._run_tool(tool_id, args, ctx, tier=max(TIER0, spec.min_tier))
            calls += 1
            if run is None:
                blocked = True
                continue
            peak = max(peak, run.peak_rss_mb)
            if run.sniped_oom:
                return HopOutcome(
                    spec.index, spec.name, Outcome.MEMORY, f"{tool_id}:scoped_kill", findings,
                    CostRecord(elapsed_ms=self._ms(started, ctx), tool_calls=calls, ram_peak_mb=peak),
                    spec.source_tier,
                )
            if run.exit_code != 0:
                continue
            findings.update(self._parse_output(tool_id, run.stdout))
        if not findings:
            out = Outcome.UNAVAILABLE if blocked else Outcome.EMPTY
            return HopOutcome(
                spec.index, spec.name, out,
                "runtime_unavailable" if blocked else "no_findings",
                {}, CostRecord(elapsed_ms=self._ms(started, ctx), tool_calls=calls, ram_peak_mb=peak),
                spec.source_tier,
            )
        return HopOutcome(
            spec.index, spec.name, Outcome.OK, "", findings,
            CostRecord(elapsed_ms=self._ms(started, ctx), tool_calls=calls, ram_peak_mb=peak),
            spec.source_tier,
        )

    def _run_tool(self, tool_id: str, args: Sequence[str], ctx: CollectContext, *, tier: int) -> Any:
        runner = ctx.tools
        if runner is None:
            return None
        try:
            return runner.run_tool(tool_id, list(args), tier=tier, timeout_s=self.hop_budget_ms / 1000.0)
        except (UnknownTool, ScopeUnsupported, FileNotFoundError) as exc:
            ctx.note("enrich_tool_unavailable", tool=tool_id, kind=type(exc).__name__)
            return None
        except validate.UnsafeInput as exc:
            # An unvalidated value reaching here is a bug we want loudly, but a
            # refusal we want quietly: the hop fails, the tick lives.
            ctx.note("enrich_tool_refused_arg", tool=tool_id, field=exc.field, rule=exc.rule)
            return None

    @staticmethod
    def _args_for(spec: HopSpec, entity: Mapping[str, Any], tool_id: str) -> tuple[str, ...] | None:
        """Build argv from validated values only.

        ``entity`` arrived from a scraped row, so every field is re-validated *here*
        even if the collector validated it once: the DB is not a trust boundary, and
        a row written by a different tier or edited by an operator is attacker-adjacent.
        """
        handle = str(entity.get("handle") or "")
        try:
            safe_handle = validate.handle(handle)
        except validate.UnsafeInput:
            return None
        if spec.name == "contact_reverse":
            contact = str(entity.get("contact_value") or "")
            try:
                if "email" in tool_id or tool_id in ("account_intel", "numb_reverse"):
                    value: str = validate.email(contact)
                else:
                    value = validate.phone_e164(contact)
            except validate.UnsafeInput:
                return None
            return ("--target", value, "--json", "--timeout", "20")
        if spec.name == "open_web_crossmatch":
            location = validate.free_text(str(entity.get("district") or ""), max_len=40)
            args = ["--username", safe_handle, "--json"]
            if location:
                args += ["--region", location]
            return tuple(args)
        return ("--username", safe_handle, "--json")

    @staticmethod
    def _parse_output(tool_id: str, stdout: str) -> Mapping[str, Any]:
        """Whitelist what a tool's output may contribute.

        Parsing is narrow on purpose: a tool that starts emitting new keys cannot
        inject a column we did not ask for, and nothing from stdout is ever used as
        an argument, a path, or a SQL value beyond these strings.
        """
        allowed_keys = ("platforms", "display_names", "profile_urls", "mentions", "biography",
                        "locations", "verified_contacts", "linked_accounts", "exists")
        text = (stdout or "").strip()
        if not text:
            return {}
        try:
            data = json.loads(text.splitlines()[-1])
        except (json.JSONDecodeError, ValueError, IndexError):
            return {"mentions": [validate.free_text(line, max_len=200) for line in text.splitlines()[:20]]}
        if not isinstance(data, Mapping):
            return {}
        out: dict[str, Any] = {}
        for key in allowed_keys:
            if key in data:
                value = data[key]
                if isinstance(value, str):
                    out[key] = validate.free_text(value, max_len=1000)
                elif isinstance(value, (list, tuple)):
                    out[key] = tuple(validate.free_text(str(v), max_len=200) for v in list(value)[:25])
                elif isinstance(value, bool):
                    out[key] = value
        return out

    # -- hop4 / hop5 (no subprocess: HTTP + local SQLite) ------------------- #

    def _registries(self, entity: Mapping[str, Any], ctx: CollectContext) -> tuple[Mapping[str, Any], str, Outcome]:
        """GSTIN / MCA / business-listing lookups. Our highest-confidence hop.

        These are the government-published registers of a business. They are public,
        they are queryable, and a hit is effectively authoritative about *existence*
        (not about whether the person is a good lead). That distinction is exactly what
        ``official_gov`` vs ``platform_primary`` encodes.
        """
        findings: dict[str, Any] = {}
        gstin = str(entity.get("gstin") or "")
        if gstin:
            try:
                canonical = validate_gstin(gstin)
                findings["gstin"] = canonical
            except validate.UnsafeInput:
                ctx.note("registry_gstin_refused")
        mca = str(entity.get("cin") or "")
        if mca and MCA_RE.match(mca):
            findings["cin"] = mca.upper()
        checker = ctx.settings.get("registry_checker")
        if checker is not None and (findings or entity.get("business_name")):
            try:
                extra = checker(entity) or {}
                for key in ("business_name", "registered_address", "pin_code", "status"):
                    if key in extra:
                        findings[key] = validate.free_text(str(extra[key]), max_len=400)
                if "pin_code" in findings:
                    findings["pin_code"] = validate.pin_code(findings["pin_code"])
            except (validate.UnsafeInput, FetchError, OSError) as exc:
                ctx.note("registry_lookup_degraded", kind=type(exc).__name__)
        if not findings:
            return {}, "no_registry_key", Outcome.EMPTY
        return findings, "", Outcome.OK

    def _geo(self, entity: Mapping[str, Any], state: EnrichCursor, ctx: CollectContext) -> tuple[Mapping[str, Any], str, Outcome]:
        pin = state.produced.get("pin_code") or entity.get("pin_code")
        index = ctx.settings.get("pin_index")
        if index is None:
            return {}, "geocoder_unavailable", Outcome.UNAVAILABLE
        record = index.resolve(pin) if pin else None
        if record is not None:
            return record.as_entity_columns(), "", Outcome.OK
        district = state.produced.get("district") or entity.get("district")
        centroid = index.centroid_for(district) if district else None
        if centroid is not None:
            # Deliberately a lower evidence class than an exact PIN row, and the
            # caller can see which one it was.
            return centroid.as_entity_columns(), "district_centroid", Outcome.OK
        return {}, "pin_unresolved", Outcome.EMPTY

    # -- misc --------------------------------------------------------------- #

    def _spec(self, index: int) -> HopSpec | None:
        for spec in self.hops:
            if spec.index == int(index):
                return spec
        return None

    def _permitted(self, spec: HopSpec) -> bool:
        if not spec.enabled:
            return False
        if spec.consent_required:
            return bool(self.consent.get(spec.name, spec.name not in DEFAULT_OFF_HOPS))
        return True

    def _ms(self, started: float, ctx: CollectContext) -> int:
        return max(0, int((self.clock() - started) * 1000))


# --------------------------------------------------------------------------- #
# India registry formats
# --------------------------------------------------------------------------- #

#: GSTIN layout (public format document): 2-digit state code, a 10-character PAN,
#: a 4-digit serial, one check character, the literal 'Z', then one alphanumeric.
#: We enforce every part of that shape that is *precisely specified*.
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
PAN_SHAPE_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
#: State codes that actually appear on the register. A GSTIN beginning "99" or "00"
#: is a typo or a fabricated value, and rejecting it is what keeps a "verified
#: registry match" meaning something in the console.
GSTIN_STATE_CODES = frozenset(
    f"{n:02d}" for n in (
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21,
        22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37,
    )
)
#: CIN: U/O, 5-digit industry code, 2-letter state, 4-digit year, class (3 letters or
#: 1 letter + 2 digits), 6-digit registration number. 21 characters.
MCA_RE = re.compile(r"^[UO][0-9]{5}[A-Z]{2}[0-9]{4}(?:[A-Z]{3}|[A-Z][0-9]{2})[0-9]{6}$")


def validate_gstin(value: Any) -> str:
    """Structural validation of a 15-character GSTIN, plus the PAN inside it.

    NOT verified locally: the 15th character's check code. The published algorithm
    for it has circulated in several incompatible variants, and a validator that
    silently disagrees with the register would reject real businesses — the worst
    outcome, because it fails as *data quality* rather than as an error. So the
    shape, the state code and the embedded PAN form are enforced here (they are
    unambiguous), and the checksum is left to the registry call itself, which is
    authoritative anyway.
    """
    if not isinstance(value, str):
        raise validate.UnsafeInput("gstin", "must be text")
    text = re.sub(r"[\s-]+", "", value).upper()
    if len(text) != 15 or not GSTIN_RE.match(text):
        raise validate.UnsafeInput("gstin", "not a 15-character GSTIN shape")
    if text[:2] not in GSTIN_STATE_CODES:
        raise validate.UnsafeInput("gstin", "state code is not on the register")
    if not PAN_SHAPE_RE.match(text[2:12]):
        raise validate.UnsafeInput("gstin", "embedded PAN is malformed")
    if text[12] == "O" or text[12] == "I":
        # Ambiguous glyphs in the serial block are a transcription artefact, and a
        # 0/O or 1/I slip is exactly how a wrong business becomes a "match".
        raise validate.UnsafeInput("gstin", "serial block contains an ambiguous glyph")
    return text


def mask_identifier(value: Any) -> str:
    """For logs and job rows: enough to correlate, not enough to reconstruct."""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return text[:2] + "*" * (len(text) - 4) + text[-2:]


#: The waterfall as a table, for the canary probe and the ops screen. Neutral names.
TIER_TABLE: tuple[dict[str, Any], ...] = (
    {"tier": 0, "label": "direct", "share": "~70%", "browser": False, "login": False, "default": "on"},
    {"tier": 1, "label": "rendered", "share": "~20%", "browser": True, "login": False, "default": "on"},
    {"tier": 2, "label": "attested", "share": "~10%", "browser": True, "login": True, "default": "off"},
    {"tier": 3, "label": "crawled", "share": "surge", "browser": True, "login": False, "default": "conditional"},
)
