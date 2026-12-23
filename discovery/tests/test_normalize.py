"""Unit tests for URL canonicalisation / classification / dedupe (no network)."""

import unittest

from normalize import (
    DEFAULT_NOISE,
    canonicalize_url,
    classify_platform,
    clean_text,
    is_noise,
    normalize_results,
)


class CanonicalizeTest(unittest.TestCase):
    def test_lowercases_host_and_strips_www(self):
        self.assertEqual(
            canonicalize_url("HTTPS://WWW.Example.COM/Path/"),
            "https://example.com/Path",
        )

    def test_removes_tracking_params_and_sorts(self):
        url = "https://example.com/a?utm_source=x&b=2&fbclid=zz&a=1#frag"
        self.assertEqual(canonicalize_url(url), "https://example.com/a?a=1&b=2")

    def test_keeps_meaningful_params(self):
        self.assertEqual(
            canonicalize_url("https://youtube.com/watch?v=abc&utm_medium=social"),
            "https://youtube.com/watch?v=abc",
        )

    def test_default_port_and_root_slash(self):
        self.assertEqual(canonicalize_url("http://example.com:80/"), "http://example.com/")
        self.assertEqual(canonicalize_url("https://example.com:443"), "https://example.com/")

    def test_non_web_schemes_dropped(self):
        self.assertEqual(canonicalize_url("mailto:a@b.c"), "")
        self.assertEqual(canonicalize_url("tel:+123"), "")
        self.assertEqual(canonicalize_url(""), "")

    def test_youtu_be_expanded(self):
        self.assertEqual(
            canonicalize_url("https://youtu.be/abc123"),
            "https://youtube.com/watch?v=abc123",
        )

    def test_collapses_duplicate_slashes(self):
        self.assertEqual(canonicalize_url("https://example.com//a///b"), "https://example.com/a/b")


class ClassifyTest(unittest.TestCase):
    def test_platforms(self):
        cases = {
            "https://www.linkedin.com/in/foo": "linkedin",
            "https://in.linkedin.com/in/foo": "linkedin",
            "https://instagram.com/p/x": "instagram",
            "https://www.facebook.com/x": "facebook",
            "https://twitter.com/x": "x",
            "https://x.com/x": "x",
            "https://www.reddit.com/r/india": "reddit",
            "https://www.quora.com/q": "quora",
            "https://t.me/channel": "telegram",
            "https://www.youtube.com/watch?v=1": "youtube",
            "https://youtu.be/1": "youtube",
            "https://g.page/my-business": "gbp",
            "https://www.google.com/maps/place/x": "gbp",
            "https://mybiz.business.site": "gbp",
            "https://someblog.example": "other",
        }
        for url, expected in cases.items():
            self.assertEqual(classify_platform(url), expected, url)

    def test_bare_host(self):
        self.assertEqual(classify_platform("linkedin.com"), "linkedin")
        self.assertEqual(classify_platform("www.instagram.com"), "instagram")


class NoiseTest(unittest.TestCase):
    def test_noise_domains(self):
        self.assertTrue(is_noise("https://en.wikipedia.org/wiki/Vastu"))
        self.assertTrue(is_noise("https://sub.pinterest.com/x"))
        self.assertFalse(is_noise("https://www.linkedin.com/in/x"))
        self.assertIn("wikipedia.org", DEFAULT_NOISE)


class CleanTextTest(unittest.TestCase):
    def test_strips_tags_and_entities(self):
        self.assertEqual(clean_text("<b>Hello</b> &amp; <i>world</i>"), "Hello & world")

    def test_truncates(self):
        self.assertEqual(len(clean_text("x" * 500, limit=10)), 10)

    def test_none(self):
        self.assertEqual(clean_text(None), "")


def raw(url, **kw):
    base = {"url": url, "title": "t", "content": "c", "engine": "bing", "score": 1.0}
    base.update(kw)
    return base


class NormalizeResultsTest(unittest.TestCase):
    def test_fields_and_platform(self):
        out = normalize_results([raw("https://www.linkedin.com/in/foo/?utm_source=x",
                                     engines=["bing", "brave"])])
        self.assertEqual(len(out), 1)
        rec = out[0]
        self.assertEqual(rec["platform"], "linkedin")
        self.assertEqual(rec["canonical_url"], "https://linkedin.com/in/foo")
        self.assertEqual(rec["engines"], ["bing", "brave"])
        self.assertEqual(rec["score"], 1.0)

    def test_dedupe_within_and_across_calls(self):
        seen = set()
        first = normalize_results(
            [raw("https://linkedin.com/in/a"), raw("https://www.linkedin.com/in/a/")], seen
        )
        self.assertEqual(len(first), 1)
        second = normalize_results([raw("https://linkedin.com/in/a")], seen)
        self.assertEqual(second, [])

    def test_noise_dropped(self):
        out = normalize_results([raw("https://en.wikipedia.org/wiki/Vastu"), raw("https://linkedin.com/in/b")])
        self.assertEqual([r["platform"] for r in out], ["linkedin"])

    def test_cap(self):
        raws = [raw(f"https://example.com/{i}") for i in range(10)]
        self.assertEqual(len(normalize_results(raws, max_per_query=3)), 3)

    def test_bad_urls_skipped(self):
        out = normalize_results([raw("mailto:x@y.z"), raw("not a url"), raw("https://ok.example")])
        self.assertEqual(len(out), 1)

    def test_missing_fields_tolerated(self):
        out = normalize_results([{"url": "https://ok.example"}])
        self.assertEqual(out[0]["title"], "")
        self.assertEqual(out[0]["engines"], [])
        self.assertEqual(out[0]["score"], 0.0)


if __name__ == "__main__":
    unittest.main()
