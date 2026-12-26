"""Offline unit tests for collectors/proxy_router.py and collectors/smart_brain.py."""

from __future__ import annotations

import json

import pytest

from collectors.agentic_pivot import PivotCandidate, SignalSeed
from collectors.gbp_reviewer_enrich import GbpReviewerSeed, PastReviewPlace
from collectors.proxy_router import ProxyBudgetTracker, resolve_proxy_for_lane
from collectors.smart_brain import ai_triage_signal, process_gbp_lead, process_social_lead


def test_direct_lanes_never_use_paid_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KALKI_PROXY_OSINT_URL", "http://u:p@gw.dataimpulse.com:823")
    for lane in ("telegram", "reddit", "ats", "dns", "website_direct", "email_verify"):
        url, reason = resolve_proxy_for_lane(lane)
        assert url is None
        assert reason == "direct_lane_zero_proxy"


def test_sticky_isolation_and_budget_guardrails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KALKI_PROXY_IG_URL", "http://ig@gw:823")
    monkeypatch.setenv("KALKI_PROXY_FB_URL", "http://fb@gw:823")
    monkeypatch.setenv("KALKI_PROXY_OSINT_URL", "http://osint@gw:823")

    tracker = ProxyBudgetTracker(budget_mb=100.0)
    ig_url, ig_reason = resolve_proxy_for_lane("instagram", budget=tracker)
    fb_url, fb_reason = resolve_proxy_for_lane("facebook", budget=tracker)
    assert ig_url == "http://ig@gw:823" and ig_reason.endswith("proxy_assigned")
    assert fb_url == "http://fb@gw:823" and fb_reason.endswith("proxy_assigned")

    # Website retry only uses proxy on 403/429/503.
    w_ok, _ = resolve_proxy_for_lane("website_403_retry", budget=tracker, direct_status_code=200)
    w_blk, _ = resolve_proxy_for_lane("website_403_retry", budget=tracker, direct_status_code=403)
    assert w_ok is None
    assert w_blk == "http://osint@gw:823"

    # 80%+: social fallback lanes pause to reserve the remaining budget for
    # high-ROI lanes; website retry still assigns, flagged soft-alert.
    tracker.record("instagram", 82 * 1024 * 1024)
    url_res, reason_res = resolve_proxy_for_lane("instagram", budget=tracker)
    assert url_res is None
    assert reason_res == "social_paused_reserved_for_high_roi"
    url_soft, reason_soft = resolve_proxy_for_lane(
        "website_403_retry", budget=tracker, direct_status_code=403)
    assert url_soft == "http://osint@gw:823"
    assert reason_soft == "proxy_assigned_soft_alert"

    # 95% hard pause.
    tracker.record("facebook", 14 * 1024 * 1024)
    url_hard, reason_hard = resolve_proxy_for_lane("facebook", budget=tracker)
    assert url_hard is None
    assert reason_hard == "proxy_budget_hard_paused"


def test_ai_triage_json_parsing_and_fallback() -> None:
    def fake_llm(_: str) -> str:
        return json.dumps(
            {
                "is_buyer": True,
                "intent_topic": "business_vastu",
                "recommended_action": "enrich_gbp",
                "language": "en",
                "suggested_queries": ['"Sashi Kumar" "Patna" founder'],
            }
        )

    decision = ai_triage_signal(
        platform="gbp",
        comment_text="Need vastu consultation for new office",
        display_name="Sashi Kumar",
        city_hint="Patna",
        llm_caller=fake_llm,
    )
    assert decision.used_llm is True
    assert decision.is_buyer is True
    assert decision.intent_topic == "business_vastu"
    assert decision.suggested_queries == ('"Sashi Kumar" "Patna" founder',)

    fallback = ai_triage_signal(
        platform="instagram",
        comment_text="Mera shaadi kab hoga batao ji",
        display_name="Riya Biswas",
        city_hint="Kolkata",
        llm_caller=lambda _: None,
    )
    assert fallback.used_llm is False
    assert fallback.is_buyer is True
    assert fallback.language == "hinglish"


