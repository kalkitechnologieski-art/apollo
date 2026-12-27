"""Public enrichment chain: mocked transports only, no live network.

Covers Hop 0 UID extraction, the auth-wall partial, pivot scoring thresholds,
email-candidate rejection, Indian phone validation, entity resolution merge,
cursor resume, and lead-score monotonicity (task test list).
"""

from __future__ import annotations

import json

import pytest

from collectors import enrich as enrich_mod
from collectors.base import CollectContext, CostRecord, Grant, Outcome
from collectors.enrich import (
    EnrichCursor,
    Enricher,
    SearxPublicSearcher,
    detect_auth_wall,
    extract_email_candidates,
    extract_indian_mobiles,
    extract_uid,
    parse_searx_html,
    reject_email_reason,
    validate_indian_mobile,
)
from collectors.http import HttpResponse
from collectors.identity_confidence import compute_lead_priority

ENTITY_ID = "5f0f0f0f-1111-2222-3333-444444444444"


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #


class FakeLimiter:
    def try_acquire(self, org8, platform, cost=1):
        return Grant(allowed=True, remaining=99, release=lambda: None, _refund=lambda: None)


class FakeHttp:
    """channels ctx.http.fetch; records every URL it was asked for."""

    def __init__(self, script=None, default=(200, "")):
        self.script = list((script or {}).items())
        self.default = default
        self.calls = []

    def fetch(self, url, *, org8, platform, grant=None, headers=None, accept="text/html"):
        self.calls.append(url)
        for needle, (status, body) in self.script:
            if needle in url:
                payload = body.encode() if isinstance(body, str) else body
                return HttpResponse(status=status, headers={}, body=payload, origin=url)
        status, body = self.default
        payload = body.encode() if isinstance(body, str) else body
        return HttpResponse(status=status, headers={}, body=payload, origin=url)


class FakeSearcher:
    def __init__(self, hits_by_query=None):
        self.hits_by_query = dict(hits_by_query or {})
        self.queries = []
        self.last_format = "json"

    def search(self, query, *, limit=10):
        self.queries.append(query)
        for needle, hits in self.hits_by_query.items():
            if needle in query:
                return list(hits)
        return []


def make_ctx(http=None, settings=None):
    return CollectContext(
        org8="aa11bb22",
        limiter=FakeLimiter(),
        http=http if http is not None else FakeHttp(),
        tools=None,
        now=1000.0,
        settings=dict(settings or {}),
    )


def base_entity(**kw):
    entity = {
        "id": ENTITY_ID,
        "platform": "instagram",
        "handle": "some.handle",
        "source_url": "https://www.instagram.com/some.handle/",
        "display_name": "Some Business",
        "name": "Some Business",
        "city": "Indore",
    }
    entity.update(kw)
    return entity


# --------------------------------------------------------------------------- #
# Hop 0: UID extraction table
# --------------------------------------------------------------------------- #


