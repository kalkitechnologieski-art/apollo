#!/usr/bin/env python3
"""Live demand-quality report: proven accuracy metrics per tenant, from facts.

Reads the tenant schemas through the running MariaDB container (same access
pattern as geodata/backfill_geocode.py) and prints one JSON document: capture
volume, geocode/enrichment coverage, contactability (email/phone/WhatsApp/
dual), hot-lead share, top signal kinds/cities, and deterministic intent
tiers. Nothing here is estimated ? every number is a COUNT over live rows.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys


def _query(container: str, sql: str) -> list[list[str]]:
    cmd = [
        "docker", "exec", container, "sh", "-lc",
        'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" -N -e "' + sql.replace('"', '\\"') + '"',
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"query failed: {sql[:80]}... err={proc.stderr.strip()[:200]}")
    return [line.split("\t") for line in proc.stdout.splitlines() if line.strip()]


def _pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def tenant_report(container: str, schema: str) -> dict:
    def one(sql: str) -> list[str]:
        rows = _query(container, sql)
        return rows[0] if rows else []

    tot = one(
        f"SELECT (SELECT COUNT(*) FROM {schema}.osint_signals),"
        f"(SELECT COUNT(*) FROM {schema}.osint_signals WHERE lat IS NOT NULL),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities WHERE last_enriched_at IS NOT NULL),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities WHERE consumer_score >= 70),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities WHERE email IS NOT NULL AND email <> ''),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities WHERE phone_e164 IS NOT NULL AND phone_e164 <> ''),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities WHERE whatsapp_e164 IS NOT NULL AND whatsapp_e164 <> ''),"
        f"(SELECT COUNT(*) FROM {schema}.osint_entities WHERE email IS NOT NULL AND email <> '' "
        f"AND whatsapp_e164 IS NOT NULL AND whatsapp_e164 <> '');"
    )
    signals, geo, entities, enriched, hot, email_n, phone_n, wa_n, dual_n = (int(x) for x in tot[:9])
    intent = one(
        f"SELECT SUM(CASE WHEN CONCAT_WS(' ', headline, body) REGEXP '(?i)looking for|need|require|want to buy|booking|price|cost|quote|whatsapp|call me' THEN 1 ELSE 0 END),"
        f"SUM(CASE WHEN CONCAT_WS(' ', headline, body) REGEXP '(?i)recommend|suggest|best|good|top|review' THEN 1 ELSE 0 END),"
        f"SUM(CASE WHEN CONCAT_WS(' ', headline, body) REGEXP '(?i)problem|issue|delay|complaint|worst|help' THEN 1 ELSE 0 END),"
        f"SUM(CASE WHEN CONCAT_WS(' ', headline, body) REGEXP '(?i)looking for|need|require|want to buy|booking|price|cost|quote|whatsapp|call me|recommend|suggest|best|good|top|review|problem|issue|delay|complaint|worst|help' THEN 1 ELSE 0 END),"
        f"COUNT(*) FROM {schema}.osint_signals;"
    )
    def _to_int(x: str) -> int:
        return int(float(x)) if x and x != 'NULL' else 0

    explicit, advise, pain, union_n = (_to_int(x) for x in intent[:4])
    kinds = {r[0]: int(r[1]) for r in _query(
        container,
        f"SELECT signal_kind, COUNT(*) FROM {schema}.osint_signals GROUP BY signal_kind ORDER BY 2 DESC LIMIT 10;")}
    cities = {r[0]: int(r[1]) for r in _query(
        container,
        f"SELECT e.city, COUNT(*) FROM {schema}.osint_signals s JOIN {schema}.osint_entities e "
        f"ON e.id = s.entity_id WHERE e.city IS NOT NULL AND e.city <> '' GROUP BY e.city ORDER BY 2 DESC LIMIT 10;")}
    return {
        "schema": schema,
        "signals_total": signals,
        "entities_total": entities,
        "signals_geocoded_pct": _pct(geo, signals),
        "entities_enriched_pct": _pct(enriched, entities),
        "entities_hot_share_pct": _pct(hot, entities),
        "contactability": {
            "email_pct": _pct(email_n, entities),
            "phone_pct": _pct(phone_n, entities),
            "whatsapp_pct": _pct(wa_n, entities),
            "dual_channel_pct": _pct(dual_n, entities),
        },
        "intent_tiers": {
            "explicit_buy": explicit,
            "advise_seek": advise,
            "pain": pain,
            "info": max(0, signals - union_n),
        },
        "top_signal_kinds": kinds,
        "top_cities": cities,
    }


def judge_agreement() -> dict:
    """LLM-vs-deterministic agreement from the funnel judge_log (if persisted)."""
    import os
    import sqlite3

    for path in ("/opt/kalki/data/ai-funnel/cache.sqlite3",
                 "/var/lib/docker/volumes/kalki-collector-cache/_data/collectors/ai-funnel/cache.sqlite3",
                 "/tmp/kalki_ai_funnel_cache.sqlite3"):
        if not os.path.exists(path):
            continue
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT provider, COUNT(*), SUM(agreed = 1), SUM(agreed IS NOT NULL) "
                "FROM judge_log GROUP BY provider").fetchall()
            con.close()
        except sqlite3.Error:
            continue
        by_provider = {
            prov: {"judged": int(n), "agree_pct": round(100.0 * int(ag) / int(scored), 1) if scored else 0.0}
            for prov, n, ag, scored in rows
        }
        total_scored = sum(int(r[3] or 0) for r in rows)
        total_agree = sum(int(r[2] or 0) for r in rows)
        return {
            "source": path,
            "judged_total": sum(int(r[1]) for r in rows),
            "agreement_pct": round(100.0 * total_agree / total_scored, 1) if total_scored else 0.0,
            "by_provider": by_provider,
        }
    return {"source": None, "judged_total": 0, "agreement_pct": 0.0, "by_provider": {}}


def main() -> int:
    ap = argparse.ArgumentParser(description="live demand-quality report per tenant")
    ap.add_argument("--container", default="kalki-mariadb")
    ap.add_argument("--tenant", action="append", default=[],
                    help="tenant schema (repeatable); default: discover kalki_t_*")
    args = ap.parse_args()
    tenants = args.tenant
    if not tenants:
        rows = _query(args.container,
                      "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME LIKE 'kalki_t_%';")
        tenants = [r[0] for r in rows]
    report = {"tenants": [tenant_report(args.container, t) for t in tenants],
              "llm_judge": judge_agreement()}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

