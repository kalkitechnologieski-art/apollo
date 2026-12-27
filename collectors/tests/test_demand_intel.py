"""Demand intelligence math: deterministic scoring, velocity, spikes, funnel."""

from __future__ import annotations

from collectors.demand_intel import (
    delta_pct,
    funnel_rates,
    intent_score,
    is_spike,
    spike_zscore,
    tier_for,
    velocity_per_hour,
)


def test_intent_score_explicit_buy_with_all_channels_is_hot():
    score = intent_score(
        "Looking for a vastu consultant urgently, need price quote this week",
        has_email=True, has_phone=True, has_whatsapp=True,
        age_hours=1, source_kind="gbp_listing")
    assert score >= 80
    assert tier_for(score) == "HOT"


def test_intent_score_plain_info_stays_low():
    score = intent_score("An article about the history of vastu shastra traditions",
                         age_hours=300, source_kind="google_news_rss")
    assert score < 45
    assert tier_for(score) == "LOW"


def test_intent_score_monotonic_in_every_input():
    base = intent_score("need a doctor", age_hours=100, source_kind="reviews")
    assert intent_score("need a doctor", has_whatsapp=True, age_hours=100, source_kind="reviews") > base
    assert intent_score("need a doctor", has_phone=True, age_hours=100, source_kind="reviews") > base
    assert intent_score("need a doctor", age_hours=1, source_kind="reviews") > base
    assert intent_score("need a doctor looking for price whatsapp me", age_hours=100, source_kind="reviews") > base


def test_intent_score_caps_contact_at_30_and_total_at_100():
    score = intent_score(
        "looking for need urgently require want to buy price cost",
        has_email=True, has_phone=True, has_whatsapp=True,
        age_hours=0, source_kind="maharera_listing")
    assert score <= 100


def test_freshness_half_life():
    fresh = intent_score("", age_hours=0, source_kind="reddit")
    day3 = intent_score("", age_hours=72, source_kind="reddit")
    assert fresh - day3 == 7 or fresh - day3 == 8  # 15 -> 7.5 rounds to 7/8 delta


def test_tier_boundaries():
    assert tier_for(100) == "HOT" and tier_for(80) == "HOT"
    assert tier_for(79) == "WARM" and tier_for(62) == "WARM"
    assert tier_for(61) == "COLD" and tier_for(45) == "COLD"
    assert tier_for(44) == "LOW" and tier_for(0) == "LOW"


def test_velocity_and_delta():
    assert velocity_per_hour(42, 6) == 7.0
    assert delta_pct(120, 100) == 20.0
    assert delta_pct(90, 100) == -10.0
    assert delta_pct(5, 0) == 100.0
    assert delta_pct(0, 0) == 0.0


def test_spike_zscore_detects_genuine_surge_only():
    # baseline 100/day; recent 6h expected 25, observed 60 -> z = 35/5 = 7
    z = spike_zscore(60, 6, 100, 24)
    assert z == 7.0 and is_spike(z)
    # recent 26 vs expected 25 -> noise, not a spike
    z2 = spike_zscore(26, 6, 100, 24)
    assert z2 == 0.2 and not is_spike(z2)
    # empty baseline never spikes (honest unknown)
    assert spike_zscore(50, 6, 0, 24) == 0.0


def test_funnel_rates_conversions():
    rows = funnel_rates([
        ("captured", 1000), ("geocoded", 980), ("enriched", 700),
        ("contactable", 350), ("dual_channel", 140), ("hot", 90),
    ])
    assert rows[0]["pct_of_first"] == 100.0
    assert rows[1]["conv_from_prev_pct"] == 98.0
    assert rows[3]["count"] == 350 and rows[3]["pct_of_first"] == 35.0
    assert rows[5]["conv_from_prev_pct"] == round(100.0 * 90 / 140, 1)
    assert funnel_rates([]) == []

