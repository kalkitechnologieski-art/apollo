"""Offline unit tests for collectors/gbp_reviewer_enrich.py."""

from __future__ import annotations

from collectors.agentic_pivot import PivotCandidate
from collectors.gbp_reviewer_enrich import (
    GbpReviewerSeed,
    PastReviewPlace,
    build_reviewer_queries,
    enrich_gbp_reviewer,
    infer_reviewer_city,
)


def test_infer_reviewer_city_ignores_travel_outlier() -> None:
    past = (
        PastReviewPlace(place_name="Domino's Pizza", address="Kankarbagh, Patna, Bihar"),
        PastReviewPlace(place_name="Bikanervala Cafe", address="Boring Road, Patna"),
        PastReviewPlace(place_name="City Dental Care", address="Danapur, Patna 801503"),
        PastReviewPlace(place_name="Beach Shack", address="Calangute, Goa"),
    )
    inferred = infer_reviewer_city(past)
    assert inferred.city == "Patna"
    assert inferred.matched_count == 3
    assert inferred.total_with_city == 4
    assert inferred.confidence == 0.75


def test_sashi_kumar_patna_gbp_reviewer_to_hiringpanda_dual_gold() -> None:
    """Reproduces the exact real-world flow: past reviews -> Patna -> photo match -> website contacts."""
    seed = GbpReviewerSeed(
        review_id="rev-sashi-1",
        reviewer_name="Sashi Kumar",
        competitor_name="Astrologer Sharma Patna",
        rating=5,
        review_text="Good guidance for business growth",
        past_reviews=(
            PastReviewPlace(place_name="Oven Story Pizza", address="Fraser Road, Patna"),
            PastReviewPlace(place_name="KFC Danapur", address="Danapur, Patna, Bihar"),
            PastReviewPlace(place_name="Cafe Hideout", address="Patna"),
            PastReviewPlace(place_name="Hotel Sea View", address="Goa"),
        ),
    )

    queries = build_reviewer_queries(seed.reviewer_name, "Patna")
    assert '"Sashi Kumar" "Patna"' in queries

    def fake_search(q: str) -> list[PivotCandidate]:
        if "Sashi Kumar" in q and "Patna" in q:
            return [
                PivotCandidate(
                    url="https://www.parashospitals.com/patna/doctor/dr-shashi-kumar",
                    title="Dr. Shashi Kumar - Nephrologist Patna",
                    snippet="Director of Nephrology at Paras HMRI Hospital, Patna.",
                    platform="web",
                    avatar_phash_match=False,
                ),
                PivotCandidate(
                    url="https://hiringpanda.in/contact/index.php",
                    title="Sashi Kumar - Founder, Hiring Panda | Patna",
                    snippet="Hiring Panda staffing firm, Danapur, Patna, Bihar.",
                    platform="web",
                    avatar_phash_match=True,
                ),
            ]
        return []

    def fake_fetch(url: str) -> str:
        if "hiringpanda.in" in url:
            return "Contact Sashi Kumar: sashi@hiringpanda.in | Phone: +91 91423 09982 | Danapur, Patna 801503"
        return "Paras Hospital Patna"

    res = enrich_gbp_reviewer(seed, search_fn=fake_search, fetch_fn=fake_fetch)
    assert res.inferred_city.city == "Patna"
    assert res.inferred_city.confidence == 0.75
    assert res.matched_candidate is not None
    assert "hiringpanda.in" in res.matched_candidate.url
    assert res.identity is not None
    assert res.identity.should_merge is True
    assert res.contacts.emails == ("sashi@hiringpanda.in",)
    assert res.contacts.wa_e164 == ("919142309982",)
    assert res.contact_tier == "DUAL_GOLD"
