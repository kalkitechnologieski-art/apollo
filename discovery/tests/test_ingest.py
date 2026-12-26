"""Ingest dedupe/idempotency tests over a fake DB cursor (no DB, no network)."""

import unittest
from datetime import datetime, timezone

import ingest
from ingest import DBAPIStore, ENTITY_COLUMNS, SIGNAL_COLUMNS

ORG8 = "m30ke1f5"
ORG_UUID = "0f000000-0000-4000-8000-0000000000a1"
NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


class FakeState:
    def __init__(self):
        self.entities_by_hash = {}
        self.entities_by_id = {}
        self.signals_by_key = {}


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self._rows = []

    def execute(self, sql, params=()):
        self._rows = []
        up = sql.upper()
        if "FROM ORGS" in up:
            self._rows = [(ORG_UUID,)] if params and params[0] == ORG8 else []
        elif "SELECT DEDUPE_HASH" in up:
            for h in params[1:]:
                ent = self.state.entities_by_hash.get(h)
                if ent:
                    self._rows.append((h, ent["id"]))
        elif "FROM OSINT_SIGNALS" in up and up.strip().startswith("SELECT"):
            wanted = set(params[1:])
            for row in self.state.signals_by_key.values():
                if row["entity_id"] in wanted:
                    self._rows.append((row["platform"], row["entity_id"],
                                       row["source_url"][:191]))
        elif "INSERT INTO OSINT_ENTITIES" in up:
            width = len(ENTITY_COLUMNS)
            vals = list(params)
            for i in range(0, len(vals), width):
                row = dict(zip(ENTITY_COLUMNS, vals[i:i + width]))
                self.state.entities_by_hash[row["dedupe_hash"]] = row
                self.state.entities_by_id[row["id"]] = row
        elif "INSERT INTO OSINT_SIGNALS" in up:
            width = len(SIGNAL_COLUMNS)
            vals = list(params)
            for i in range(0, len(vals), width):
                row = dict(zip(SIGNAL_COLUMNS, vals[i:i + width]))
                key = (row["platform"], row["entity_id"], row["source_url"][:191])
                self.state.signals_by_key[key] = row
        return len(self._rows)

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, state):
        self.state = state

    def cursor(self):
        return FakeCursor(self.state)

    def commit(self):
        pass

    def close(self):
        pass


def rec(url, **kw):
    base = {
        "url": url, "canonical_url": url, "title": "Best vastu consultant in Indore",
        "snippet": "Review: best vastu consultant in Indore, recommended by clients",
        "platform": "other", "engines": [], "score": 1.0, "niche": "vastu",
        "source": "google_news_rss", "city": "Indore", "query": "vastu consultant Indore",
        "fetched_at": "2026-12-24T11:00:00Z",
    }
    base.update(kw)
    return base


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.state = FakeState()
        self.store = DBAPIStore(FakeConn(self.state), FakeConn(self.state))
        self.geocoder = ingest.CityGeocoder()

    def test_resolve_org_uuid_via_fake_cursor(self):
        self.assertEqual(self.store.resolve_org_uuid(ORG8), ORG_UUID)

    def test_insert_then_second_run_inserts_zero(self):
        records = [
            rec("https://example.com/a?utm_source=x", title="A"),
            rec("https://example.com/a/", title="A dup"),  # canonical-equal dupe
            rec("https://www.reddit.com/r/indore/comments/1/x/", platform="reddit",
                source="reddit_rss"),
        ]
        first = ingest.ingest_records(records, self.store, ORG_UUID,
                                      geocoder=self.geocoder, collected_at=NOW)
        self.assertEqual(first["inserted"], 2)
        self.assertEqual(first["skipped"], 1)
        self.assertEqual(len(self.state.entities_by_id), 2)
        self.assertEqual(len(self.state.signals_by_key), 2)

        second = ingest.ingest_records(records, self.store, ORG_UUID,
                                       geocoder=self.geocoder, collected_at=NOW)
        self.assertEqual(second["inserted"], 0)
        self.assertEqual(second["would_insert"], 0)
        self.assertEqual(len(self.state.entities_by_id), 2)
        self.assertEqual(len(self.state.signals_by_key), 2)

    def test_dry_run_touches_nothing(self):
        result = ingest.ingest_records([rec("https://example.com/a")], self.store, ORG_UUID,
                                       geocoder=self.geocoder, collected_at=NOW, dry_run=True)
        self.assertEqual(result["inserted"], 0)
        self.assertEqual(result["would_insert"], 1)
        self.assertEqual(self.state.entities_by_id, {})

    def test_ats_record_maps_to_hiring_signal(self):
        record = rec("https://stripe.com/jobs/search?gh_jid=1", source="ats_boards",
                     ats_kind="greenhouse", company="Stripe",
                     job_title="Account Executive", title="Account Executive",
                     niche="tech_saas", city=None)
        result = ingest.ingest_records([record], self.store, ORG_UUID,
                                       geocoder=self.geocoder, collected_at=NOW)
        self.assertEqual(result["inserted"], 1)
        signal = next(iter(self.state.signals_by_key.values()))
        self.assertEqual(signal["signal_kind"], "ats_greenhouse")
        self.assertEqual(signal["signal_type"], "hiring")
        self.assertEqual(signal["job_title"], "Account Executive")

    def test_geocode_indore_and_unknown_city(self):
        entity, signal, _ = ingest.record_to_rows(
            rec("https://example.com/a"), ORG_UUID, self.geocoder, NOW)
        self.assertEqual(float(entity["lat"]), 22.7196)
        self.assertEqual(float(entity["lng"]), 75.8577)
        self.assertEqual(entity["city"], "Indore")

        entity2, _, _ = ingest.record_to_rows(
            rec("https://example.com/b", city="Nowhereville"), ORG_UUID, self.geocoder, NOW)
        self.assertIsNone(entity2["lat"])
        self.assertIsNone(entity2["lng"])
        self.assertEqual(entity2["city"], "Nowhereville")  # city text kept, coords honestly null

    def test_invalid_records_skipped(self):
        result = ingest.ingest_records(
            [{"url": "mailto:x@y.z"},
             {"url": "https://example.com/ok", "title": "Best clinic in Indore",
              "snippet": "Recommended dental clinic review"}],
            self.store, ORG_UUID, geocoder=self.geocoder, collected_at=NOW)
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(result["invalid"], 1)


class HelpersTest(unittest.TestCase):
    def test_parse_since(self):
        self.assertEqual(ingest.parse_since("48h", now=NOW),
                         datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc))
        self.assertIsNone(ingest.parse_since("all", now=NOW))
        self.assertIsNotNone(ingest.parse_since("2026-12-24T00:00:00Z", now=NOW))
        with self.assertRaises(ingest.IngestError):
            ingest.parse_since("last-week-ish", now=NOW)

    def test_validate_org8(self):
        self.assertEqual(ingest.validate_org8("M30KE1F5"), "m30ke1f5")
        with self.assertRaises(ingest.IngestError):
            ingest.validate_org8("bad;DROP")

    def test_sql_literal_escapes_quotes(self):
        self.assertEqual(ingest.sql_literal("a'b"), "'a\\'b'")
        self.assertEqual(ingest.sql_literal(None), "NULL")
        self.assertEqual(ingest.sql_literal(3), "3")


if __name__ == "__main__":
    unittest.main()
