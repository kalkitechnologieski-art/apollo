#!/usr/bin/env python3
"""Live smart enrichment & noise-quarantine runner for KALKI tenant DBs.

Safe, idempotent, zero-bloat runner intended to be executed on the VPS:
1. Non-destructively quarantines gaming/wallpaper/CJK junk rows inside
   ``osint_entities`` (``entity_role='suppressed'``, ``suppression_reason='noise_domain'``).
2. Enriches up to ``--limit`` high-potential unenriched business/GBP/directory/web
   entities using :func:`collectors.site_enricher.enrich_website` (direct VPS IP
   first = 0 MB proxy; mobile proxy retry ONLY on 403/429/503).
3. Verifies emails (disposable/junk/typo/MX), normalizes Indian mobiles
   (``+91[6-9]\\d{9}``), updates ``osint_entities`` + ``consumer_score``, and records
   ``osint_provenance`` rows with evidence URLs.
4. Prints a clear JSON summary including proxy MB used!
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

# Allow running from /opt/kalki directly.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.agentic_pivot import _JUNK_HOST_MARKERS, is_junk_url  # noqa: E402
from collectors.proxy_router import ProxyBudgetTracker  # noqa: E402
from collectors.site_enricher import enrich_website  # noqa: E402

_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_SKIP_ENRICH_HOSTS = (
    "news.google.com", "youtube.com", "youtu.be", "t.me/",
    "reddit.com", "quora.com", "facebook.com", "instagram.com",
    "linkedin.com", "x.com", "twitter.com",
)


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

    conn = pymysql.connect(
        host=os.environ.get("KALKI_MARIADB_HOST", "127.0.0.1"),
        port=int(os.environ.get("KALKI_MARIADB_PORT", "3306")),
        user=os.environ.get("KALKI_DB_USER", "root"),
        password=os.environ["KALKI_DB_ROOT_PASSWORD"],
        database=schema,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )
    # Fail fast on lock contention with sibling crons (global default is 50s,
    # which stalls a whole batch behind one hot row set): 3s + caller retries.
    with conn.cursor() as cur:
        cur.execute("SET SESSION innodb_lock_wait_timeout = 3")
    return conn


def quarantine_noise(conn: Any, *, dry_run: bool = False) -> int:
    """Suppress junk/gaming/wallpaper/CJK rows non-destructively."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, website
            FROM osint_entities
            WHERE entity_role = 'consumer'
            """
        )
        rows = cur.fetchall()

    bad_ids: list[str] = []
    for r in rows:
        site = str(r.get("website") or "")
        name = str(r.get("name") or "")
        if is_junk_url(site) or _CJK_RE.search(name):
            bad_ids.append(r["id"])

    if not bad_ids or dry_run:
        return len(bad_ids)

    chunk = 100
    with conn.cursor() as cur:
        for i in range(0, len(bad_ids), chunk):
            part = bad_ids[i : i + chunk]
            placeholders = ",".join(["%s"] * len(part))
            sql = f"""
                UPDATE osint_entities
                SET entity_role = 'suppressed',
                    suppression_reason = 'noise_domain',
                    consumer_score = 0
                WHERE id IN ({placeholders})
                """
            # Sibling crons (five-channel/registry) write the same rows;
            # lock-wait/deadlock is transient contention, not a failed batch.
            for attempt in range(4):
                try:
                    cur.execute(sql, part)
                    break
                except Exception as exc:
                    code = getattr(exc, "args", [None])[0]
                    if code not in (1205, 1213) or attempt == 3:
                        raise
                    time.sleep(2 ** attempt)
    return len(bad_ids)


def _should_crawl_site(url: str) -> bool:
    low = (url or "").lower()
    if not low.startswith(("http://", "https://")) or is_junk_url(low):
        return False
    # Exact-host matching (substring matching wrongly rejected legitimate
    # domains like phoenix.com via the "x.com" skip marker).
    host = urllib.parse.urlparse(low).hostname or ""
    for marker in _SKIP_ENRICH_HOSTS:
        bare = marker.rstrip("/")
        if host == bare or host.endswith("." + bare):
            return False
    return True


def _insert_provenance(
    cur: Any,
    *,
    org_id: str,
    entity_id: str,
    field_name: str,
    field_value: str,
    source_url: str,
    source_tier: str,
    confidence: float,
) -> None:
    # Support current tenant schema gracefully.
    value_hash = hashlib.sha256(field_value.encode("utf-8")).hexdigest()
    cur.execute(
        """
        INSERT IGNORE INTO osint_provenance
          (id, org_id, entity_id, field_name, value_hash, source_tier, source_url, confidence, collected_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(3))
        """,
        (str(uuid.uuid4()), org_id, entity_id, field_name, value_hash, source_tier, source_url[:500], confidence),
    )


def _record_funnel_facts(cur: Any, row: dict[str, Any], res: Any) -> None:
    """Write enrichment_jobs + osint_identifiers facts for one enriched entity.

    The console funnel counts these tables (enrichment_jobs.status='done',
    osint_identifiers.verified=1); without them enriched/verified read zero
    while entities visibly gain contacts. Verified semantics: an identifier
    is verified only when it came from the entity's own fetched page
    (site_enricher hygiene/MX-gated email, native wa.me links for WhatsApp).
    """
    org_id = row["org_id"]
    entity_id = row["id"]
    stage = 2 if res.contact_tier != "HANDLE_ONLY" else 1
    cur.execute(
        """
        INSERT INTO enrichment_jobs
            (id, org_id, entity_id, job_kind, status, tier, hop, attempt,
             started_at, finished_at, idempotency_key)
        VALUES (%s, %s, %s, 'enrich', 'done', 2, %s, 1, NOW(3), NOW(3), %s)
        ON DUPLICATE KEY UPDATE status = 'done', finished_at = NOW(3), hop = VALUES(hop)
        """,
        (str(uuid.uuid4()), org_id, entity_id, stage, f"smart-enrich:{entity_id}"),
    )
    platform = str(row.get("source_platform") or "web")

    def _ident(id_type: str, plat: str, value: str, verified: int) -> None:
        cur.execute(
            """
            INSERT INTO osint_identifiers
                (id, org_id, entity_id, id_type, platform, id_value, verified, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(3))
            ON DUPLICATE KEY UPDATE entity_id = VALUES(entity_id),
                verified = GREATEST(verified, VALUES(verified)), last_seen_at = NOW(3)
            """,
            (str(uuid.uuid4()), org_id, entity_id, id_type, plat, value, verified),
        )

    if res.best_email:
        _ident("email", platform, str(res.best_email), 1)
    if res.best_wa:
        wa_value = f"+{res.best_wa}"
        wa_verified = 1 if res.wa_native_links else 0
        _ident("phone", platform, wa_value, wa_verified)
        _ident("im_id", "whatsapp", wa_value, wa_verified)


def run_batch(
    *,
    schema: str,
    limit: int,
    workers: int,
    dry_run: bool,
    quarantine: bool,
    env_file: str,
) -> dict[str, object]:
    _load_env_file(env_file)
    conn = _connect_db(schema)
    quarantined = 0
    if quarantine:
        try:
            quarantined = quarantine_noise(conn, dry_run=dry_run)
        except Exception:
            quarantined = 0  # housekeeping must never abort enrichment

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, org_id, name, website, city, consumer_score, source_platform
            FROM osint_entities
            WHERE entity_role = 'consumer'
              AND enrichment_stage = 0
              AND website IS NOT NULL AND website <> ''
              AND source_platform IN ('gbp', 'other')
              AND website NOT LIKE '%%maps.google.com/%%'
              AND website NOT LIKE '%%google.com/maps%%'
            ORDER BY
              (website LIKE '%%.in/%%' OR website LIKE '%%.in' OR website LIKE '%%.co.in%%') DESC,
              (LOWER(name) REGEXP 'vastu|astro|jyotish|pandit|clinic|hospital|dental|builder|realty|property|jewel|saas|startup|tech|software|agency|founder|indore|bhopal|pune|mumbai|delhi|bangalore|bengaluru|jaipur|patna|kolkata|hyderabad|chennai|ahmedabad|surat|lucknow') DESC,
              (source_platform = 'gbp') DESC,
              last_seen_at DESC
            LIMIT %s
            """,
            (min(limit * 20, 2000),),
        )
        candidates = [r for r in cur.fetchall() if _should_crawl_site(str(r.get("website") or ""))][:limit]

    budget = ProxyBudgetTracker()
    aftership = os.environ.get("KALKI_EMAIL_VERIFIER_URL") or None
    stats = {
        "schema": schema,
        "quarantined_noise": quarantined,
        "candidates_selected": len(candidates),
        "enriched": 0,
        "dual_gold": 0,
        "single_ready": 0,
        "handle_only": 0,
        "proxy_retries": 0,
        "sample_wins": [],
    }

    def _work(row: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        return row, enrich_website(
            str(row["website"]),
            budget=budget,
            check_mx=True,
            aftership_url=aftership,
            follow_contact_links=True,
            timeout_s=7.0,
        )

    results = []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
        futs = [pool.submit(_work, r) for r in candidates]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                continue

    with conn.cursor() as cur:
        for row, res in results:
            stats["enriched"] = int(stats["enriched"]) + 1
            if res.proxy_used:
                stats["proxy_retries"] = int(stats["proxy_retries"]) + 1
            if res.contact_tier == "DUAL_GOLD":
                stats["dual_gold"] = int(stats["dual_gold"]) + 1
            elif res.contact_tier == "SINGLE_READY":
                stats["single_ready"] = int(stats["single_ready"]) + 1
            else:
                stats["handle_only"] = int(stats["handle_only"]) + 1

            new_score = max(int(row.get("consumer_score") or 0), 35)
            if res.best_email:
                new_score += 25
            if res.best_wa:
                new_score += 25
            if res.cities:
                new_score += 10
            new_score = min(100, new_score)

            if res.contact_tier in ("DUAL_GOLD", "SINGLE_READY") and len(stats["sample_wins"]) < 8:  # type: ignore[arg-type]
                stats["sample_wins"].append(  # type: ignore[attr-defined]
                    {
                        "name": str(row["name"])[:50],
                        "url": res.url[:60],
                        "tier": res.contact_tier,
                        "email": res.best_email,
                        "wa": res.best_wa,
                        "city": res.cities[0] if res.cities else row.get("city"),
                        "proxy_used": res.proxy_used,
                    }
                )

            if dry_run:
                continue

            cur.execute(
                """
                UPDATE osint_entities
                SET email = COALESCE(%s, email),
                    phone_e164 = COALESCE(%s, phone_e164),
                    whatsapp_e164 = COALESCE(%s, whatsapp_e164),
                    pin_code = COALESCE(%s, pin_code),
                    enrichment_stage = GREATEST(enrichment_stage, %s),
                    consumer_score = %s,
                    last_enriched_at = NOW(3)
                WHERE id = %s AND org_id = %s
                """,
                (
                    res.best_email,
                    f"+{res.best_wa}" if res.best_wa else None,
                    f"+{res.best_wa}" if res.best_wa else None,
                    res.pin_codes[0] if res.pin_codes else None,
                    2 if res.contact_tier != "HANDLE_ONLY" else 1,
                    new_score,
                    row["id"],
                    row["org_id"],
                ),
            )
            try:
                if res.best_email:
                    _insert_provenance(
                        cur,
                        org_id=row["org_id"],
                        entity_id=row["id"],
                        field_name="email",
                        field_value=res.best_email,
                        source_url=res.url,
                        source_tier="platform_primary",
                        confidence=0.90,
                    )
                if res.best_wa:
                    _insert_provenance(
                        cur,
                        org_id=row["org_id"],
                        entity_id=row["id"],
                        field_name="whatsapp_e164",
                        field_value=f"+{res.best_wa}",
                        source_url=res.url,
                        source_tier="platform_primary",
                        confidence=0.92 if res.wa_native_links else 0.85,
                    )
            except Exception:
                # Never abort batch on provenance column mismatch.
                pass
            try:
                _record_funnel_facts(cur, row, res)
            except Exception:
                # Funnel facts are best-effort; enrichment itself already landed.
                pass

    conn.close()
    stats["proxy_budget"] = budget.snapshot()
    stats["junk_markers_count"] = len(_JUNK_HOST_MARKERS)
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="KALKI Smart Enrichment & Noise Quarantine Runner")
    parser.add_argument("--schema", default="kalki_t_m30ke1f5")
    parser.add_argument("--limit", type=int, default=60)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-quarantine", action="store_true")
    parser.add_argument("--env-file", default="/opt/kalki/compose/.env")
    args = parser.parse_args()

    summary = run_batch(
        schema=args.schema,
        limit=args.limit,
        workers=args.workers,
        dry_run=args.dry_run,
        quarantine=not args.no_quarantine,
        env_file=args.env_file,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