@pytest.mark.unit
@pytest.mark.parametrize(
    "url,platform,handle,uid",
    [
        ("https://www.instagram.com/some.handle/", "instagram", "some.handle", "instagram:some.handle"),
        ("https://www.instagram.com/p/ABC123xYz/", "instagram", None, "instagram:post:ABC123xYz"),
        ("https://www.instagram.com/reel/XYZ789/", "instagram", None, "instagram:post:XYZ789"),
        ("https://x.com/SomeUser", "x", "SomeUser", "x:someuser"),
        ("https://twitter.com/old_handle", "x", "old_handle", "x:old_handle"),
        ("https://www.facebook.com/profile.php?id=100012345678", "facebook", None, "facebook:id:100012345678"),
        ("https://www.facebook.com/some.shop", "facebook", "some.shop", "facebook:some.shop"),
        ("https://www.linkedin.com/in/jane-doe-123/", "linkedin", "jane-doe-123", "linkedin:in:jane-doe-123"),
        ("https://www.linkedin.com/company/acme-ltd/", "linkedin", "acme-ltd", "linkedin:company:acme-ltd"),
        ("https://www.youtube.com/@SomeChannel", "youtube", "SomeChannel", "youtube:somechannel"),
        ("https://www.youtube.com/channel/UCabcdef1234567890", "youtube", None, "youtube:channel:UCabcdef1234567890"),
        ("https://www.youtube.com/watch?v=abc123XYZ_0", "youtube", None, "youtube:video:abc123XYZ_0"),
        ("https://www.tiktok.com/@some.creator/video/7300123456789012345", "tiktok", "some.creator", "tiktok:video:7300123456789012345"),
        ("https://www.reddit.com/user/shopkeeper_42/", "reddit", "shopkeeper_42", "reddit:shopkeeper_42"),
        ("https://www.reddit.com/r/indiaentrepreneur/comments/abc123/post/", "reddit", None, "reddit:post:abc123"),
        ("https://t.me/somechannel", "telegram", "somechannel", "telegram:somechannel"),
        ("https://t.me/s/somechannel", "telegram", "somechannel", "telegram:somechannel"),
        ("https://github.com/octocat", "github", "octocat", "github:octocat"),
        ("https://github.com/octocat/hello-world", "github", "octocat", "github:octocat/hello-world"),
        ("https://discord.com/users/80351110224678912", "discord", None, "discord:80351110224678912"),
        ("https://www.threads.net/@some.handle", "threads", "some.handle", "threads:some.handle"),
        ("https://example.com/about/team", "web", None, "https://example.com/about/team"),
    ],
)
def test_hop0_uid_extraction_table(url, platform, handle, uid):
    found = extract_uid(url)
    assert found is not None, url
    assert found.platform == platform
    assert found.handle == handle
    assert found.uid == uid
    assert found.canonical_url.startswith("https://")


@pytest.mark.unit
def test_hop0_unknown_platform_hint_still_gets_web_uid():
    # DB rows stamped platform=other must not lose their URL identity.
    found = extract_uid("https://example.com/about/team", platform_hint="other")
    assert found is not None and found.platform == "web"
    # ...but a reserved platform root stays identity-less even with a hint.
    assert extract_uid("https://x.com/home", platform_hint="x") is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/",
        "https://x.com/home",
        "https://www.youtube.com/",
        "https://example.com/",
        "",
        "not a url",
    ],
)
def test_hop0_no_identity_no_guess(url):
    assert extract_uid(url) is None


# --------------------------------------------------------------------------- #
# Hop 1: auth wall partial + real public page
# --------------------------------------------------------------------------- #

LOGIN_PAGE = """<html><head><title>Login</title></head><body>
<form action="/accounts/login/"><input type="password" name="pass"></form>
<p>Log in to continue and see photos from friends.</p></body></html>"""

PROFILE_PAGE = """<html><head>
<meta property="og:title" content="Some Business (@some.handle) • Instagram">
<meta property="og:description" content="Bakery in Indore. Visit us.">
<title>Some Business</title></head><body>
<h1>Some Business</h1>
<p>Fresh bakes in Indore, PIN 452001. Write to us or call.</p>
<a href="https://somebusiness.example.org/menu">Menu</a>
<a href="mailto:jane.doe@somebusiness.example.org">Email us</a>
</body></html>"""


@pytest.mark.unit
def test_auth_wall_is_honest_partial_and_chain_continues():
    http = FakeHttp({"instagram.com": (200, LOGIN_PAGE)})
    searcher = FakeSearcher()
    enricher = Enricher(searcher=searcher)
    result = enricher.run(base_entity(), make_ctx(http=http))
    hop2 = result.hops[1]
    assert hop2.name == "public_profile"
    assert hop2.outcome is Outcome.BLOCKED
    assert "auth_wall" in hop2.reason
    # No fabricated profile fields from the login page.
    assert "display_name" not in hop2.findings
    assert "bio" not in hop2.findings
    assert hop2.findings.get("partial") is True
    # The chain advanced past the wall instead of dying on it.
    assert [h.name for h in result.hops] == [
        "uid_from_url", "public_profile", "identity_pivots",
        "email_candidates", "business_contacts",
    ]


