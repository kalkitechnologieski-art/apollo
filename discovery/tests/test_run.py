"""Unit tests for run.py helpers (no network; SearxClient is faked)."""

import io
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import run


class OutputHelpersTest(unittest.TestCase):
    def test_write_jsonl_and_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for i in range(5):
                (out / f"discovery-2026010{i}-vastu-x.jsonl").write_text("{}\n")
            records = [{"a": 1}, {"b": "ü"}]
            target = out / "discovery-20260105-vastu-y.jsonl"
            run.write_jsonl(records, target)
            lines = target.read_text(encoding="utf-8").splitlines()
            self.assertEqual([json.loads(l) for l in lines], records)
            removed = run.prune_out_dir(out, keep=3)
            left = sorted(p.name for p in out.glob("discovery-*.jsonl"))
            self.assertEqual(len(left), 3)
            self.assertEqual(len(removed), 3)

    def test_platform_table(self):
        table = run.platform_table(
            [{"platform": "linkedin"}, {"platform": "linkedin"}, {"platform": "other"}]
        )
        self.assertIn("linkedin", table)
        self.assertIn("2", table)

    def test_format_sample(self):
        text = run.format_sample(
            {"platform": "reddit", "title": "T", "canonical_url": "https://r.example/x",
             "snippet": "s" * 300}
        )
        self.assertIn("[reddit] T", text)
        self.assertIn("https://r.example/x", text)
        self.assertLess(len(text.splitlines()[2]), 160)


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.stats = Counter()
        self.unresponsive = Counter()
        self.budget = kwargs.get("budget", 40)

    def search(self, q, categories=None, engines=None):
        self.stats["requests"] += 1
        self.unresponsive[("brave", "too many requests")] += 1
        return {
            "results": [
                {"url": "https://www.linkedin.com/in/dupe/?utm_source=x",
                 "title": "Dupe <b>One</b>", "content": "hello &amp; world",
                 "engine": "bing", "score": 1.2},
                {"url": "https://linkedin.com/in/dupe/", "title": "dupe", "content": "",
                 "engine": "bing", "score": 0.5},
                {"url": "https://en.wikipedia.org/wiki/Vastu", "title": "noise",
                 "content": "", "engine": "bing", "score": 1.0},
            ],
            "unresponsive_engines": [["brave", "too many requests"]],
        }


class MainTest(unittest.TestCase):
    def test_dry_run_prints_queries_and_sends_nothing(self):
        buf = io.StringIO()
        with mock.patch.object(run, "SearxClient", side_effect=AssertionError("must not connect")):
            with redirect_stdout(buf):
                rc = run.main(["--niche", "vastu", "--source", "linkedin", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("planned", buf.getvalue())
        self.assertIn("site:linkedin.com", buf.getvalue())

    def test_live_path_with_fake_client_writes_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with mock.patch.object(run, "SearxClient", FakeClient):
                with redirect_stdout(buf):
                    rc = run.main([
                        "--niche", "vastu", "--source", "reddit",
                        "--per-source", "2", "--max-queries", "2",
                        "--out", tmp, "--sample", "1",
                    ])
            files = list(Path(tmp).glob("discovery-*.jsonl"))
            self.assertEqual(rc, 0)
            self.assertEqual(len(files), 1, buf.getvalue())
            records = [json.loads(l) for l in files[0].read_text().splitlines()]
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["platform"], "linkedin")
            self.assertEqual(rec["canonical_url"], "https://linkedin.com/in/dupe")
            self.assertEqual(rec["snippet"], "hello & world")
            self.assertEqual(rec["niche"], "vastu")
            self.assertEqual(rec["source"], "reddit")
            self.assertIn("fetched_at", rec)
            self.assertIn("Discovery run summary", buf.getvalue())

    def test_bad_source_exits_2(self):
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            run.main(["--source", "nope", "--dry-run"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
