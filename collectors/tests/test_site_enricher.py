"""Offline unit tests for email_hygiene, site_enricher, and Top-5 ROI proxy_router."""

from __future__ import annotations

import pytest

from collectors.email_hygiene import verify_email_hygiene
from collectors.proxy_router import ProxyBudgetTracker, resolve_proxy_for_lane
from collectors.site_enricher import decode_cf_email, extract_contacts_from_html


def test_email_hygiene_blocks_disposable_junk_and_suggests_typos() -> None:
    d = verify_email_hygiene("user@mailinator.com", check_mx=False)
    assert d.status == "disposable"
    assert d.score_bonus == 0

    j = verify_email_hygiene("noreply@company.in", check_mx=False)
    assert j.status == "junk"

    typo = verify_email_hygiene("rahul@gmial.com", check_mx=False)
    assert typo.status == "syntax_ok"
    assert typo.suggestion == "rahul@gmail.com"

    role = verify_email_hygiene("info@hiringpanda.in", check_mx=False)
    personal = verify_email_hygiene("sashi@hiringpanda.in", check_mx=False)
    assert role.is_role is True
    assert personal.is_role is False
    assert personal.score_bonus > role.score_bonus


def test_decode_cf_email_and_extract_html_contacts() -> None:
    # Encode "ceo@kalki.in" with XOR key 0x5A
    key = 0x5A
    plain = "ceo@kalki.in"
    encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in plain)
    assert decode_cf_email(encoded) == plain

    sample_html = f"""
    <html>
      <head>
        <script type="application/ld+json">
          {{"@type": "LocalBusiness", "telephone": "+91 98260 12345", "email": "clinic@indorecare.in"}}
        </script>
      </head>
      <body>
        <a href="/cdn-cgi/l/email-protection#{encoded}">protected</a>
        <a href="https://wa.me/919826012345">WhatsApp</a>
        <a href="https://instagram.com/indore_vastu_studio">IG</a>
        <a href="https://linkedin.com/company/indore-vastu">LI</a>
        <p>Visit us in Indore, Madhya Pradesh 452001. Landline: 0731-2554433</p>
      </body>
    </html>
    """
    info = extract_contacts_from_html(sample_html)
    assert "ceo@kalki.in" in info["emails"]
    assert "clinic@indorecare.in" in info["emails"]
    assert info["wa_e164"] == ["919826012345"]
    assert info["wa_native_links"] == ["https://wa.me/919826012345"]
    assert "Indore" in info["cities"]
    assert "452001" in info["pin_codes"]
    assert "instagram" in info["socials"]
    assert "linkedin" in info["socials"]


def test_proxy_router_reserves_30pct_for_high_roi_and_skips_low_intent_social(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KALKI_PROXY_OSINT_URL", "http://osint@gw:823")
    monkeypatch.setenv("KALKI_PROXY_IG_URL", "http://ig@gw:823")

    tracker = ProxyBudgetTracker(budget_mb=100.0)
    # Casual private IG commenter skipped immediately.
    u, reason = resolve_proxy_for_lane("instagram", budget=tracker, is_business_or_high_intent=False)
    assert u is None
    assert reason == "social_fallback_skipped_low_roi"

    # At 72% total budget across high-ROI lanes, social fallback pauses automatically
    # while GBP still retains its remaining budget!
    tracker.record("gbp", 25 * 1024 * 1024)
    tracker.record("directories", 27 * 1024 * 1024)
    tracker.record("searxng_fallback", 20 * 1024 * 1024)
    # Wait: searxng_fallback cap is 250/2560 ~= 9.7 MB on 100 MB budget; use gbp+directories within cap
    tracker2 = ProxyBudgetTracker(budget_mb=2560.0)
    tracker2.record("gbp", 700 * 1024 * 1024)
    tracker2.record("directories", 650 * 1024 * 1024)
    tracker2.record("searxng_fallback", 240 * 1024 * 1024)
    tracker2.record("website_403_retry", 190 * 1024 * 1024)
    tracker2.record("instagram", 50 * 1024 * 1024)
    u_ig, r_ig = resolve_proxy_for_lane("instagram", budget=tracker2, is_business_or_high_intent=True)
    assert u_ig is None
    assert r_ig == "social_paused_reserved_for_high_roi"

    # GBP still gets proxy!
    u_gbp, r_gbp = resolve_proxy_for_lane("gbp", budget=tracker2)
    assert u_gbp == "http://osint@gw:823"
    assert r_gbp == "proxy_assigned"