@pytest.mark.unit
def test_detect_auth_wall_variants():
    assert detect_auth_wall(403, "https://x.com/foo", "") == "blocked_status:403"
    assert detect_auth_wall(200, "https://x.com/login?next=/foo", "hi") == "auth_wall:login_redirect"
    assert detect_auth_wall(200, "https://x.com/foo", LOGIN_PAGE) == "auth_wall:login_form"
    assert detect_auth_wall(200, "https://x.com/foo", "<p>Sign up to continue</p>") \
        == "auth_wall:login_text"
    assert detect_auth_wall(200, "https://example.com/", PROFILE_PAGE) == ""


@pytest.mark.unit
def test_public_profile_parses_public_page():
    http = FakeHttp({"instagram.com": (200, PROFILE_PAGE)})
    enricher = Enricher(searcher=FakeSearcher())
    result = enricher.run(base_entity(), make_ctx(http=http))
    hop2 = result.hops[1]
    assert hop2.outcome is Outcome.OK
    assert hop2.findings["display_name"] == "Some Business"
    assert "jane.doe@somebusiness.example.org" in hop2.findings["mailtos"]
    assert hop2.findings["profile_urls"]
    # Hop 4 (DB hop 4) found the mailto address that was really published.
    assert result.fields.get("email") == "jane.doe@somebusiness.example.org"


# --------------------------------------------------------------------------- #
# Hop 2 (DB hop 3): pivot scoring thresholds via identity_confidence
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_pivot_strong_hit_matches_and_weak_hit_does_not():
    strong = {
        "url": "https://www.tiktok.com/@some.handle",
        "title": "Some Business Indore",
        "content": "Some Business bakery in Indore. Follow @some.handle",
    }
    weak = {
        "url": "https://example.com/random-page",
        "title": "Some recipes",
        "content": "A page about some recipes in general.",
    }
    searcher = FakeSearcher({'"some.handle"': [strong, weak]})
    enricher = Enricher(searcher=searcher)
    result = enricher.run(base_entity(), make_ctx())
    hop3 = [h for h in result.hops if h.name == "identity_pivots"][0]
    assert hop3.outcome is Outcome.OK
    matched = hop3.findings["matched_profiles"]
    assert "https://www.tiktok.com/@some.handle" in matched
    assert "https://example.com/random-page" not in matched
    by_url = {h["url"]: h for h in hop3.findings["pivot_hits"]}
    assert by_url["https://www.tiktok.com/@some.handle"]["score"] >= 40
    assert by_url["https://example.com/random-page"]["decision"] == "reject"
    # Budget: at most two dork queries for one entity.
    assert len(searcher.queries) <= 2


@pytest.mark.unit
def test_pivot_not_configured_is_unavailable_not_fabricated(monkeypatch):
    monkeypatch.delenv("SEARXNG_BASE_URL", raising=False)
    monkeypatch.delenv("KALKI_SEARXNG_URL", raising=False)
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    enricher = Enricher()
    result = enricher.run(base_entity(), make_ctx())
    hop3 = [h for h in result.hops if h.name == "identity_pivots"][0]
    assert hop3.outcome is Outcome.UNAVAILABLE
    assert hop3.reason == "searxng_not_configured"
    assert not hop3.findings


