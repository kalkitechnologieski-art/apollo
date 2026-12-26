"""Unit tests for 120-scenario engine, PII-safe AI funnel, and 8-hop mega OSINT helpers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from collectors.ai_funnel import AIFunnelCache, judge_signal, redact_pii
from collectors.mega_osint import _extract_user_scanner_meta, detect_tech_and_gaps, validate_phone_with_carrier
from collectors.scenario_engine import SCENARIO_RULES, evaluate_scenarios, total_scenario_count
from collectors.smtp_verifier import classify_smtp_codes


class TestScenarioEngine(unittest.TestCase):
    def test_has_at_least_120_unique_scenarios(self) -> None:
        self.assertGreaterEqual(total_scenario_count(), 120)
        ids = [r.id for r in SCENARIO_RULES]
        self.assertEqual(len(ids), len(set(ids)))

    def test_astrology_buyer_with_dob_and_fee(self) -> None:
        v = evaluate_scenarios(
            "Marriage timing delay DOB: 12/04/1994 Indore, please share consultation fee",
            has_wa=True,
        )
        self.assertEqual(v.entity_role, "consumer")
        self.assertEqual(v.urgency_tier, "HOT")
        self.assertGreaterEqual(v.intent_score, 80)
        self.assertEqual(v.recommended_channel, "wa_template")

    def test_vastu_factory_pain(self) -> None:
        v = evaluate_scenarios("Our factory vastu has frequent machine breakdown and cash crunch in Pune")
        self.assertEqual(v.entity_role, "consumer")
        self.assertEqual(v.primary_family, "vastu_spatial")
        self.assertGreaterEqual(v.intent_score, 60)

    def test_rera_new_launch(self) -> None:
        v = evaluate_scenarios("New RERA approved commercial complex launched in Noida 201301", has_email=True, has_wa=True)
        self.assertEqual(v.entity_role, "consumer")
        self.assertEqual(v.recommended_channel, "dual_blitz")

    def test_rival_astrologer_killed_to_competitor(self) -> None:
        v = evaluate_scenarios("I am an astrologer, best astrologer in Indore call now, vashikaran specialist")
        self.assertEqual(v.entity_role, "competitor")
        self.assertEqual(v.recommended_channel, "watchlist")
        self.assertEqual(v.intent_score, 0)

    def test_noise_asmr_and_optout_suppressed(self) -> None:
        self.assertEqual(evaluate_scenarios("Fast & Aggressive ASMR mouth sounds").entity_role, "suppressed")
        self.assertEqual(evaluate_scenarios("Please stop messaging and unsubscribe me").entity_role, "suppressed")
        self.assertEqual(evaluate_scenarios("Radhe Radhe 🙏🙏").entity_role, "suppressed")


class TestAIFunnelAndMegaHelpers(unittest.TestCase):
    def test_redact_pii_strips_sensitive_tokens(self) -> None:
        out = redact_pii("Call me +91 9876543210 or email rohit@example.in visit https://foo.in PIN 452001")
        self.assertNotIn("9876543210", out)
        self.assertNotIn("rohit@example.in", out)
        self.assertNotIn("https://foo.in", out)
        self.assertNotIn("452001", out)
        self.assertIn("[EMAIL]", out)
        self.assertIn("[PHONE]", out)

    def test_deterministic_fallback_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = AIFunnelCache(str(Path(td) / "c.sqlite3"))
            dec = judge_signal("Looking for vastu expert advice for my south facing shop in Bhopal", cache=cache)
            self.assertTrue(dec.is_buyer)
            self.assertEqual(dec.role, "consumer")
            self.assertEqual(dec.provider, "deterministic_120_rules")

    def test_phone_validation_rejects_landline(self) -> None:
        e164, _ = validate_phone_with_carrier("+91 98765 43210")
        self.assertEqual(e164, "+919876543210")
        self.assertEqual(validate_phone_with_carrier("1800-111-222")[0], None)

    def test_tech_gap_detection(self) -> None:
        gaps = detect_tech_and_gaps("<html><body><script src='wp-content/a.js'></script></body></html>", "http://example.in")
        self.assertIn("no_https", gaps)
        self.assertIn("missing_whatsapp_cta", gaps)
        self.assertIn("cms:wordpress", gaps)

    def test_smtp_code_classification(self) -> None:
        self.assertEqual(classify_smtp_codes(250, 550), ("deliverable", True, False))
        self.assertEqual(classify_smtp_codes(250, 250), ("catch_all", True, True))
        self.assertEqual(classify_smtp_codes(550, None), ("invalid", False, False))
        self.assertEqual(classify_smtp_codes(451, None), ("unknown", None, None))
        self.assertEqual(classify_smtp_codes(None, None), ("unknown", None, None))

    def test_user_scanner_meta_extraction(self) -> None:
        sample = [
            {
                "site_name": "github",
                "status": "Found",
                "metadata": {
                    "name": "Riya Biswas",
                    "company": "Hiring Panda",
                    "location": "Patna, India",
                    "website": "https://hiringpanda.in",
                    "avatar": "https://avatars.githubusercontent.com/u/123?v=4",
                },
            }
        ]
        meta = _extract_user_scanner_meta(sample)
        self.assertEqual(meta["hits"], ["github"])
        self.assertEqual(meta["company"], "Hiring Panda")
        self.assertEqual(meta["location"], "Patna, India")
        self.assertTrue(meta["avatar_url"].startswith("https://"))


if __name__ == "__main__":
    unittest.main()
