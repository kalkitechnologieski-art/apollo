"""Offline unit tests for collectors/agentic_pivot.py."""

from __future__ import annotations

from collectors.agentic_pivot import (
    PivotCandidate,
    SignalSeed,
    build_pivot_queries,
    detect_language,
    extract_contacts_from_text,
    run_agentic_pivot,
    triage_seed,
)


def test_drops_gaming_noise_handle_immediately() -> None:
    seed = SignalSeed(
        signal_id="sig-noise-1",
        platform="instagram",
        handle="dg_daming",
        comment_text="op bhai mast video",
        intent_score=20,
    )
    keep, reason = triage_seed(seed)
    assert keep is False
    assert reason == "noise_handle"

    verdict = run_agentic_pivot(seed, search_fn=lambda _: (_ for _ in ()).throw(AssertionError("should not search")))
    assert verdict.triaged_out is True
    assert verdict.contact_tier == "DROPPED"


def test_drops_rival_astrologer_account() -> None:
    seed = SignalSeed(
        signal_id="sig-rival-1",
        platform="instagram",
        handle="sharma_jyotish",
        full_name="Pandit Sharma",
        bio_text="Verified astrologer & vastu consultant",
        comment_text="DM me for kundli reading",
        intent_score=80,
    )
    keep, reason = triage_seed(seed)
    assert keep is False
    assert reason == "rival_account"


def test_riya_fitness_private_ig_to_fb_cover_ocr_flow() -> None:
    """Reproduces the exact real-world workflow: private IG -> SearXNG -> public FB + cover OCR."""
    seed = SignalSeed(
        signal_id="sig-riya-1",
        platform="instagram",
        handle="riya_fitness",
        full_name="Riya Biswas",
        is_private=True,
        city_hint="Kolkata",
        comment_text="Mera Scorpio zodiac hai, career aur shaadi kab hoga please batao",
        intent_score=84,
    )

    queries = build_pivot_queries(seed)
    assert any("Riya Biswas" in q and "riya fitness" in q for q in queries)
    assert any("facebook.com" in q for q in queries)

    def fake_search(q: str) -> list[PivotCandidate]:
        if "facebook.com" in q:
            return [
                PivotCandidate(
                    url="https://www.facebook.com/riya.biswas.fitness",
                    title="Riya Biswas - Riya Fitness Coach | Kolkata",
                    snippet="Certified fitness coach in Kolkata. DM or WhatsApp for classes.",
                    platform="facebook",
                    city="Kolkata",
                    public_text="Email: riya.biswas.fit@gmail.com | Lives in Kolkata",
                    cover_image_path="/tmp/fake_riya_cover.png",
                    avatar_phash_match=True,
                ),
                PivotCandidate(
                    url="https://www.facebook.com/unrelated.person",
                    title="Riya Biswas - Astrologer",
                    snippet="Tarot reader and astrologer",
                    platform="facebook",
                ),
            ]
        return []

    def fake_ocr(path: str) -> str:
        assert path == "/tmp/fake_riya_cover.png"
        return "RIYA FITNESS STUDIO · Call/WhatsApp: +91 98301-45678"

    verdict = run_agentic_pivot(seed, search_fn=fake_search, ocr_fn=fake_ocr)
    assert verdict.triaged_out is False
    assert verdict.matched_candidate is not None
    assert verdict.matched_candidate.platform == "facebook"
    assert verdict.identity is not None
    assert verdict.identity.should_merge is True
    assert verdict.contacts.emails == ("riya.biswas.fit@gmail.com",)
    assert verdict.contacts.wa_e164 == ("919830145678",)
    assert "Kolkata" in verdict.contacts.cities
    assert verdict.contact_tier == "DUAL_GOLD"
    assert verdict.draft_reply is None


def test_signal_only_generates_hinglish_track_b_reply() -> None:
    seed = SignalSeed(
        signal_id="sig-priv-2",
        platform="instagram",
        handle="arjun_kapoor_pune",
        full_name="Arjun Kapoor",
        is_private=True,
        comment_text="Mera ghar east facing nahi hai, vastu ke liye kya hoga batao ji",
        intent_score=76,
    )
    assert detect_language(seed.comment_text) == "hinglish"
    verdict = run_agentic_pivot(seed, search_fn=lambda _: [])
    assert verdict.contact_tier == "SIGNAL_ONLY"
    assert verdict.language == "hinglish"
    assert verdict.draft_reply is not None
    assert "kalki.link/c/sig-priv-2" in verdict.draft_reply


def test_extract_contacts_handles_wa_link_and_ocr() -> None:
    contacts = extract_contacts_from_text(
        "Book at https://wa.me/919826012345 or email info@indoreclinic.in",
        ocr_text="Indore MP · Phone 098260 12345",
    )
    assert contacts.emails == ("info@indoreclinic.in",)
    assert contacts.wa_e164 == ("919826012345",)
    assert contacts.wa_native_links == ("https://wa.me/919826012345",)
    assert "Indore" in contacts.cities
    assert contacts.contact_tier == "DUAL_GOLD"