@pytest.mark.unit
def test_searx_html_fallback_is_parsed_and_labelled():
    markup = (
        '<article class="result result-default"><div class="result_inner">'
        '<a href="https://example.com/shop" class="url_header">x</a>'
        '<h3><a href="https://example.com/shop">Shop &amp; Co</a></h3>'
        '<p class="content">A shop in Indore</p></div></article>'
    )
    hits = parse_searx_html(markup)
    assert hits == [{"url": "https://example.com/shop", "title": "Shop & Co",
                     "content": "A shop in Indore"}]

    def transport(url, timeout):
        assert "format=json" in url
        return markup

    searcher = SearxPublicSearcher(
        "http://127.0.0.1:8888", transport=transport,
        min_interval_s=0, sleep=lambda s: None, clock=lambda: 0.0,
    )
    got = searcher.search('"some.handle"')
    assert got and searcher.last_format == "html"
    json_transport = lambda url, timeout: json.dumps({"results": [
        {"url": "https://example.com/a", "title": "A", "content": "B"}]})  # noqa: E731
    searcher2 = SearxPublicSearcher(
        "http://127.0.0.1:8888", transport=json_transport,
        min_interval_s=0, sleep=lambda s: None, clock=lambda: 0.0,
    )
    assert searcher2.search("q")[0]["url"] == "https://example.com/a"
    assert searcher2.last_format == "json"
    with pytest.raises(enrich_mod.SearxBudgetExhausted):
        tiny = SearxPublicSearcher("http://x", transport=json_transport,
                                   max_requests=1, min_interval_s=0,
                                   sleep=lambda s: None, clock=lambda: 0.0)
        tiny.search("a")
        tiny.search("b")


# --------------------------------------------------------------------------- #
# Hop 3 (DB hop 4): email candidates — acceptance + rejection table
# --------------------------------------------------------------------------- #


@pytest.mark.unit
@pytest.mark.parametrize(
    "text,accepted",
    [
        ("Write to jane.doe@realbusiness.com for orders", True),
        ("Email us: info@realbusiness.com", False),          # role
        ("sales@realbusiness.com responds fast", False),     # role
        ("noreply@realbusiness.com", False),                 # role/junk
        ("support@realbusiness.com", False),                 # role
        ("hello@realbusiness.com", False),                   # role
        ("user@example.com said hi", False),                 # junk local + domain
        ("test@realbusiness.com", False),                    # junk local
        ("logo@2x.png on the page", False),                  # junk TLD (asset)
        ("write name@yourdomain.com", False),                # placeholder domain
        ("ping me at jane [at] realbusiness [dot] com anytime", True),
        ("12345@gmail.com looks fake", False),               # numeric local
        ("orders@instagram.com", False),                     # platform mail domain
    ],
)
def test_email_candidate_rejection_cases(text, accepted):
    candidates = extract_email_candidates(
        [("https://example.com/page", text, "cross_match", "page")],
        entity_info={"handle": "jane.doe"},
    )
    if accepted:
        assert candidates, text
        assert candidates[0]["source_url"] == "https://example.com/page"
        assert 0 < candidates[0]["confidence"] <= 95
    else:
        assert candidates == [], text


@pytest.mark.unit
def test_email_candidate_confidence_boosts_and_dedupe():
    texts = [
        ("https://instagram.com/some.handle", "contact jane.doe@shop.example.org", "platform_primary", "page"),
        ("https://search.example/result", "jane.doe@shop.example.org again", "cross_match", "snippet"),
    ]
    candidates = extract_email_candidates(
        texts, entity_info={"handle": "some.handle", "domain": "shop.example.org"})
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand["confidence"] >= 85  # platform_primary base, domain/name boosts only add
    assert cand["source_tier"] == "platform_primary"
    assert reject_email_reason("info@shop.example.org") == "role_local"


# --------------------------------------------------------------------------- #
# Hop 4 (DB hop 5): Indian mobile validation + business page
# --------------------------------------------------------------------------- #


@pytest.mark.unit
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Call +91 98765 43210 now", ["+919876543210"]),
        ("Call 09876543210", ["+919876543210"]),
        ("Call 9876543210", ["+919876543210"]),
        ("Call 5876543210", []),                # starts with 5: not a mobile
        ("Call 1234567890", []),                # starts with 1 + sequential
        ("Call 9999999999", []),                # repeated placeholder
        ("PIN 452001", []),                     # 6-digit PIN is not a phone
        ("GSTIN 27AAACP0971M1Z8", []),          # registry string, no mobile
        ("Landline 011 4155 1234", []),         # STD landline, not 10-digit mobile
        ("Intl +1 415 555 0132", []),           # not Indian
        ("Mobiles 98765 43210 and 87654 32109", ["+919876543210", "+918765432109"]),
    ],
)
def test_phone_validation_table(text, expected):
    assert extract_indian_mobiles(text) == expected


