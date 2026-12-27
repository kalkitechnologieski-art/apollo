"""Maps fast-mode parser: rendered innerText -> businesses (pure, fixture-based).

Fixture shape is the live Steel-CDP capture of 2026-12-27 (consent-rejected
Maps results for "vastu consultant Indore"), trimmed to representative blocks.
"""

from __future__ import annotations

from collectors.gmaps_fast import parse_maps_results_text, pick_best

MAPS_TEXT = """
Results
Astrologer Ruchi Joshi - Vastu Consultant
Astrologer Ruchi Joshi - Vastu Consultant
4.9(110)
Vastu consultant ? Vikram Tower, 413-B, Sapna Sangeeta Rd
Open ? Closes 9 PM ? 097550 45523
Website
Directions
Hitesh Porwal Vastu Jyotish Consultant
Hitesh Porwal Vastu Jyotish Consultant
5.0(20)
Vastu consultant ? 17, B, Airport Rd
Open ? Closes 5 PM ? 096853 41111
Directions
EMINENCE - Vastu on Call
EMINENCE - Vastu on Call
5.0(59)
Vastu consultant ? Shubham Corporate, 401, Sapna Sangeeta Rd
Closed ? Opens 11 AM Mon
Website
Directions
"""


def test_parse_maps_results_extracts_businesses():
    rows = parse_maps_results_text(MAPS_TEXT)
    assert len(rows) == 3
    first = rows[0]
    assert first["name"] == "Astrologer Ruchi Joshi - Vastu Consultant"
    assert first["rating"] == 4.9
    assert first["reviews"] == 110
    assert first["category"] == "Vastu consultant"
    assert "Sapna Sangeeta" in first["address"]
    assert first["phone_e164"] == "+919755045523"
    assert "Closes 9" in first["opening_hours"]
    # phone-less closed business still parses, with empty phone
    third = rows[2]
    assert third["name"].startswith("EMINENCE")
    assert third["phone_e164"] == ""
    assert "Closed" in third["opening_hours"]


def test_parse_maps_results_empty_and_junk():
    assert parse_maps_results_text("") == []
    assert parse_maps_results_text("Before you continue to Google\nAccept all\nReject all") == []
    assert parse_maps_results_text("Results\nShare\nSaved") == []


def test_pick_best_requires_token_overlap():
    rows = parse_maps_results_text(MAPS_TEXT)
    hit = pick_best(rows, "Astrologer Ruchi Joshi")
    assert hit is not None and hit["name"].startswith("Astrologer Ruchi")
    assert pick_best(rows, "Nonexistent Plumbing Services") is None
    assert pick_best(rows, "") is None
    assert pick_best([], "anything") is None


def test_fetch_guard_without_websockets(monkeypatch):
    # Kill switch short-circuits before any network/browser work.
    monkeypatch.setenv("KALKI_GMAPS_FAST_ENABLED", "false")
    from collectors.gmaps_fast import fetch_maps_text, search_businesses

    assert fetch_maps_text("anything") is None
    assert search_businesses("anything") == []

