"""Unit tests for the query template library (no network)."""

import unittest

import queries
from queries import (
    MAX_QUERY_CHARS,
    NICHES,
    SOURCES,
    build_queries,
    collect_queries,
    format_template,
    quote_term,
    resolve_niches,
    resolve_sources,
)


class QuoteTermTest(unittest.TestCase):
    def test_wraps_in_double_quotes(self):
        self.assertEqual(quote_term("vastu consultant"), '"vastu consultant"')

    def test_strips_embedded_quotes_and_control_chars(self):
        self.assertEqual(quote_term('va"stu\x05'), '"vastu"')

    def test_collapses_whitespace(self):
        self.assertEqual(quote_term("  vastu   expert "), '"vastu expert"')

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            quote_term("   ")


class FormatTemplateTest(unittest.TestCase):
    def test_balanced_quotes(self):
        q = format_template(
            "site:linkedin.com/in/ {role_q} {city_q}",
            role="vastu consultant",
            core="vastu",
            city="Indore",
            subreddit="indore",
        )
        self.assertEqual(q, 'site:linkedin.com/in/ "vastu consultant" "Indore"')
        self.assertEqual(q.count('"') % 2, 0)

    def test_missing_city_collapses_cleanly(self):
        q = format_template(
            "site:reddit.com {core_q} {city_q}",
            role="vastu",
            core="vastu",
            city=None,
            subreddit=None,
        )
        self.assertEqual(q, 'site:reddit.com "vastu"')
        self.assertNotIn("  ", q)

    def test_too_long_raises(self):
        with self.assertRaises(ValueError):
            format_template(
                "x" * (MAX_QUERY_CHARS + 5) + " {role_q}",
                role="vastu",
                core="vastu",
                city=None,
                subreddit=None,
            )


class BuildQueriesTest(unittest.TestCase):
    def test_every_niche_source_combination_is_valid(self):
        for niche in NICHES:
            for source in SOURCES:
                specs = build_queries(niche, source)
                self.assertTrue(specs, f"{niche}/{source} produced no queries")
                for spec in specs:
                    self.assertEqual(spec.q.count('"') % 2, 0, spec.q)
                    self.assertNotIn("  ", spec.q)
                    self.assertLessEqual(len(spec.q), MAX_QUERY_CHARS)
                    self.assertNotIn("{", spec.q)
                    self.assertNotIn("}", spec.q)
                    self.assertEqual(spec.niche, niche)
                    self.assertEqual(spec.source, source)

    def test_cap_respected(self):
        specs = build_queries("vastu", "linkedin_profiles", max_queries=2)
        self.assertEqual(len(specs), 2)

    def test_city_override_quoted(self):
        specs = build_queries("vastu", "linkedin_profiles", city="Pune")
        self.assertTrue(any('"Pune"' in s.q for s in specs))
        self.assertFalse(any('"Indore"' in s.q for s in specs))

    def test_unknown_inputs_raise(self):
        with self.assertRaises(ValueError):
            build_queries("nope", "linkedin_profiles")
        with self.assertRaises(ValueError):
            build_queries("vastu", "nope")

    def test_reddit_has_site_dork(self):
        specs = build_queries("vastu", "reddit")
        self.assertTrue(all("site:reddit.com" in s.q for s in specs))


class ResolveTest(unittest.TestCase):
    def test_source_aliases(self):
        self.assertEqual(resolve_sources("linkedin"), ("linkedin_profiles", "linkedin_posts"))
        self.assertEqual(set(resolve_sources("all")), set(SOURCES))
        self.assertEqual(resolve_sources("instagram"), ("instagram",))
        with self.assertRaises(ValueError):
            resolve_sources("myspace")

    def test_niche_aliases(self):
        self.assertEqual(resolve_niches("all"), tuple(NICHES))
        self.assertEqual(resolve_niches("vastu"), ("vastu",))
        with self.assertRaises(ValueError):
            resolve_niches("crypto")


class CollectQueriesTest(unittest.TestCase):
    def test_round_robin_fairness_and_dedupe(self):
        specs = collect_queries(("vastu", "astrology"), ("linkedin_profiles", "reddit"), per_source=2)
        self.assertLessEqual(len(specs), 8)
        qs = [s.q for s in specs]
        self.assertEqual(len(qs), len(set(qs)), "duplicate query strings")
        # first four must cover both sources
        first_sources = {s.source for s in specs[:4]}
        self.assertEqual(first_sources, {"linkedin_profiles", "reddit"})

    def test_total_cap(self):
        specs = collect_queries(tuple(NICHES), SOURCES, per_source=3, total_cap=5)
        self.assertEqual(len(specs), 5)


if __name__ == "__main__":
    unittest.main()