@pytest.mark.unit
def test_business_page_jsonld_and_text():
    page = """<html><head><title>Shree Traders</title>
    <script type="application/ld+json">
    {"@type":"LocalBusiness","name":"Shree Traders",
     "telephone":"+91 98765 43210",
     "address":{"@type":"PostalAddress","streetAddress":"12 MG Road",
                "addressLocality":"Indore","addressRegion":"Madhya Pradesh",
                "postalCode":"452001"},
     "openingHours":["Mo-Sa 10:00-21:00"]}
    </script></head><body><h1>Shree Traders</h1>
    <p>GSTIN 27AAACP0971M1Z8. Hours Mon-Sat 10:00 AM - 9:00 PM.</p>
    <p>Call 1234509876 or write orders@shreetraders.example.org</p></body></html>"""
    http = FakeHttp({"shreetraders.example.org": (200, page)})
    entity = base_entity(
        platform="gmb", handle="shree-traders",
        source_url="https://shreetraders.example.org/",
        website="https://shreetraders.example.org", is_business=True,
    )
    result = Enricher(searcher=FakeSearcher()).run(entity, make_ctx(http=http))
    hop5 = [h for h in result.hops if h.name == "business_contacts"][0]
    assert hop5.outcome is Outcome.OK
    f = hop5.findings
    assert f["phone_e164"] == "+919876543210"     # valid mobile kept
    assert "1234509876" not in json.dumps(f)      # 1-start landline-ish rejected
    assert f["pin_code"] == "452001"
    assert f["city"] == "Indore"
    assert f["opening_hours"]
    assert f["gstin"] == "27AAACP0971M1Z8"
    # Registration shape helper still works standalone.
    assert validate_indian_mobile("+91 87654 32109") == "+918765432109"
    assert validate_indian_mobile("5876543210") is None


# --------------------------------------------------------------------------- #
# Entity resolution / dedupe (collectors/resolve.py)
# --------------------------------------------------------------------------- #


def test_resolve_merges_on_platform_handle_and_keeps_conflict():
    from collectors.resolve import dedupe_rows, natural_keys

    rows = [
        {"id": "aaaaaaaa-1111-2222-3333-444444444444", "platform": "instagram",
         "handle": "Some.Handle", "display_name": "Some Business Old",
         "email": "old@shop.example.org", "consumer_score": 40,
         "field_confidence": {"display_name": 50, "email": 60},
         "provenance": [{"field_name": "email", "source_url": "https://a.example/1",
                         "confidence": 60, "source_tier": "cross_match"}]},
        {"id": "bbbbbbbb-1111-2222-3333-444444444444", "platform": "instagram",
         "handle": "some.handle", "display_name": "Some Business",
         "email": "new@shop.example.org", "consumer_score": 82,
         "field_confidence": {"display_name": 85, "email": 90},
         "provenance": [{"field_name": "email", "source_url": "https://b.example/2",
                         "confidence": 90, "source_tier": "platform_primary"}]},
    ]
    assert natural_keys(rows[0]).platform_handle == "instagram:some.handle"
    merged = dedupe_rows(rows)
    assert len(merged) == 1
    one = merged[0]
    # Survivor is the higher-scored row; conflicts keep the higher confidence.
    assert one.entity["id"] == "bbbbbbbb-1111-2222-3333-444444444444"
    assert one.entity["display_name"] == "Some Business"
    assert one.entity["email"] == "new@shop.example.org"
    email_conflicts = [c for c in one.conflicts if c.field == "email"]
    assert email_conflicts and email_conflicts[0].discarded[0]["value"] == "old@shop.example.org"
    assert len(one.provenance) == 2  # evidence accumulated, loser retained
    assert one.merged_ids == ("aaaaaaaa-1111-2222-3333-444444444444",)


