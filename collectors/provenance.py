"""Provenance: the four source tiers, and the confidence maths they imply.

CONTRACT §6 fixes ``osint_provenance.source_tier`` to
``official_gov | platform_primary | cross_match | inferred``. Those are *evidence
classes*, not waterfall steps: a Tier0 call to a platform's own JSON API is
``platform_primary``, a Tier3 crawl of a ministry PDF is ``official_gov``. The
waterfall tier is carried alongside it because the two questions are different — what kind of source,
and what it cost us — but only the first belongs in ``osint_provenance``. The cost lives in
``enrichment_jobs.tier`` and the per-hop cost rows, which is where an owner finds "why is enrichment
slow for this tenant" without the evidence table having to double as a billing log.

The rule the rest of the engine leans on: a row without a provenance record does not get written. That
is enforced here by raising, not by convention in the caller. ``to_row`` also refuses an
``official_gov`` claim with no URL, because the alternative — demoting the tier so the insert passes —
silently rewrites what kind of evidence we hold.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Final, Mapping
from uuid import uuid4

from collectors.base import redact_text

ENTITY_ROLES: Final[tuple[str, ...]] = ("consumer", "competitor", "bot", "suppressed")


class SourceTier(str, Enum):
    OFFICIAL_GOV = "official_gov"
    PLATFORM_PRIMARY = "platform_primary"
    CROSS_MATCH = "cross_match"
    INFERRED = "inferred"


#: Starting confidence per class, and why:
#:  official_gov 95 — a registry row the state publishes about a business; wrong
#:    enough to change, never wrong about existing. Not 100: registries lag.
#:  platform_primary 85 — the platform describing its own user. High, but a
#:    display name is self-declared and a handle can be squatting.
#:  cross_match 70 — two independent pages agreeing. The number is the average
#:    agreement rate we saw on the pilot set, and it stays under primary because
#:    both pages can copy each other.
#:  inferred 45 — a model or a heuristic spoke. Under the gate's 55 drop line on
#:    purpose: an inferred value alone must never be enough to pass a consumer.
BASE_CONFIDENCE: Final[Mapping[SourceTier, int]] = {
    SourceTier.OFFICIAL_GOV: 95,
    SourceTier.PLATFORM_PRIMARY: 85,
    SourceTier.CROSS_MATCH: 70,
    SourceTier.INFERRED: 45,
}

#: Corroboration pays, but saturates fast. Five copies of one blog post are not
#: five sources; capping at +10 stops link-farms from manufacturing authority.
CORROBORATION_BOOST: Final[int] = 5
CORROBORATION_CAP: Final[int] = 10

#: Freshness. A 2023 "looking for a wedding photographer" signal is not a lead.
#: No decay for the first 30 days (a campaign cycle), then 1 point per day to a
#: floor of 10, at which point it is archive-only.
DECAY_GRACE_DAYS: Final[int] = 30
DECAY_PER_DAY: Final[int] = 1
#: Total decay is capped. A GSTIN does not become false by ageing; it becomes
#: *unverified*. Without a cap, a two-year-old registry row would sink below an
#: inference, which is backwards.
DECAY_MAX: Final[int] = 25
CONFIDENCE_FLOOR: Final[int] = 10

#: Anything we could not corroborate and only guessed keeps its ceiling here, so
#: a downstream sort can never mistake an inference for a registry fact.
INFERRED_CEILING: Final[int] = 54


class ProvenanceMissing(ValueError):
    """Raised instead of writing a row we could not later explain."""


def as_utc(raw: Any) -> datetime:
    """Whatever a collector printed as ``observed_at``, as a naive UTC DATETIME(3).

    Naive on purpose, matching ``api/app/core/db.py::utcnow``: the session runs ``+00:00``, and an
    aware bind renders with an offset that then has to be reconciled against ``chk_signal_occurred``.
    Truncated to milliseconds because the column is DATETIME(3) and a rounded-up microsecond can push
    ``occurred_at`` past the server's ``NOW(6)``. The offset is consumed *before* that flooring, not
    sliced away: an earlier ``text[:26]`` silently dropped ``+05:30``, so a collector stamp arrived five
    and a half hours early and the naive-UTC contract was met by the letter and broken by the intent.

    The fallback is *now*, not NULL. ``retrieved_at`` is NOT NULL and a refused provenance row does not
    surface as "missing evidence" anywhere the owner looks — the entity keeps its score and the console
    reads as if it had been attested. An imprecise timestamp is honest about being imprecise; a NULL
    would have to be an error the caller is forced to handle.
    """
    def _floor(value: datetime) -> datetime:
        base = value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
        return base.replace(microsecond=(base.microsecond // 1000) * 1000)

    now = _floor(datetime.now(timezone.utc))
    if isinstance(raw, datetime):
        return _floor(raw)
    text = str(raw or "").strip()
    if not text:
        return now
    try:
        return _floor(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return now
    # seconds vs milliseconds, the same way the api reads an epoch
    return _floor(datetime.fromtimestamp(number / 1000 if number > 1e11 else number, timezone.utc))


@dataclass(frozen=True, slots=True)
class Provenance:
    org8: str
    source_tier: SourceTier
    confidence: int
    collected_tier: int
    platform: str
    source_url: str | None = None
    entity_role: str = "consumer"
    role_reason: str = ""
    gate_score: int | None = None
    rule_id: str | None = None
    signal_sha256: str = ""
    observed_at: str = ""
    notes: tuple[str, ...] = ()

    def to_row(self, entity_id: str, *, org_id: str, field_name: str = "identity",
               signal_id: str | None = None) -> dict[str, Any]:
        """Column-shaped dict for the tenant ``osint_provenance`` insert.

        The keys ARE the DDL's columns in insert order: ``worker/db.py::_provenance_insert`` builds the
        statement from ``.values()``, so a key added or moved here moves the SQL with it. This is the
        same twelve columns ``api/app/services/tenant_store.py::PROVENANCE_INSERT`` writes, including
        ``field_name or "identity"`` and the ``field|url`` value hash, because two writers of the audit
        trail must produce rows the console can read without knowing which one wrote them.

        The fields this dataclass carries that are NOT columns live in the table that models that axis,
        which is a mapping rather than a loss: ``collected_tier`` is the cost of the capture and rides
        ``enrichment_jobs.tier`` and ``enrichment_hop_costs``; ``rule_id`` is a property of the signal
        and rides ``osint_signals.rule_id``; ``gate_score`` is the verdict on the person and lands in
        ``osint_entities.consumer_score``; ``role_reason`` explains a classification, so it sits with
        the classified row (``notes``, ``suppression_reason``); ``signal_sha256`` exists only to de-dupe,
        and 001 made ``uq_signal_origin`` the key instead of a second digest column.
        """
        url = (self.source_url or "").strip()[:500]
        if self.source_tier is SourceTier.OFFICIAL_GOV and len(url) < 12:
            # chk_provenance_official_has_url refuses the row, and no fix on this side is acceptable:
            # inventing a URL fabricates the source, and demoting the tier to dodge the CHECK turns a
            # registry fact into a cross-match, which is the lie the CHECK exists to prevent.
            raise ProvenanceMissing(
                f"official_gov claim from {self.platform} has no source_url to cite; refusing the write"
            )
        field = (field_name or "identity").strip()[:64]
        return {
            "id": str(uuid4()),
            "org_id": org_id,
            "entity_id": entity_id,
            "signal_id": signal_id,
            "field_name": field,
            "value_hash": hashlib.sha256(f"{field}|{url}".encode("utf-8", "ignore")).hexdigest(),
            "source_tier": self.source_tier.value,
            "source_url": url or None,
            "source_label": self.platform.strip()[:160] or None,
            "retrieved_at": as_utc(self.observed_at),
            "collector": "worker",
            "confidence": max(0, min(100, int(self.confidence))),
        }


def compute_confidence(
    source_tier: SourceTier,
    *,
    corroborations: int = 0,
    age_days: int = 0,
    cached: bool = False,
) -> int:
    """Pure, bounded, and explainable. The number is the whole point."""
    base = BASE_CONFIDENCE[source_tier]
    score = base + min(CORROBORATION_CAP, max(0, int(corroborations)) * CORROBORATION_BOOST)
    if age_days > DECAY_GRACE_DAYS:
        score -= min(DECAY_MAX, (int(age_days) - DECAY_GRACE_DAYS) * DECAY_PER_DAY)
    if cached:
        # A cached copy is a *older* observation, not an independent one.
        score -= 5
    if source_tier is SourceTier.INFERRED:
        score = min(score, INFERRED_CEILING)
    return max(CONFIDENCE_FLOOR, min(100, int(score)))


def signal_digest(
    *,
    platform: str,
    entity_key: str,
    source_url: str | None,
    body: str = "",
) -> str:
    """sha256 of the *content*, used as the 7-day dedupe key and stored on the row.

    Lowercasing the URL path but not the query: platforms put cursor tokens in the
    query and those legitimately differ between two distinct signals.
    """
    url_part = (source_url or "").strip()
    material = f"{platform.lower()}|{entity_key.strip().lower()}|{url_part}|{body.strip()[:8000]}"
    return hashlib.sha256(material.encode("utf-8", "ignore")).hexdigest()


def assert_writable(prov: Provenance) -> None:
    """The gate every write path calls.

    An entity or signal reaching the DB with a NULL source_tier is the failure
    mode that makes the whole console unauditable six months later, so this is
    loud and it is unavoidable.
    """
    missing: list[str] = []
    if not isinstance(prov.source_tier, SourceTier):
        missing.append("source_tier")
    if prov.confidence is None or not (0 <= int(prov.confidence) <= 100):
        missing.append("confidence")
    if int(prov.collected_tier) not in (0, 1, 2, 3):
        missing.append("collected_tier")
    if prov.entity_role not in ENTITY_ROLES:
        missing.append("entity_role")
    # A decision is only auditable if we kept the reason for it.
    if not prov.role_reason:
        missing.append("role_reason")
    if not (prov.org8 or "").strip():
        missing.append("org8")
    if missing:
        raise ProvenanceMissing("cannot write without: " + ",".join(sorted(missing)))


def build(
    *,
    org8: str,
    source_tier: SourceTier,
    collected_tier: int,
    platform: str,
    entity_role: str = "consumer",
    role_reason: str = "",
    source_url: str | None = None,
    corroborations: int = 0,
    age_days: int = 0,
    cached: bool = False,
    gate_score: int | None = None,
    rule_id: str | None = None,
    signal_sha256: str = "",
    observed_at: str = "",
    notes: tuple[str, ...] = (),
) -> Provenance:
    """Build + validate in one step, so no caller can forget the assert."""
    if not isinstance(source_tier, SourceTier):
        raise ProvenanceMissing("source_tier must be one of the four evidence classes")
    if not role_reason:
        raise ProvenanceMissing("role_reason must record which rule or gate score decided")
    prov = Provenance(
        org8=org8,
        source_tier=source_tier,
        confidence=compute_confidence(
            source_tier, corroborations=corroborations, age_days=age_days, cached=cached
        ),
        collected_tier=int(collected_tier),
        platform=platform,
        source_url=source_url,
        entity_role=entity_role,
        role_reason=redact_text(role_reason)[:120],
        gate_score=gate_score,
        rule_id=rule_id,
        signal_sha256=signal_sha256,
        observed_at=observed_at,
        notes=tuple(redact_text(n)[:200] for n in notes),
    )
    assert_writable(prov)
    return prov


def label_inferred(value: Any, *, rule: str) -> dict[str, Any]:
    """An inferred value is stamped ``inferred`` and stays that way.

    There is deliberately no promote(): the only way out of ``inferred`` is a
    second, independent observation that writes its own row. Silently upgrading a
    guess into a fact is how an OSINT product ends up texting the wrong person.
    """
    return {
        "value": value,
        "source_tier": SourceTier.INFERRED.value,
        "confidence": compute_confidence(SourceTier.INFERRED),
        "role_reason": rule,
        "promotable": False,
    }
