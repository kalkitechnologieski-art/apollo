"""Lane parser + fetcher tests (fixture payloads only, no network)."""

import unittest

import lanes
import sourcemap as sm
from lanes import KeylessFetcher, build_plan, records_from_raw


GN_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Google News</title>
<item><title>Vastu consultant offers tips in Indore</title>
<link>https://example.com/news/vastu-indore?utm_source=rss</link>
<description>&lt;b&gt;Local&lt;/b&gt; vastu demand rises.</description>
<pubDate>Wed, 24 Dec 2026 09:00:00 GMT</pubDate></item>
<item><title>Duplicate with tracking</title>
<link>https://EXAMPLE.com/news/vastu-indore/?utm_medium=x</link>
<description>dup</description></item>
</channel></rss>"""

REDDIT_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Looking for a vastu consultant in Indore</title>
<link rel="alternate" href="https://www.reddit.com/r/indore/comments/abc/looking/"/>
<summary>Any recommendations?</summary><published>2026-12-24T08:00:00Z</published></entry>
<entry><title>Second post</title>
<link rel="alternate" href="https://www.reddit.com/r/indore/comments/def/second/"/>
<summary>second</summary><published>2026-12-24T07:00:00Z</published></entry>
</feed>"""

YOUTUBE_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
<entry><yt:videoId>vid1</yt:videoId><title>SaaS demo walkthrough</title>
<link rel="alternate" href="https://www.youtube.com/watch?v=vid1"/>
<published>2026-12-24T06:00:00Z</published></entry>
</feed>"""

TELEGRAM_HTML = """<html><body>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
<div class="tgme_widget_message" data-post="founders/773">
<div class="tgme_widget_message_bubble">
<div class="tgme_widget_message_text">We are <b>hiring</b> a founding engineer</div>
<a class="tgme_widget_message_date"><time datetime="2026-12-24T10:00:00+00:00"></time></a>
</div></div></div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
<div class="tgme_widget_message" data-post="founders/774">
<div class="tgme_widget_message_bubble">
<div class="tgme_widget_message_text">Second update &amp; launch notes</div>
</div></div></div>
</body></html>"""

TELEGRAM_SHELL = """<html><head><title>Telegram: Contact @astrosage</title></head>
<body><div class="tgme_page_title">Contact @astrosage</div></body></html>"""

GREENHOUSE = '{"jobs":[{"title":"Account Executive","absolute_url":"https://example.com/jobs/1?gh_jid=1","company_name":"Stripe","location":{"name":"Remote"},"first_published":"2026-12-01T00:00:00Z"}]}'
LEVER = '[{"text":"Forward Deployed Engineer","hostedUrl":"https://jobs.example.com/palantir/abc","descriptionPlain":"Build things.","categories":{"location":"Singapore"},"createdAt":1766200000000}]'
ASHBY = '{"jobs":[{"title":"Staff Engineer","jobUrl":"https://jobs.example.com/linear/xyz","department":"Engineering","location":"Remote","publishedAt":"2026-12-02T00:00:00Z","isListed":true},{"title":"Hidden","jobUrl":"https://jobs.example.com/linear/no","isListed":false}]}'


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class RssParserTest(unittest.TestCase):
    def test_google_news_rss_shape_and_dedupe(self):
        raws = lanes.parse_rss_feed(GN_RSS, source_id="google_news_rss")
        self.assertEqual(len(raws), 2)
        seen = set()
        recs = records_from_raw(raws, seen, niche="vastu", source="google_news_rss",
                                city="Indore", query="vastu consultant Indore",
                                fetched_at="2026-12-24T10:00:00Z", lane_url="https://news.google.com/rss/search?q=x")
        self.assertEqual(len(recs), 1)  # tracking-param duplicate dropped by canonicalization
        rec = recs[0]
        for key in ("url", "canonical_url", "title", "snippet", "platform", "niche",
                    "source", "city", "query", "fetched_at"):
            self.assertIn(key, rec)
        self.assertEqual(rec["source"], "google_news_rss")
        self.assertEqual(rec["canonical_url"], "https://example.com/news/vastu-indore")
        self.assertIn("2026", rec["published_at"])

    def test_reddit_atom(self):
        raws = lanes.parse_rss_feed(REDDIT_ATOM, source_id="reddit_rss")
        self.assertEqual(len(raws), 2)
        seen = set()
        recs = records_from_raw(raws, seen, niche="vastu", source="reddit_rss",
                                city="Indore", query="r/indore", fetched_at="2026-12-24T10:00:00Z")
        self.assertEqual([r["platform"] for r in recs], ["reddit", "reddit"])

    def test_youtube_atom_parser(self):
        raws = lanes.parse_youtube_rss(YOUTUBE_ATOM)
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0]["url"], "https://www.youtube.com/watch?v=vid1")

    def test_malformed_and_empty(self):
        self.assertEqual(lanes.parse_rss_feed("<rss><unclosed>"), [])
        self.assertEqual(lanes.parse_rss_feed(""), [])


class TelegramParserTest(unittest.TestCase):
    def test_preview_messages(self):
        raws = lanes.parse_telegram_preview(TELEGRAM_HTML, channel="founders")
        self.assertEqual(len(raws), 2)
        self.assertEqual(raws[0]["url"], "https://t.me/founders/773")
        self.assertIn("hiring", raws[0]["content"])
        self.assertEqual(raws[0]["published_at"], "2026-12-24T10:00:00+00:00")
        seen = set()
        recs = records_from_raw(raws, seen, niche="tech_saas", source="telegram_preview",
                                city="Indore", query="founders", fetched_at="2026-12-24T10:00:00Z")
        self.assertEqual([r["platform"] for r in recs], ["telegram", "telegram"])

    def test_contact_shell_yields_nothing(self):
        self.assertEqual(lanes.parse_telegram_preview(TELEGRAM_SHELL, channel="astrosage"), [])


class AtsParserTest(unittest.TestCase):
    def test_greenhouse(self):
        raws = lanes.parse_ats_json(GREENHOUSE, kind="greenhouse", slug="stripe", company="Stripe")
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0]["job_title"], "Account Executive")
        self.assertEqual(raws[0]["url"], "https://example.com/jobs/1?gh_jid=1")

    def test_lever(self):
        raws = lanes.parse_ats_json(LEVER, kind="lever", slug="palantir", company="Palantir")
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0]["job_title"], "Forward Deployed Engineer")
        self.assertTrue(raws[0]["published_at"].startswith("2025"))

    def test_ashby_filters_unlisted(self):
        raws = lanes.parse_ats_json(ASHBY, kind="ashby", slug="Linear", company="Linear")
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0]["title"], "Staff Engineer")

    def test_bad_json_and_kind(self):
        self.assertEqual(lanes.parse_ats_json("not json", kind="greenhouse"), [])
        with self.assertRaises(ValueError):
            lanes.parse_ats_json("{}", kind="workday")


class FetcherTest(unittest.TestCase):
    def make(self, transport, **kw):
        fc = FakeClock()
        kw.setdefault("clock", fc.clock)
        kw.setdefault("sleep", fc.sleep)
        return KeylessFetcher(transport=transport, **kw), fc

    def test_retry_once_on_429_then_ok_and_pacing(self):
        calls = []

        def transport(url, headers):
            calls.append((url, headers))
            return (429, b"") if len(calls) == 1 else (200, b"<rss/>")

        fetcher, fc = self.make(transport)
        out = fetcher.fetch("https://news.google.com/rss/search?q=x", pacing_s=3.0)
        self.assertEqual(out.status, 200)
        self.assertEqual(out.attempts, 2)
        self.assertEqual(fetcher.stats["retries"], 1)
        self.assertEqual(fetcher.stats["requests"], 2)
        # Pacing floor 3s honored between request starts (retry backoff also sleeps).
        self.assertTrue(any(s >= 2.0 for s in fc.slept), fc.slept)

    def test_no_cookies_or_authorization_headers(self):
        seen_headers = []

        def transport(url, headers):
            seen_headers.append(headers)
            return 200, b"ok"

        fetcher, _ = self.make(transport)
        fetcher.fetch("https://t.me/s/founders")
        headers = seen_headers[0]
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("Authorization", headers)
        self.assertIn("User-Agent", headers)

    def test_size_cap(self):
        fetcher, _ = self.make(lambda u, h: (200, b"x" * 5000), max_bytes=100)
        out = fetcher.fetch("https://example.com/big")
        self.assertEqual(out.error, "too_large")
        self.assertEqual(out.body, "")

    def test_404_not_retried(self):
        fetcher, _ = self.make(lambda u, h: (404, b"no"))
        out = fetcher.fetch("https://example.com/missing")
        self.assertEqual(out.status, 404)
        self.assertEqual(out.attempts, 1)


class PlanTest(unittest.TestCase):
    def test_full_plan_matches_sourcemap_caps(self):
        plan = build_plan(tuple(sm.NICHES), [s.id for s in sm.SOURCES if s.id != "searxng_dorks"])
        from collections import Counter
        counts = Counter(r.source_id for r in plan)
        for sid, n in counts.items():
            self.assertLessEqual(n, sm.get_source(sid).budget_cap, sid)
        self.assertEqual(counts["reddit_rss"], 6)
        self.assertEqual(counts["ats_boards"], len(sm.ATS_BOARDS))
        self.assertEqual(sum(counts.values()), 37)  # GN 12 + reddit 6 + telegram 4 + ats 5 + maharera 2 + youtube 5 + hn 3

    def test_ats_only_runs_for_tech_saas(self):
        plan = build_plan(("vastu",), ["ats_boards"])
        self.assertEqual(plan, [])
        plan = build_plan(("tech_saas",), ["ats_boards"])
        self.assertTrue(plan)
        self.assertTrue(all(r.ats_kind for r in plan))

    def test_searxng_never_in_lane_plan(self):
        self.assertEqual(build_plan(tuple(sm.NICHES), ["searxng_dorks"]), [])


MAHARERA_HTML = """<div class="row shadow p-3 mb-5 bg-body rounded">
<div class="col-xl-4"><p class="p-0"># P50500000005</p>
<h4 class="title4"><strong>GREEN CITY 3</strong></h4>
<p class="darkBlue bold ">GREEN SPACE INFRA VENTURES</p>
<ul class="listingList"><li><a href="https://www.google.com/maps/search/?api=1&amp;query=21.017065,79.058966"> Nagpur (Rural) </a></li></ul></div>
<div class="col-xl-6"><div class="greyColor">Pincode</div><p>441108</p>
<div class="greyColor">District</div><p>Nagpur</p></div>
<div class="col-xl-2"><a href="https://maharerait.maharashtra.gov.in/public/project/view/1">View Details</a></div>
</div>"""


class MahareraLaneTest(unittest.TestCase):
    def test_parse_maharera_listing_extracts_card(self):
        recs = lanes.parse_maharera_listing(MAHARERA_HTML)
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["title"], "GREEN CITY 3")
        self.assertEqual(rec["company"], "GREEN SPACE INFRA VENTURES")
        self.assertEqual(rec["district"], "Nagpur")
        self.assertEqual(rec["pin_code"], "441108")
        self.assertEqual(rec["url"],
                         "https://maharerait.maharashtra.gov.in/public/project/view/1")
        self.assertIn("P50500000005", rec["snippet"])
        self.assertIn("Real estate", rec["snippet"])
        self.assertAlmostEqual(rec["lat"], 21.017065, places=5)

    def test_maharera_plan_only_for_real_estate(self):
        plan = build_plan(("real_estate",), ["maharera_listing"])
        self.assertEqual(len(plan), 2)  # pages 1..budget_cap
        self.assertTrue(all(r.source_id == "maharera_listing" for r in plan))
        self.assertEqual(build_plan(("vastu",), ["maharera_listing"]), [])

    def test_parse_body_dispatches_maharera(self):
        req = build_plan(("real_estate",), ["maharera_listing"])[0]
        recs = lanes.parse_body(req, MAHARERA_HTML, max_items=5)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["engine"], "maharera_listing")



HN_JSON = '''{"hits": [
  {"objectID": "401", "title": "Show HN: New devtool for indie hackers",
   "url": "https://example.dev/tool", "story_text": "<p>Built a <b>tool</b></p>",
   "created_at": "2026-12-24T10:00:00Z"},
  {"objectID": "402", "title": "Ask HN: hiring?",
   "url": null, "story_text": null, "created_at": "2026-12-24T11:00:00Z"}
]}'''


class HnLaneTest(unittest.TestCase):
    def test_parse_hn_algolia_hits(self):
        recs = lanes.parse_hn_algolia(HN_JSON)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["url"], "https://example.dev/tool")
        self.assertIn("Built a tool", recs[0]["snippet"])
        self.assertEqual(recs[1]["url"], "https://news.ycombinator.com/item?id=402")

    def test_hn_plan_only_for_tech_saas(self):
        plan = build_plan(("tech_saas",), ["hn_algolia"])
        self.assertEqual(len(plan), 3)  # one query per niche role, budget-capped
        self.assertEqual(build_plan(("vastu",), ["hn_algolia"]), [])

    def test_parse_hn_malformed_is_empty(self):
        self.assertEqual(lanes.parse_hn_algolia("not json"), [])


if __name__ == "__main__":
    unittest.main()