def test_process_gbp_lead_and_social_lead_unified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KALKI_PROXY_OSINT_URL", "http://osint@gw:823")
    monkeypatch.setenv("KALKI_PROXY_IG_URL", "http://ig@gw:823")
    tracker = ProxyBudgetTracker(budget_mb=2560.0)

    def buyer_llm(_: str) -> str:
        return json.dumps(
            {
                "is_buyer": True,
                "intent_topic": "consultation",
                "recommended_action": "enrich_gbp",
                "language": "en",
                "suggested_queries": [],
            }
        )

    gbp_seed = GbpReviewerSeed(
        review_id="rev-sashi-1",
        reviewer_name="Sashi Kumar",
        competitor_name="Astrologer Patna",
        rating=5,
        review_text="Great business advice",
        past_reviews=(
            PastReviewPlace(place_name="Oven Story Pizza", address="Patna, Bihar"),
            PastReviewPlace(place_name="Cafe Hideout", address="Danapur, Patna"),
            PastReviewPlace(place_name="Beach Shack", address="Goa"),
        ),
    )

    gbp_res = process_gbp_lead(
        gbp_seed,
        budget=tracker,
        search_fn=lambda q: [
            PivotCandidate(
                url="https://hiringpanda.in/contact",
                title="Sashi Kumar - Founder Hiring Panda Patna",
                snippet="Staffing firm in Patna",
                platform="web",
                avatar_phash_match=True,
            )
        ],
        fetch_fn=lambda _: "Email: sashi@hiringpanda.in | Phone: +91 91423 09982 | Patna",
        llm_caller=buyer_llm,
    )
    assert gbp_res.contact_tier == "DUAL_GOLD"
    assert gbp_res.inferred_city == "Patna"
    assert gbp_res.should_merge is True
    assert gbp_res.contacts.emails == ("sashi@hiringpanda.in",)
    assert gbp_res.contacts.wa_e164 == ("919142309982",)
    assert gbp_res.proxy_used is True

    social_seed = SignalSeed(
        signal_id="sig-riya-1",
        platform="instagram",
        handle="riya_fitness",
        full_name="Riya Biswas",
        is_private=True,
        city_hint="Kolkata",
        comment_text="Mera Scorpio zodiac hai, shaadi aur career kab hoga batao ji",
        intent_score=84,
    )
    social_res = process_social_lead(
        social_seed,
        budget=tracker,
        search_fn=lambda q: [
            PivotCandidate(
                url="https://www.facebook.com/riya.biswas.fitness",
                title="Riya Biswas - Riya Fitness | Kolkata",
                snippet="Fitness coach in Kolkata",
                platform="facebook",
                city="Kolkata",
                public_text="Email: riya.biswas.fit@gmail.com | Kolkata",
                cover_image_path="/tmp/riya_cover.png",
                avatar_phash_match=True,
            )
        ],
        ocr_fn=lambda _: "Call/WhatsApp: +91 98301 45678",
        llm_caller=buyer_llm,
    )
    assert social_res.contact_tier == "DUAL_GOLD"
    assert social_res.contacts.wa_e164 == ("919830145678",)
    assert social_res.contacts.emails == ("riya.biswas.fit@gmail.com",)
    assert tracker.total_used_mb > 0


def test_ai_drops_non_buyer_before_enrichment() -> None:
    def drop_llm(_: str) -> str:
        return json.dumps(
            {
                "is_buyer": False,
                "intent_topic": "spam",
                "recommended_action": "drop",
                "language": "en",
            }
        )

    seed = SignalSeed(
        signal_id="sig-spam",
        platform="facebook",
        handle="random_promo",
        comment_text="Follow back for free likes",
        intent_score=30,
    )
    res = process_social_lead(
        seed,
        search_fn=lambda _: (_ for _ in ()).throw(AssertionError("must not search")),
        llm_caller=drop_llm,
    )
    assert res.contact_tier == "DROPPED"
    assert res.reason == "ai_dropped_non_buyer"
