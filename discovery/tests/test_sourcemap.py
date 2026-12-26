"""Source-map completeness tests (no network)."""

import unittest

import sourcemap as sm
from queries import NICHES


class SourceMapCompletenessTest(unittest.TestCase):
    def test_required_sources_present(self):
        ids = {s.id for s in sm.SOURCES}
        self.assertTrue({
            "searxng_dorks", "google_news_rss", "reddit_rss",
            "telegram_preview", "ats_boards", "youtube_rss",
        } <= ids)

    def test_every_source_has_cadence_caps_pacing_template_parser(self):
        for s in sm.SOURCES:
            self.assertGreater(s.cadence_s, 0, s.id)
            self.assertGreaterEqual(s.pacing_s, 2.0, s.id)
            self.assertGreaterEqual(s.budget_cap, 0, s.id)
            self.assertTrue(s.template, s.id)
            self.assertTrue(s.parser, s.id)
            self.assertTrue(s.platforms, s.id)
            for niche in s.niches:
                self.assertIn(niche, NICHES, f"{s.id}/{niche}")

    def test_enabled_sources_have_positive_budget(self):
        for s in sm.SOURCES:
            if s.enabled:
                self.assertGreater(s.budget_cap, 0, s.id)

    def test_map_is_structurally_sound(self):
        self.assertEqual(sm.validate_sourcemap(), [])

    def test_ids_unique(self):
        ids = [s.id for s in sm.SOURCES]
        self.assertEqual(len(ids), len(set(ids)))


class SeedTest(unittest.TestCase):
    def test_reddit_subreddits_are_exactly_queries_seeds(self):
        for niche, spec in NICHES.items():
            self.assertEqual(sm.REDDIT_SUBREDDITS[niche], tuple(spec["subreddits"]), niche)

    def test_google_news_url_template(self):
        url = sm.google_news_url("vastu consultant Indore")
        self.assertTrue(url.startswith("https://news.google.com/rss/search?q="))
        self.assertIn("hl=en-IN", url)
        self.assertIn("gl=IN", url)
        self.assertIn("ceid=IN:en", url)

    def test_google_news_queries_capped_and_sane(self):
        for niche in NICHES:
            qs = sm.google_news_queries(niche)
            self.assertTrue(1 <= len(qs) <= 4, niche)
            self.assertTrue(all(q.strip() for q in qs))

    def test_telegram_seeds_documented(self):
        # Keys cover every niche; astrology is an explicitly documented empty
        # seed (no verified preview handle), never an invented one.
        self.assertEqual(set(sm.TELEGRAM_CHANNELS), set(NICHES))
        self.assertEqual(sm.TELEGRAM_CHANNELS["astrology"], ())
        total = sum(len(v) for v in sm.TELEGRAM_CHANNELS.values())
        self.assertLessEqual(total, sm.get_source("telegram_preview").budget_cap)
        for handles in sm.TELEGRAM_CHANNELS.values():
            for h in handles:
                self.assertNotIn("@", h)
                self.assertNotIn("/", h)
                self.assertNotIn(" ", h)

    def test_ats_templates_and_seeds(self):
        self.assertIn("boards-api.greenhouse.io", sm.ATS_TEMPLATES["greenhouse"])
        self.assertIn("api.lever.co", sm.ATS_TEMPLATES["lever"])
        self.assertIn("api.ashbyhq.com", sm.ATS_TEMPLATES["ashby"])
        for board in sm.ATS_BOARDS:
            self.assertIn(board["kind"], sm.ATS_TEMPLATES)
            self.assertTrue(board["slug"])
            self.assertIn(board["niche"], NICHES)
        self.assertEqual(sm.ats_url("greenhouse", "stripe"),
                         "https://boards-api.greenhouse.io/v1/boards/stripe/jobs")

    def test_youtube_seeded_and_enabled(self):
        # Seeds were operator-verified live 2026-12-26 (Yandex SERP + RSS counts);
        # a niche with no verified channel stays empty rather than invented.
        spec = sm.get_source("youtube_rss")
        self.assertTrue(spec.enabled)
        self.assertGreater(spec.budget_cap, 0)
        self.assertTrue(sm.YOUTUBE_CHANNEL_IDS["vastu"])
        self.assertTrue(sm.YOUTUBE_CHANNEL_IDS["astrology"])
        self.assertEqual(sm.YOUTUBE_CHANNEL_IDS["tech_saas"], ())
        for ids in sm.YOUTUBE_CHANNEL_IDS.values():
            for cid in ids:
                self.assertRegex(cid, r"^UC[\w-]{20,}$")

    def test_auth_walled_platforms_excluded_from_direct_lanes(self):
        excluded = {e["platform"] for e in sm.AUTH_WALLED_EXCLUDED}
        self.assertEqual(excluded, {"linkedin", "instagram", "facebook"})
        for e in sm.AUTH_WALLED_EXCLUDED:
            self.assertEqual(e["status"], "auth_wall")
        # No enabled keyless lane has a direct-fetch kind for them.
        direct_kinds = {s.kind for s in sm.SOURCES if s.enabled and s.kind != "searxng_dorks"}
        self.assertFalse(any("linkedin" in k or "instagram" in k or "facebook" in k
                             for k in direct_kinds))


if __name__ == "__main__":
    unittest.main()
