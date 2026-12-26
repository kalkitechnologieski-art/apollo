#!/usr/bin/env python3
"""Deep 8-Hop Mega OSINT + 120-Scenario + Free LLM Funnel Enrichment Burst.

Runs every 15 minutes inside isolated ``/opt/kalki-osint-venv`` (zero bloat in
``kalki-worker`` 260m cap) on the top ``--limit`` highest-intent un-deep-enriched
leads: executes DNS/SPF/DMARC/MX, GitHub commit emails, ``socialscan``, ``enola``
(407 sites), ``sherlock`` (400+), ``maigret`` (top 120), ``holehe`` (120+), Gravatar,
Indian carrier validation, SearXNG pivot, 120-scenario classification, and PII-safe
Free LLM gray-zone judging — storing full forensic dossiers into
``osint_entities.custom_fields`` and pushing live ``signal_dot`` updates to Redis.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.ai_funnel import available_providers  # noqa: E402
from collectors.mega_osint import run_mega_osint  # noqa: E402
from collectors.scenario_engine import total_scenario_count  # noqa: E402
from scripts.live_publisher import LivePublisher  # noqa: E402


def _load_env_file(path: str) -> None:
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def _connect_db(schema: str) -> Any:
    import pymysql  # noqa: PLC0415

    return pymysql.connect(
        host=os.environ.get("KALKI_MARIADB_HOST", "127.0.0.1"),
        port=int(os.environ.get("KALKI_MARIADB_PORT", "3306")),
        user=os.environ.get("KALKI_DB_USER", "root"),
        password=os.environ["KALKI_DB_ROOT_PASSWORD"],
        database=schema,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="8-Hop Mega OSINT + 120-Scenario + AI Funnel Burst")
    parser.add_argument("--schema", default="kalki_t_m30ke1f5")
    parser.add_argument("--org8", default="m30ke1f5")
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--deep", action="store_true", help="Enable sherlock/maigret/searxng hops")
    parser.add_argument("--env-file", default="/opt/kalki/compose/.env")
    args = parser.parse_args()

    _load_env_file(args.env_file)
    if os.environ.get("KALKI_MARIADB_HOST") in (None, "", "mariadb"):
        os.environ["KALKI_MARIADB_HOST"] = "127.0.0.1"
    if not os.environ.get("KALKI_REDIS_URL"):
        os.environ["KALKI_REDIS_URL"] = "redis://127.0.0.1:6379/0"

    conn = _connect_db(args.schema)
    pub = LivePublisher(org8=args.org8)
    job_id = f"mega-{int(time.time())}"
    pub.publish_job_update(job_id=job_id, kind="mega_osint_8hop", status="running", done=0, total=args.limit)

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.id, e.org_id, e.name, e.email, e.whatsapp_e164, e.phone_e164,
                       e.website, e.city, e.pin_code, e.lat, e.lng, e.source_platform,
                       e.consumer_score, e.notes, e.custom_fields
                FROM osint_entities e
                WHERE e.entity_role = 'consumer'
                  AND e.enrichment_stage < 3
                  AND (e.consumer_score >= 68 OR e.website IS NOT NULL OR e.email IS NOT NULL)
                ORDER BY
                  (e.email IS NOT NULL AND e.whatsapp_e164 IS NOT NULL) DESC,
                  (e.source_platform IN ('youtube', 'reddit', 'quora', 'linkedin', 'facebook', 'telegram')) DESC,
                  e.consumer_score DESC,
                  e.last_seen_at DESC
                LIMIT %s
                """,
                (max(1, min(args.limit, 15)),),
            )
            rows = cur.fetchall()

        stats: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "scenarios_loaded": total_scenario_count(),
            "llm_providers_configured": available_providers(),
            "candidates": len(rows),
            "processed": 0,
            "reclassified_competitor": 0,
            "suppressed_noise": 0,
            "merge_safe_75": 0,
            "holehe_verified": 0,
            "smtp_deliverable": 0,
            "ignorant_verified": 0,
            "dns_mx_verified": 0,
            "dots_sent": 0,
            "samples": [],
        }

        with conn.cursor() as cur:
            for idx, r in enumerate(rows, start=1):
                handle = str(r.get("name") or "").strip() if r.get("source_platform") in ("youtube", "reddit", "x", "instagram") else None
                res = run_mega_osint(
                    name=str(r.get("name") or ""),
                    text=str(r.get("notes") or ""),
                    handle=handle,
                    website=r.get("website"),
                    email=r.get("email"),
                    phone=r.get("whatsapp_e164") or r.get("phone_e164"),
                    city=r.get("city"),
                    source_platform=str(r.get("source_platform") or ""),
                    deep_mode=bool(args.deep),
                    enable_ai=True,
                )
                stats["processed"] += 1
                if res.entity_role == "competitor":
                    stats["reclassified_competitor"] += 1
                elif res.entity_role == "suppressed":
                    stats["suppressed_noise"] += 1
                if res.merge_safe:
                    stats["merge_safe_75"] += 1
                if res.email_holehe_hits > 0:
                    stats["holehe_verified"] += 1
                if res.smtp_status == "deliverable":
                    stats["smtp_deliverable"] += 1
                if res.ignorant_hits:
                    stats["ignorant_verified"] += 1
                if res.dns_info.get("has_mx"):
                    stats["dns_mx_verified"] += 1

                # Merge dossier safely into custom_fields JSON
                try:
                    existing_cf = json.loads(r["custom_fields"]) if r.get("custom_fields") else {}
                    if not isinstance(existing_cf, dict):
                        existing_cf = {}
                except Exception:
                    existing_cf = {}

                dossier = {
                    "mega_osint_at": datetime.now(timezone.utc).isoformat(),
                    "hops": res.hops_executed,
                    "scenario_id": res.scenario.primary_scenario_id if res.scenario else None,
                    "scenario_label": res.scenario.primary_label if res.scenario else None,
                    "family": res.scenario.primary_family if res.scenario else None,
                    "urgency": res.scenario.urgency_tier if res.scenario else None,
                    "channel": res.scenario.recommended_channel if res.scenario else None,
                    "identity_score": res.identity_score,
                    "merge_safe": res.merge_safe,
                    "contact_tier": res.contact_tier,
                    "carrier": res.phone_carrier,
                    "ignorant_hits": res.ignorant_hits,
                    "smtp_status": res.smtp_status,
                    "smtp_deliverable": res.smtp_deliverable,
                    "dns": res.dns_info,
                    "holehe_hits": res.email_holehe_hits,
                    "gravatar": res.email_gravatar,
                    "avatar_url": res.avatar_url,
                    "user_scanner_hits": res.user_scanner_meta.get("hits", []),
                    "socialscan": res.socialscan_confirmed,
                    "profiles": res.social_profiles[:10],
                    "github_emails": res.github_emails,
                    "searxng_hits": res.searxng_hits,
                    "tech_gaps": res.tech_gaps,
                    "ai_provider": res.ai_decision.provider if res.ai_decision else None,
                    "ai_opener": res.ai_decision.suggested_opener if res.ai_decision else None,
                }
                existing_cf["mega_dossier"] = dossier

                new_score = res.final_score if res.entity_role == "consumer" else 0
                suppression_reason = (
                    (res.scenario.primary_scenario_id or "ai_scenario_suppressed")
                    if res.entity_role == "suppressed" and res.scenario
                    else ("ai_scenario_suppressed" if res.entity_role == "suppressed" else None)
                )
                cur.execute(
                    """
                    UPDATE osint_entities
                    SET entity_role = %s,
                        suppression_reason = CASE WHEN %s = 'suppressed' THEN COALESCE(%s, suppression_reason, 'ai_scenario_suppressed') ELSE suppression_reason END,
                        email = COALESCE(%s, email),
                        phone_e164 = COALESCE(%s, phone_e164),
                        whatsapp_e164 = COALESCE(%s, whatsapp_e164),
                        city = COALESCE(%s, city),
                        pin_code = COALESCE(%s, pin_code),
                        consumer_score = %s,
                        enrichment_stage = 3,
                        custom_fields = %s,
                        last_enriched_at = NOW(3)
                    WHERE id = %s AND org_id = %s
                    """,
                    (
                        res.entity_role,
                        res.entity_role,
                        suppression_reason,
                        res.email,
                        res.phone_e164,
                        res.wa_e164,
                        res.city,
                        res.pin_code,
                        new_score,
                        json.dumps(existing_cf, separators=(",", ":")),
                        r["id"],
                        r["org_id"],
                    ),
                )

                if res.entity_role == "consumer" and (res.email or res.wa_e164) and r.get("lat") is not None and r.get("lng") is not None:
                    if pub.publish_signal_dot(
                        signal_id=f"mega-{r['id']}",
                        entity_id=str(r["id"]),
                        signal_type="comment",
                        platform=str(r.get("source_platform") or "other"),
                        signal_kind="mega_enriched",
                        name=str(r.get("name") or ""),
                        email=res.email or r.get("email"),
                        phone=res.wa_e164 or r.get("whatsapp_e164"),
                        pin_code=res.pin_code or r.get("pin_code"),
                        lat=float(r["lat"]),
                        lng=float(r["lng"]),
                        score=new_score,
                        signal_text=f"[{dossier['scenario_id'] or 'INTENT'}] {dossier['scenario_label'] or r.get('name')}",
                        source_url=str(r.get("website") or "https://astradesk.kalki-intelligence.in/map"),
                    ):
                        stats["dots_sent"] += 1

                stats["samples"].append(
                    {
                        "name": str(r.get("name") or "")[:40],
                        "role": res.entity_role,
                        "tier": res.contact_tier,
                        "scenario": dossier["scenario_id"],
                        "id_score": res.identity_score,
                        "dns_mx": bool(res.dns_info.get("has_mx")),
                        "holehe": res.email_holehe_hits,
                        "carrier": res.phone_carrier,
                        "hops": len(res.hops_executed),
                        "ai": dossier["ai_provider"],
                    }
                )
                pub.publish_job_update(job_id=job_id, kind="mega_osint_8hop", status="running" if idx < len(rows) else "done", done=idx, total=len(rows))

        stats["redis_published"] = pub.published
        print(json.dumps(stats, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