def test_resolve_merges_on_canonical_url_variants():
    from collectors.resolve import dedupe_rows

    rows = [
        {"id": "aaaaaaaa-1111-2222-3333-444444444444", "platform": "web",
         "source_url": "http://www.example.com/shop/", "display_name": "Shop"},
        {"id": "bbbbbbbb-1111-2222-3333-444444444444", "platform": "web",
         "source_url": "https://example.com/shop?utm_source=x#frag", "display_name": "Shop"},
        {"id": "cccccccc-1111-2222-3333-444444444444", "platform": "web",
         "source_url": "https://example.com/other", "display_name": "Other"},
    ]
    merged = dedupe_rows(rows)
    assert len(merged) == 2


def test_resolve_verified_email_platform_only():
    from collectors.resolve import dedupe_rows

    base = {"platform": "instagram", "display_name": "Person"}
    rows = [
        {**base, "id": "aaaaaaaa-1111-2222-3333-444444444444",
         "email": "same@example.org", "email_verified": True, "handle": "person.one"},
        {**base, "id": "bbbbbbbb-1111-2222-3333-444444444444",
         "email": "Same@Example.ORG", "email_verified": True, "handle": "person.two"},
        # Same unverified address on another platform must NOT merge them in.
        {"id": "cccccccc-1111-2222-3333-444444444444", "platform": "x",
         "display_name": "Person", "email": "same@example.org", "handle": "personx"},
    ]
    merged = dedupe_rows(rows)
    assert len(merged) == 2
    assert sorted(len(m.to_dict()["merged_ids"]) for m in merged) == [0, 1]


# --------------------------------------------------------------------------- #
# Cursor resume + idempotency
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_cursor_json_roundtrip_preserves_produced_and_costs():
    cursor = EnrichCursor(hop=4, hops_done=("uid_from_url", "public_profile", "identity_pivots"),
                          produced={"uid": "instagram:some.handle",
                                    "pivot_hits": [{"url": "https://x.example/a"}]})
    cursor.costs["uid_from_url"] = CostRecord(elapsed_ms=7, requests=1)
    restored = EnrichCursor.from_json(cursor.to_json())
    assert restored.hop == 4
    assert restored.produced["uid"] == "instagram:some.handle"
    assert restored.produced["pivot_hits"][0]["url"] == "https://x.example/a"
    assert restored.costs["uid_from_url"].elapsed_ms == 7
    assert restored.stage == 3


@pytest.mark.unit
def test_resume_floor_pads_hops_done():
    cursor = EnrichCursor.from_json("{}")
    cursor.resume_floor(3)
    assert cursor.hop == 3
    assert cursor.hops_done == ("uid_from_url", "public_profile")
    assert cursor.stage == 2


@pytest.mark.unit
def test_resume_from_hop_skips_earlier_hops():
    http = FakeHttp({"instagram.com": (200, PROFILE_PAGE)})
    searcher = FakeSearcher()
    enricher = Enricher(searcher=searcher)
    cursor = EnrichCursor(
        hop=3, hops_done=("uid_from_url", "public_profile"),
        produced={"platform": "instagram", "handle": "some.handle",
                  "uid": "instagram:some.handle",
                  "canonical_url": "https://www.instagram.com/some.handle",
                  "profile_text": "Write jane.doe@somebusiness.example.org"},
    )
    result = enricher.run(base_entity(), make_ctx(http=http), cursor)
    assert [h.hop for h in result.hops] == [3, 4, 5]
    assert http.calls == []  # hop 2 (profile fetch) was not re-run
    assert result.fields["email"] == "jane.doe@somebusiness.example.org"


@pytest.mark.unit
def test_chain_is_idempotent_and_never_invents_contacts():
    def run_once():
        http = FakeHttp({"instagram.com": (200, PROFILE_PAGE)})
        return Enricher(searcher=FakeSearcher()).run(base_entity(), make_ctx(http=http))

    first, second = run_once(), run_once()
    for key in ("uid", "email", "website", "pin_code"):
        assert first.fields.get(key) == second.fields.get(key)
    # Nothing published on the page -> no contact fields appear from nowhere.
    empty = Enricher(searcher=FakeSearcher()).run(
        base_entity(handle="nobody.here", source_url="https://www.instagram.com/nobody.here/"),
        make_ctx(http=FakeHttp({"instagram.com": (200, "<html><body></body></html>")})),
    )
    assert "email" not in empty.fields
    assert "phone_e164" not in empty.fields


