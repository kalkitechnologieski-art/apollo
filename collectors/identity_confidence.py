"""Smart Identity Confidence Formula, 6-Layer Enrichment DAG & OSINT Tool Registry.

Three pillars:
1. **Smart Identity Confidence Formula**: merges two identity observations only when
   cumulative evidence score ``>= 75``. Any conflicting immutable identifier
   (permanent UID, GSTIN, verified email domain, verified phone) or known rival/bot
   flag triggers a **hard reject** of ``-100`` (never merges, regardless of soft signals).
2. **6-layer confidence-gated deep digital footprint enrichment DAG**: each layer
   declares its inputs, outputs, minimum confidence gate, and active tool slots so
   noisy/low-confidence handles never trigger expensive downstream enrichment.
3. **Strict OSINT Tool Keep/Drop Registry**: enforces the late-2026 allowlist of 20
   active tools and permanently rejects the 7 dropped/abandoned/noisy tools.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

MERGE_THRESHOLD: Final[int] = 75
HARD_REJECT_SCORE: Final[int] = -100

#: Active late-2026 OSINT arsenal (20 keep tools).
ACTIVE_OSINT_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "scrapling",
        "pydoll",
        "zendriver",
        "camoucat",
        "patchright",
        "enola",
        "vesper",
        "ominis-osint",
        "naminter",
        "socialscan",
        "maigret",
        "holehe",
        "toutatis",
        "zehef",
        "protonscope",
        "theharvester",
        "osint-agent-skills",
        "spiderfoot",
        "clearfront",
        "email-verifier",
    }
)

#: Permanently dropped abandoned / noisy HTTP-200 username checkers (7 tools).
DROPPED_OSINT_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "nexfil",
        "detectdee",
        "ghosttrack",
        "userrecon",
        "socialpath",
        "thorndyke",
        "tookie-osint",
    }
)

# Defensive invariant: keep and drop lists must remain strictly disjoint.
assert ACTIVE_OSINT_TOOLS.isdisjoint(DROPPED_OSINT_TOOLS), (
    f"OSINT tool overlap: {sorted(ACTIVE_OSINT_TOOLS & DROPPED_OSINT_TOOLS)}"
)


def normalize_tool_name(name: str) -> str:
    return (name or "").strip().lower().replace("_", "-")


def assert_tool_allowed(name: str) -> str:
    """Validate an OSINT tool name against the keep/drop registry.

    Raises ``ValueError`` for any dropped tool or tool not in ``ACTIVE_OSINT_TOOLS``.
    Returns the normalized tool name when allowed.
    """
    norm = normalize_tool_name(name)
    if norm in DROPPED_OSINT_TOOLS:
        raise ValueError(f"OSINT tool {name!r} is permanently dropped (abandoned/noisy)")
    if norm not in ACTIVE_OSINT_TOOLS:
        raise ValueError(f"OSINT tool {name!r} is not in ACTIVE_OSINT_TOOLS")
    return norm


# --------------------------------------------------------------------------- #
# Smart Identity Confidence Formula (>= 75 merge, -100 hard reject)
# --------------------------------------------------------------------------- #

# Positive evidence weights (calibrated so a single soft match never merges alone).
WEIGHT_VERIFIED_PHONE_MATCH: Final[int] = 45
WEIGHT_VERIFIED_EMAIL_MATCH: Final[int] = 45
WEIGHT_GSTIN_MATCH: Final[int] = 55
WEIGHT_PERMANENT_UID_MATCH: Final[int] = 60
WEIGHT_DOMAIN_MATCH: Final[int] = 20
WEIGHT_FULL_NAME_MATCH: Final[int] = 15
WEIGHT_CITY_OR_PIN_MATCH: Final[int] = 12
WEIGHT_AVATAR_PHASH_MATCH: Final[int] = 22
WEIGHT_BIO_LINK_CROSSREF: Final[int] = 18
WEIGHT_HANDLE_EXACT_MATCH: Final[int] = 14


@dataclass(frozen=True, slots=True)
class IdentitySignals:
    """Observed comparison signals between a candidate record and an existing entity."""

    # Hard-reject conflict / disqualification flags
    conflicting_permanent_uid: bool = False
    conflicting_gstin: bool = False
    conflicting_email_domain: bool = False
    conflicting_verified_phone: bool = False
    is_known_rival: bool = False
    is_bot_account: bool = False

    # Positive evidence flags
    permanent_uid_match: bool = False
    gstin_match: bool = False
    verified_phone_match: bool = False
    verified_email_match: bool = False
    domain_match: bool = False
    avatar_phash_match: bool = False
    bio_link_crossref: bool = False
    full_name_match: bool = False
    handle_exact_match: bool = False
    city_or_pin_match: bool = False

    # Optional explicit penalty for weak/contradictory soft hints
    soft_penalty: int = 0


@dataclass(frozen=True, slots=True)
class IdentityConfidenceResult:
    score: int
    decision: Literal["merge", "review", "reject"]
    hard_rejected: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def should_merge(self) -> bool:
        return self.decision == "merge" and not self.hard_rejected and self.score >= MERGE_THRESHOLD


def compute_identity_confidence(signals: IdentitySignals) -> IdentityConfidenceResult:
    """Evaluate the Smart Identity Confidence Formula.

    Returns ``score == -100`` and ``decision == "reject"`` immediately on any
    conflicting immutable identifier or rival/bot flag. Otherwise sums positive
    evidence (minus any ``soft_penalty``) and merges iff ``score >= 75``.
    """
    hard_reasons: list[str] = []
    if signals.conflicting_permanent_uid:
        hard_reasons.append("conflicting_permanent_uid")
    if signals.conflicting_gstin:
        hard_reasons.append("conflicting_gstin")
    if signals.conflicting_email_domain:
        hard_reasons.append("conflicting_email_domain")
    if signals.conflicting_verified_phone:
        hard_reasons.append("conflicting_verified_phone")
    if signals.is_known_rival:
        hard_reasons.append("known_rival")
    if signals.is_bot_account:
        hard_reasons.append("bot_account")

    if hard_reasons:
        return IdentityConfidenceResult(
            score=HARD_REJECT_SCORE,
            decision="reject",
            hard_rejected=True,
            reasons=tuple(hard_reasons),
        )

    score = 0
    reasons: list[str] = []
    evidence: list[tuple[bool, int, str]] = [
        (signals.permanent_uid_match, WEIGHT_PERMANENT_UID_MATCH, "permanent_uid_match"),
        (signals.gstin_match, WEIGHT_GSTIN_MATCH, "gstin_match"),
        (signals.verified_phone_match, WEIGHT_VERIFIED_PHONE_MATCH, "verified_phone_match"),
        (signals.verified_email_match, WEIGHT_VERIFIED_EMAIL_MATCH, "verified_email_match"),
        (signals.avatar_phash_match, WEIGHT_AVATAR_PHASH_MATCH, "avatar_phash_match"),
        (signals.domain_match, WEIGHT_DOMAIN_MATCH, "domain_match"),
        (signals.bio_link_crossref, WEIGHT_BIO_LINK_CROSSREF, "bio_link_crossref"),
        (signals.full_name_match, WEIGHT_FULL_NAME_MATCH, "full_name_match"),
        (signals.handle_exact_match, WEIGHT_HANDLE_EXACT_MATCH, "handle_exact_match"),
        (signals.city_or_pin_match, WEIGHT_CITY_OR_PIN_MATCH, "city_or_pin_match"),
    ]
    for flag, weight, label in evidence:
        if flag:
            score += weight
            reasons.append(label)

    if signals.soft_penalty > 0:
        score -= int(signals.soft_penalty)
        reasons.append(f"soft_penalty:-{int(signals.soft_penalty)}")

    score = max(HARD_REJECT_SCORE, min(100, score))
    if score >= MERGE_THRESHOLD:
        decision: Literal["merge", "review", "reject"] = "merge"
    elif score >= 40:
        decision = "review"
    else:
        decision = "reject"

    return IdentityConfidenceResult(
        score=score,
        decision=decision,
        hard_rejected=False,
        reasons=tuple(reasons),
    )


# --------------------------------------------------------------------------- #
# 6-layer confidence-gated deep digital footprint enrichment DAG
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class EnrichmentLayerSpec:
    layer: int
    name: str
    description: str
    min_confidence: int
    tools: tuple[str, ...]
    depends_on: tuple[int, ...] = ()
    requires_contact_consent: bool = False
    produces: tuple[str, ...] = ()


ENRICHMENT_DAG: Final[tuple[EnrichmentLayerSpec, ...]] = (
    EnrichmentLayerSpec(
        layer=1,
        name="signal_ingest_and_hygiene",
        description="Adaptive TLS/HTTP3 signal ingest, bot/rival filtering, and handle normalization.",
        min_confidence=0,
        tools=("scrapling", "pydoll", "zendriver"),
        depends_on=(),
        produces=("normalized_handle", "source_url", "raw_signal"),
    ),
    EnrichmentLayerSpec(
        layer=2,
        name="single_binary_handle_sweep",
        description="High-speed Go/Rust single-binary username sweep with content validation.",
        min_confidence=25,
        tools=("enola", "vesper", "naminter", "socialscan"),
        depends_on=(1,),
        produces=("verified_profiles", "display_names", "avatar_urls"),
    ),
    EnrichmentLayerSpec(
        layer=3,
        name="evidence_first_crossmatch",
        description="Evidence-first deep profile & domain cross-matching before CRM writes.",
        min_confidence=45,
        tools=("maigret", "ominis-osint", "toutatis", "theharvester", "clearfront"),
        depends_on=(2,),
        produces=("bio_links", "company_domain", "location_clues"),
    ),
    EnrichmentLayerSpec(
        layer=4,
        name="contact_discovery_and_verification",
        description="Consent-gated email/phone discovery & AfterShip/email-verifier validation.",
        min_confidence=60,
        tools=("holehe", "zehef", "protonscope", "email-verifier"),
        depends_on=(3,),
        requires_contact_consent=True,
        produces=("email", "email_verified", "phone_e164", "wa_status"),
    ),
    EnrichmentLayerSpec(
        layer=5,
        name="registry_and_graph_corroboration",
        description="Registry/GSTIN/CIN corroboration and graph resolution using confidence formula.",
        min_confidence=70,
        tools=("spiderfoot", "osint-agent-skills"),
        depends_on=(3,),
        produces=("gstin", "cin", "identity_score", "pin_code"),
    ),
    EnrichmentLayerSpec(
        layer=6,
        name="map_gate_and_crm_commit",
        description="Contactable-Only Map Gate classification (DUAL_GOLD/SINGLE_READY/HANDLE_ONLY) & publish.",
        min_confidence=75,
        tools=("clearfront",),
        depends_on=(4, 5),
        produces=("contact_tier", "contact_badge", "crm_ready"),
    ),
)

ENRICHMENT_DAG_BY_LAYER: Final[Mapping[int, EnrichmentLayerSpec]] = {
    spec.layer: spec for spec in ENRICHMENT_DAG
}

# Validate at import that every tool in the DAG is explicitly allowed.
for _spec in ENRICHMENT_DAG:
    for _tool in _spec.tools:
        assert_tool_allowed(_tool)


def should_advance_layer(
    target_layer: int,
    *,
    confidence_score: int,
    completed_layers: set[int] | frozenset[int],
    hard_rejected: bool = False,
    contact_consent: bool = False,
) -> tuple[bool, str]:
    """Gate whether an entity may advance to ``target_layer`` of the 6-layer DAG."""
    if hard_rejected or confidence_score <= HARD_REJECT_SCORE:
        return False, "hard_rejected"
    spec = ENRICHMENT_DAG_BY_LAYER.get(target_layer)
    if spec is None:
        return False, f"unknown_layer:{target_layer}"
    missing_deps = [d for d in spec.depends_on if d not in completed_layers]
    if missing_deps:
        return False, f"missing_dependencies:{missing_deps}"
    if spec.requires_contact_consent and not contact_consent:
        return False, "contact_consent_required"
    if confidence_score < spec.min_confidence:
        return False, f"confidence_below_gate:{confidence_score}<{spec.min_confidence}"
    return True, "allowed"


# --------------------------------------------------------------------------- #
# Lead priority score (public-data enrichment): contactability + evidence
# --------------------------------------------------------------------------- #

#: Contactability weights. Email and phone are direct contact channels; a
#: website alone is a *route* to contact, not contact itself, so it pays least.
LEAD_WEIGHT_EMAIL: Final[int] = 35
LEAD_WEIGHT_PHONE: Final[int] = 30
LEAD_WEIGHT_WEBSITE: Final[int] = 15
#: Evidence strength pays per distinct provenance observation and saturates:
#: the 6th copy of one page must not outrank a second real channel.
LEAD_EVIDENCE_PER_SOURCE: Final[int] = 3
LEAD_EVIDENCE_CAP: Final[int] = 15
#: Freshness pays 5 points inside the grace window and decays linearly to 0
#: at 180 days. An *unknown* age pays a neutral 2: penalising "we did not
#: record when" as if it were stale would bury every legacy row.
LEAD_FRESHNESS_MAX: Final[int] = 5
LEAD_FRESHNESS_GRACE_DAYS: Final[int] = 30
LEAD_FRESHNESS_SPAN_DAYS: Final[int] = 180
LEAD_FRESHNESS_UNKNOWN: Final[int] = 2


@dataclass(frozen=True, slots=True)
class LeadPriorityResult:
    """0-100 priority with every input visible; monotonic in each input."""

    score: int
    band: str  # high | medium | low
    inputs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"lead_score": self.score, "lead_band": self.band, "lead_inputs": dict(self.inputs)}


def compute_lead_priority(
    *,
    has_email: bool = False,
    has_phone: bool = False,
    has_website: bool = False,
    provenance_count: int = 0,
    age_days: int | None = None,
) -> LeadPriorityResult:
    """Small, legible priority score. No ML; the ONNX gate already ran upstream.

    ``score = contactability(<=80) + evidence(<=15) + freshness(<=5)``.
    Adding any real channel, any further distinct provenance source, or
    freshness can only raise the score, never lower it.
    """
    contactability = (
        (LEAD_WEIGHT_EMAIL if has_email else 0)
        + (LEAD_WEIGHT_PHONE if has_phone else 0)
        + (LEAD_WEIGHT_WEBSITE if has_website else 0)
    )
    evidence = min(LEAD_EVIDENCE_CAP, max(0, int(provenance_count)) * LEAD_EVIDENCE_PER_SOURCE)
    if age_days is None:
        freshness = LEAD_FRESHNESS_UNKNOWN
    elif int(age_days) <= LEAD_FRESHNESS_GRACE_DAYS:
        freshness = LEAD_FRESHNESS_MAX
    else:
        decayed = LEAD_FRESHNESS_MAX - (int(age_days) - LEAD_FRESHNESS_GRACE_DAYS) // 30
        freshness = max(0, decayed)
    score = max(0, min(100, contactability + evidence + freshness))
    band = "high" if score >= 70 else "medium" if score >= 45 else "low"
    return LeadPriorityResult(
        score=score,
        band=band,
        inputs={
            "has_email": bool(has_email),
            "has_phone": bool(has_phone),
            "has_website": bool(has_website),
            "provenance_count": max(0, int(provenance_count)),
            "age_days": None if age_days is None else int(age_days),
            "contactability": contactability,
            "evidence_points": evidence,
            "freshness_points": freshness,
        },
    )


def get_layer_summary() -> list[dict[str, Any]]:
    """Serializable view of the 6-layer DAG for ops/diagnostics."""
    return [
        {
            "layer": s.layer,
            "name": s.name,
            "min_confidence": s.min_confidence,
            "tools": list(s.tools),
            "depends_on": list(s.depends_on),
            "requires_contact_consent": s.requires_contact_consent,
            "produces": list(s.produces),
        }
        for s in ENRICHMENT_DAG
    ]
