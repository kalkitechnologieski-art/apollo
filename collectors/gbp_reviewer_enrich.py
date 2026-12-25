"""Google Maps (GBP) reviewer enrichment with past-review city clustering.

Models the exact real-world operator flow on **publicly visible** Google Maps data:

1. **Past-review city clustering (`infer_reviewer_city`)** — reads the reviewer's
   public past review locations (e.g. a pizza shop in Patna, a cafe in Patna, a
   clinic in Danapur/Patna, and 1 outlier trip) and infers their dominant home city
   plus confidence ratio (e.g. ``city="Patna", confidence=0.75``).
2. **Targeted search pivot** — builds queries like ``"Sashi Kumar" "Patna"``
   (reusing :mod:`collectors.agentic_pivot`) through self-hosted SearXNG.
3. **Visual + identity disambiguation** — ranks candidate profiles (LinkedIn,
   company websites, directories) using :mod:`collectors.identity_confidence`
   (city overlap, name match, optional ``avatar_phash_match`` from
   :mod:`collectors.vision_quality`) so lookalikes (e.g. doctors or judges sharing
   the same name) are rejected.
4. **Public contact page crawl** — extracts business emails, ``wa.me/`` links,
   and normalized Indian mobile numbers (``91[6-9]\\d{9}``) from candidate text
   and/or fetched official contact pages (direct VPS IP, 0 MB proxy).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Literal
from urllib.request import Request, urlopen

from collectors.agentic_pivot import (
    ExtractedContacts,
    PivotCandidate,
    SignalSeed,
    extract_cities,
    extract_contacts_from_text,
    query_searxng,
)
from collectors.identity_confidence import (
    IdentityConfidenceResult,
    IdentitySignals,
    compute_identity_confidence,
)


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class PastReviewPlace:
    """One public place from a Google Maps reviewer's contribution history."""

    place_name: str
    address: str = ""
    city: str = ""
    review_text: str = ""


@dataclass(frozen=True, slots=True)
class CityInference:
    """Dominant home city inferred from a reviewer's past review cluster."""

    city: str | None
    confidence: float
    matched_count: int
    total_with_city: int
    distribution: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class GbpReviewerSeed:
    """Public metadata visible on a competitor's Google Maps review."""

    review_id: str
    reviewer_name: str
    competitor_name: str
    rating: int
    review_text: str
    past_reviews: tuple[PastReviewPlace, ...] = ()
    avatar_url: str = ""
    avatar_local_path: str | None = None
    review_url: str = ""
    fallback_city: str = ""


@dataclass(frozen=True, slots=True)
class GbpEnrichmentResult:
    """Final structured result for a Google Maps reviewer enrichment run."""

    review_id: str
    reviewer_name: str
    inferred_city: CityInference
    queries: tuple[str, ...] = ()
    matched_candidate: PivotCandidate | None = None
    identity: IdentityConfidenceResult | None = None
    contacts: ExtractedContacts = field(default_factory=ExtractedContacts)
    contact_tier: Literal["DUAL_GOLD", "SINGLE_READY", "SIGNAL_ONLY"] = "SIGNAL_ONLY"
    reason: str = ""


# --------------------------------------------------------------------------- #
# Step 1: Majority-city clustering from past reviews
# --------------------------------------------------------------------------- #


def infer_reviewer_city(
    past_reviews: tuple[PastReviewPlace, ...] | list[PastReviewPlace],
    *,
    fallback_city: str = "",
) -> CityInference:
    """Infer a reviewer's likely home city from the cluster of places they reviewed.

    Example: 3 Patna reviews (pizza shop, bakery, clinic) + 1 Goa holiday review
    -> ``CityInference(city="Patna", confidence=0.75, matched_count=3, total_with_city=4)``.
    """
    counts: Counter[str] = Counter()
    for place in past_reviews:
        found: list[str] = []
        if place.city.strip():
            extracted = extract_cities(place.city)
            found = extracted if extracted else [place.city.strip().title()]
        else:
            found = extract_cities(f"{place.place_name} {place.address}")
        # Count at most once per review so one verbose address cannot skew the vote.
        if found:
            counts[found[0]] += 1

    total = sum(counts.values())
    if total == 0:
        fb = fallback_city.strip().title() or None
        return CityInference(city=fb, confidence=0.0, matched_count=0, total_with_city=0, distribution=())

    ranked = tuple(counts.most_common())
    top_city, top_count = ranked[0]
    confidence = round(top_count / float(total), 2)
    return CityInference(
        city=top_city,
        confidence=confidence,
        matched_count=top_count,
        total_with_city=total,
        distribution=ranked,
    )


# --------------------------------------------------------------------------- #
# Step 2: Query builder & direct public page fetch
# --------------------------------------------------------------------------- #


def build_reviewer_queries(reviewer_name: str, city: str | None, *, max_queries: int = 4) -> list[str]:
    """Generate targeted search queries combining reviewer name + inferred city."""
    name = reviewer_name.strip()
    if not name:
        return []
    queries: list[str] = []
    if city:
        queries.append(f'"{name}" "{city}"')
        queries.append(f'"{name}" "{city}" (site:linkedin.com/in OR "founder" OR "director" OR "contact")')
        queries.append(f'"{name}" "{city}" ("email" OR "whatsapp" OR "phone")')
    else:
        queries.append(f'"{name}" site:linkedin.com/in')
        queries.append(f'"{name}" ("founder" OR "contact" OR "email")')
    return queries[:max_queries]