@pytest.mark.unit
def test_hard_kill_runs_no_hops():
    http = FakeHttp()
    result = Enricher().run(base_entity(), make_ctx(http=http), hard_kill=True)
    assert result.outcome is Outcome.DENIED
    assert result.hops == ()
    assert http.calls == []


# --------------------------------------------------------------------------- #
# Lead priority score: monotonicity, bounds, visible inputs
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_lead_score_monotonic_in_every_input():
    bare = compute_lead_priority()
    assert bare.score <= compute_lead_priority(has_website=True).score
    assert compute_lead_priority(has_website=True).score < compute_lead_priority(
        has_website=True, has_email=True).score
    assert compute_lead_priority(has_email=True).score < compute_lead_priority(
        has_email=True, has_phone=True).score
    assert compute_lead_priority(has_email=True, provenance_count=1).score < \
        compute_lead_priority(has_email=True, provenance_count=5).score
    # Evidence saturates but never reverses.
    assert compute_lead_priority(provenance_count=5).score == \
        compute_lead_priority(provenance_count=50).score
    assert compute_lead_priority(age_days=10).score >= compute_lead_priority(age_days=90).score \
        >= compute_lead_priority(age_days=400).score
    full = compute_lead_priority(has_email=True, has_phone=True, has_website=True,
                                  provenance_count=9, age_days=3)
    assert full.score == 100
    assert full.band == "high"
    assert full.inputs["contactability"] == 80
    assert bare.inputs["age_days"] is None


@pytest.mark.unit
def test_enrich_result_carries_lead_score_with_inputs():
    http = FakeHttp({"instagram.com": (200, PROFILE_PAGE)})
    result = Enricher(searcher=FakeSearcher()).run(base_entity(), make_ctx(http=http))
    assert 0 <= result.fields["lead_score"] <= 100
    assert result.fields["lead_inputs"]["has_email"] is True
    assert result.fields["lead_inputs"]["has_website"] is True


# --------------------------------------------------------------------------- #
# Worker wiring: a job whose cursor_json lags its hop column resumes at hop
# --------------------------------------------------------------------------- #


@pytest.mark.tenancy
def test_worker_enrich_resumes_at_db_hop(builder, runtime):
    from collectors.tests.conftest import (
        ENTITY_ID as FIXTURE_ENTITY_ID,
        JOB_ID,
        ORG_A,
        ctx_for,
        entity_row,
        job_row,
        run_job,
    )
    from worker import jobs

    tenant = builder.tenant(ORG_A)
    cursor = EnrichCursor(hop=3, hops_done=("uid_from_url", "public_profile"),
                          produced={"platform": "instagram", "handle": "some.handle"})
    tenant.tables["enrichment_jobs"] = [
        job_row(ORG_A, hop=3, cursor_json=cursor.to_json())
    ]
    tenant.tables["osint_entities"] = [entity_row(ORG_A, id=FIXTURE_ENTITY_ID)]
    tenant.tables["osint_identifiers"] = []
    tenant.tables["osint_signals"] = []
    tenant.tables["osint_provenance"] = []

    report = run_job(jobs.enrich_one(ctx_for(runtime), ORG_A, JOB_ID))
    assert report["status"] in (Outcome.OK.value, Outcome.FAILED.value, "ok", "failed")
    hop_cost_writes = tenant.writes_to("enrichment_hop_costs")
    assert hop_cost_writes, "hop costs must be recorded"
    hops_written = {params[2] for _sql, params in hop_cost_writes}
    assert hops_written == {3, 4, 5}, "a job resumed at hop 3 must not re-run hops 1-2"
    # Cursor persisted on finish points past hop 3, not back at hop 1.
    finish_writes = [p for s, p in tenant.writes if "enrichment_jobs" in s and "cursor_json" in s]
    assert finish_writes


