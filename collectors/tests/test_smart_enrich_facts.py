"""Smart-enrich funnel facts: jobs + identifiers written per enriched entity."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("run_smart_enrich", ROOT / "scripts" / "run_smart_enrich.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


class FakeCursor:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))


def _res(**kw):
    base = {"best_email": None, "best_wa": None, "wa_native_links": False,
            "contact_tier": "HANDLE_ONLY"}
    base.update(kw)
    return SimpleNamespace(**base)


ROW = {"id": "ent-1", "org_id": "org-1", "source_platform": "gbp"}


def test_facts_write_job_and_verified_email():
    cur = FakeCursor()
    mod._record_funnel_facts(cur, ROW, _res(best_email="a@business.in", contact_tier="SINGLE_READY"))
    sqls = " ".join(s for s, _ in cur.calls)
    assert "INSERT INTO enrichment_jobs" in sqls
    assert "INSERT INTO osint_identifiers" in sqls
    # email identifier verified=1 (hygiene/MX-gated in enrich_website)
    ident_params = [p for s, p in cur.calls if "osint_identifiers" in s]
    assert any(p[3] == "email" and p[5] == "a@business.in" and p[6] == 1 for p in ident_params)


def test_facts_whatsapp_verified_only_when_native():
    cur = FakeCursor()
    mod._record_funnel_facts(cur, ROW, _res(best_wa="919876543210", wa_native_links=True, contact_tier="DUAL_GOLD"))
    ident_params = [p for s, p in cur.calls if "osint_identifiers" in s]
    assert any(p[3] == "im_id" and p[4] == "whatsapp" and p[6] == 1 for p in ident_params)

    cur2 = FakeCursor()
    mod._record_funnel_facts(cur2, ROW, _res(best_wa="919876543210", wa_native_links=False, contact_tier="SINGLE_READY"))
    ident_params2 = [p for s, p in cur2.calls if "osint_identifiers" in s]
    assert ident_params2 and all(p[6] == 0 for p in ident_params2)


def test_facts_no_contacts_still_records_job():
    cur = FakeCursor()
    mod._record_funnel_facts(cur, ROW, _res())
    sqls = " ".join(s for s, _ in cur.calls)
    assert "INSERT INTO enrichment_jobs" in sqls
    assert "osint_identifiers" not in sqls
    job_params = [p for s, p in cur.calls if "enrichment_jobs" in s][0]
    assert job_params[-1] == "smart-enrich:ent-1"  # idempotency key