def fetch_public_page_text(url: str, *, timeout_s: float = 8.0, max_bytes: int = 120_000) -> str:
    """Fetch a public web page directly (0 MB proxy) and strip rough HTML tags."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; KALKI-Enrich/1.0)",
            "Accept": "text/html,application/xhtml+xml,text/plain",
        },
    )
    try:
        with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - public http/https URL
            raw = resp.read(max_bytes).decode("utf-8", errors="replace")
    except Exception:
        return ""
    # Fast lightweight tag strip without extra deps.
    import re  # noqa: PLC0415

    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


# --------------------------------------------------------------------------- #
# Step 3: Disambiguation & end-to-end pipeline
# --------------------------------------------------------------------------- #


def _score_reviewer_candidate(
    name: str,
    inferred_city: str | None,
    candidate: PivotCandidate,
    contacts: ExtractedContacts,
    *,
    avatar_matched: bool,
) -> IdentityConfidenceResult:
    blob = f"{candidate.title} {candidate.snippet} {candidate.public_text} {candidate.url}".lower()
    full_name_match = bool(name.strip() and name.strip().lower() in blob)
    city_match = bool(
        inferred_city
        and (
            inferred_city.lower() in blob
            or any(c.lower() == inferred_city.lower() for c in contacts.cities)
        )
    )
    # Business/founder pages with verified contact info + city + name + avatar match cross >=75 easily.
    signals = IdentitySignals(
        full_name_match=full_name_match,
        city_or_pin_match=city_match,
        avatar_phash_match=avatar_matched,
        bio_link_crossref=candidate.bio_link_crossref or (full_name_match and city_match and contacts.has_contact),
        domain_match=bool(candidate.platform == "web" and contacts.emails),
    )
    return compute_identity_confidence(signals)


def enrich_gbp_reviewer(
    seed: GbpReviewerSeed,
    *,
    search_fn: Callable[[str], list[PivotCandidate]] | None = None,
    fetch_fn: Callable[[str], str] | None = None,
    avatar_match_fn: Callable[[GbpReviewerSeed, PivotCandidate], bool] | None = None,
    min_score: int = 45,
) -> GbpEnrichmentResult:
    """Run the full past-review-city -> search -> disambiguate -> contact crawl pipeline."""
    city_info = infer_reviewer_city(seed.past_reviews, fallback_city=seed.fallback_city)
    queries = build_reviewer_queries(seed.reviewer_name, city_info.city)
    if not queries:
        return GbpEnrichmentResult(
            review_id=seed.review_id,
            reviewer_name=seed.reviewer_name,
            inferred_city=city_info,
            reason="empty_reviewer_name",
        )

    search = search_fn or query_searxng
    fetch = fetch_fn or fetch_public_page_text
    seen_urls: set[str] = set()

    best_cand: PivotCandidate | None = None
    best_id: IdentityConfidenceResult | None = None
    best_contacts = ExtractedContacts()

    for q in queries:
        for cand in search(q):
            if cand.url in seen_urls:
                continue
            seen_urls.add(cand.url)

            # Skip fetching LinkedIn HTML directly (auth-walled); fetch open business sites.
            extra_text = ""
            if cand.platform == "web" and not cand.public_text:
                extra_text = fetch(cand.url)

            combined_text = "\n".join(p for p in (cand.title, cand.snippet, cand.public_text, extra_text) if p)
            contacts = extract_contacts_from_text(combined_text)
            avatar_matched = cand.avatar_phash_match or (
                bool(avatar_match_fn(seed, cand)) if avatar_match_fn is not None else False
            )
            identity = _score_reviewer_candidate(
                seed.reviewer_name,
                city_info.city,
                cand,
                contacts,
                avatar_matched=avatar_matched,
            )
            if identity.hard_rejected or identity.score < min_score:
                continue

            if best_id is None or (
                identity.score,
                int(contacts.has_contact),
                len(contacts.emails) + len(contacts.wa_e164),
            ) > (
                best_id.score,
                int(best_contacts.has_contact),
                len(best_contacts.emails) + len(best_contacts.wa_e164),
            ):
                best_cand = cand
                best_id = identity
                best_contacts = contacts

    # Ensure inferred city is preserved even if the matched snippet omitted it.
    if city_info.city and city_info.city not in best_contacts.cities:
        best_contacts = ExtractedContacts(
            emails=best_contacts.emails,
            wa_e164=best_contacts.wa_e164,
            wa_native_links=best_contacts.wa_native_links,
            cities=(city_info.city, *best_contacts.cities),
            ocr_text=best_contacts.ocr_text,
        )

    return GbpEnrichmentResult(
        review_id=seed.review_id,
        reviewer_name=seed.reviewer_name,
        inferred_city=city_info,
        queries=tuple(queries),
        matched_candidate=best_cand,
        identity=best_id,
        contacts=best_contacts,
        contact_tier=best_contacts.contact_tier,
        reason="contact_found" if best_contacts.has_contact else "no_public_contact",
    )


def to_signal_seed(seed: GbpReviewerSeed, city_info: CityInference) -> SignalSeed:
    """Convert a GBP reviewer seed into an :class:`agentic_pivot.SignalSeed` if needed."""
    return SignalSeed(
        signal_id=seed.review_id,
        platform="gbp",
        handle=seed.reviewer_name,
        full_name=seed.reviewer_name,
        comment_text=seed.review_text,
        city_hint=city_info.city or "",
        source_url=seed.review_url,
        intent_score=80,
    )