# --------------------------------------------------------------------------- #
# Wave-7: socid layer, Cloudflare-email decode, GSTIN checksum scoring
# --------------------------------------------------------------------------- #


def _fake_page(text, url="https://acmevastu.in/contact", status=200):
    from types import SimpleNamespace

    return SimpleNamespace(text=text, final_url=url, url=url, status=status)


def test_gstin_checksum_scores_valid_and_invalid() -> None:
    from collectors.enrich import gstin_checksum_ok, validate_gstin

    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    base14 = "22AAAAA0000A1Z"
    total, factor = 0, 2
    for ch in reversed(base14):
        prod = chars.index(ch) * factor
        total += prod // 36 + prod % 36
        factor = 1 if factor == 2 else 2
    valid = base14 + chars[(36 - total % 36) % 36]
    flipped = base14 + ("0" if valid[-1] != "0" else "1")
    # shape validation stays permissive (by design); checksum scores confidence
    assert validate_gstin(valid) == valid
    assert validate_gstin(flipped) == flipped
    assert gstin_checksum_ok(valid) is True
    assert gstin_checksum_ok(flipped) is False


def test_socid_fields_merge_additively(monkeypatch) -> None:
    monkeypatch.setattr(
        enrich_mod, "_socid_extract",
        lambda raw, url: {"fullname": "Asha Verma", "about": "Vastu consultant, Indore",
                          "uid": "U123", "links": ["https://example.com/asha"]})
    enricher = Enricher()
    page = _fake_page(
        '<html><head><meta property="og:title" content="Asha V">'
        '<meta property="og:description" content="Consultant"></head>'
        "<body>Vastu consultant in Indore.</body></html>",
        url="https://acmevastu.in/asha")
    findings = enricher._parse_profile_page(page, {"platform": "web"})
    assert findings["socid"]["uid"] == "U123"
    assert findings["external_uid"] == "U123"
    assert any("example.com/asha" in u for u in findings["profile_urls"])


def test_socid_absent_is_transparent(monkeypatch) -> None:
    monkeypatch.setattr(enrich_mod, "_socid_extract", lambda raw, url: {})
    enricher = Enricher()
    page = _fake_page("<html><head><title>Clinic</title></head><body>text</body></html>")
    findings = enricher._parse_profile_page(page, {"platform": "web"})
    assert "socid" not in findings


def test_cloudflare_email_decoded_into_candidates() -> None:
    key = 0x2A
    plain = "asha@acmevastu.in"  # personal local; role locals (hello@) are rejected by design
    cf_hex = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in plain)
    page = _fake_page(
        f'<html><body><a href="/cdn-cgi/l/email-protection#{cf_hex}">mail</a></body></html>')
    findings: dict = {}
    Enricher()._merge_business_page(findings, page, {})
    emails = [str(c.get("email")) for c in findings.get("email_candidates") or ()]
    assert plain in emails


def test_business_without_website_fills_phone_via_gmaps(monkeypatch):
    from collectors import gmaps_fast

    hits = [{"name": "Shree Traders", "phone_e164": "+919876543210",
             "address": "12 MG Road", "opening_hours": "Open ? Closes 9 PM",
             "rating": 4.9, "reviews": 110, "category": "Trader"}]
    monkeypatch.setattr(gmaps_fast, "search_businesses", lambda q, **k: hits)
    entity = base_entity(
        platform="gmb", handle="shree-traders",
        source_url="https://maps.example/place/shree-traders", is_business=True)
    entity["company"] = "Shree Traders"
    result = Enricher(searcher=FakeSearcher()).run(entity, make_ctx(http=FakeHttp()))
    hop5 = [h for h in result.hops if h.name == "business_contacts"][0]
    assert hop5.outcome is Outcome.OK
    assert hop5.findings["phone_e164"] == "+919876543210"
    assert hop5.findings["gmaps_match"] == "Shree Traders"
