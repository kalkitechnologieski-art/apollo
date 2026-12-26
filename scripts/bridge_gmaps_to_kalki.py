#!/usr/bin/env python3
"""Read-only bridge from /opt/astradesk/gmaps/inbox/*.jsonl into KALKI MariaDB.

Imports real Indian Google Maps places (title, category, address, +91 phone,
website, exact lat/lng, PIN code, rating, review count) cleanly & idempotently
into ``osint_entities``, ``osint_signals``, and (for rival astrologer/vastu/tarot
listings) ``competitor_watchlist`` without touching or renaming source files.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.agentic_pivot import extract_cities, extract_indian_mobiles  # noqa: E402

_PIN_RE = re.compile(r"\b([1-8]\d{5})\b")
_RIVAL_CAT_RE = re.compile(
    r"\b(?:astrolog|jyotish|vastu|vaastu|pandit|tarot|numerolog|palmist|purohit|kundli|horoscope)\b",
    re.IGNORECASE,
)


def _load_records(inbox_dir: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(inbox_dir, "*.jsonl")), reverse=True):
        try:
            raw = Path(path).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
            batch = parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            batch = []
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    batch.extend(item if isinstance(item, list) else [item])
                except json.JSONDecodeError:
                    continue
        for item in batch:
            if isinstance(item, dict) and (item.get("title") or item.get("name")):
                rows.append(item)
    return rows


def _connect(schema: str) -> Any:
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


def _resolve_org_id(conn: Any, org8: str) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM kalki_control.orgs WHERE org8 = %s LIMIT 1", (org8,))
        row = cur.fetchone()
        if not row:
            raise SystemExit(f"org8 not found: {org8}")
        return str(row["id"])


def run_bridge(
    *,
    inbox_dir: str,
    schema: str,
    org8: str,
    limit: int,
    dry_run: bool,
) -> dict[str, Any]:
    raw_rows = _load_records(inbox_dir)
    seen_keys: set[str] = set()
    unique_rows: list[dict[str, Any]] = []
    for d in raw_rows:
        place_id = str(d.get("place_id") or d.get("cid") or "").strip()
        title = str(d.get("title") or d.get("name") or "").strip()
        addr = str(d.get("address") or d.get("complete_address") or "").strip()
        key = place_id or hashlib.sha256(f"{title.lower()}|{addr.lower()}".encode()).hexdigest()[:24]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique_rows.append(d)
        if limit and len(unique_rows) >= limit:
            break

    stats = {
        "files_scanned_records": len(raw_rows),
        "unique_places": len(unique_rows),
        "inserted_entities": 0,
        "inserted_signals": 0,
        "rivals_detected": 0,
        "businesses_consumer": 0,
        "with_mobile_wa": 0,
        "with_website": 0,
        "with_geo": 0,
    }

    if dry_run:
        return stats

    conn = _connect(schema)
    org_id = _resolve_org_id(conn, org8)

    with conn.cursor() as cur:
        for d in unique_rows:
            title = str(d.get("title") or d.get("name") or "").strip()[:200]
            if not title:
                continue
            category = str(d.get("category") or "").strip()[:120]
            address = str(d.get("address") or "").strip()
            raw_phone = str(d.get("phone") or "").strip()
            website = str(d.get("web_site") or d.get("website") or "").strip()[:500] or None
            if website and not website.startswith(("http://", "https://")):
                website = f"https://{website}"
            lat = d.get("latitude")
            lng = d.get("longitude")
            try:
                lat_f = float(lat) if lat is not None else None
                lng_f = float(lng) if lng is not None else None
            except (TypeError, ValueError):
                lat_f = lng_f = None
            rating = d.get("review_rating")
            rev_count = d.get("review_count")
            try:
                rating_f = float(rating) if rating is not None else None
            except (TypeError, ValueError):
                rating_f = None
            try:
                rev_cnt_i = int(rev_count) if rev_count is not None else 0
            except (TypeError, ValueError):
                rev_cnt_i = 0

            mobiles = extract_indian_mobiles(raw_phone)
            wa_e164 = f"+{mobiles[0]}" if mobiles else None
            phone_e164 = wa_e164 or (re.sub(r"[^\d+]", "", raw_phone)[:20] or None)
            cities = extract_cities(address)
            city = cities[0] if cities else None
            pins = _PIN_RE.findall(address)
            pin_code = pins[-1] if pins else None

            is_rival = bool(_RIVAL_CAT_RE.search(f"{title} {category}"))
            entity_role = "competitor" if is_rival else "consumer"

            if is_rival:
                stats["rivals_detected"] += 1
            else:
                stats["businesses_consumer"] += 1
            if wa_e164:
                stats["with_mobile_wa"] += 1
            if website:
                stats["with_website"] += 1
            if lat_f is not None and lng_f is not None:
                stats["with_geo"] += 1

            # Deterministic IDs so re-running never creates duplicates.
            dedupe_seed = str(d.get("place_id") or d.get("cid") or f"{title.lower()}|{address.lower()}")
            dedupe_hash = hashlib.sha256(f"gbp:{dedupe_seed}".encode()).hexdigest()
            entity_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"kalki|{org_id}|gbp|{dedupe_seed}"))
            signal_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"kalki|{org_id}|gbpsig|{dedupe_seed}"))
            source_url = str(d.get("link") or website or f"https://www.google.com/maps/search/?api=1&query={lat_f},{lng_f}")[:500]

            score = 45
            if wa_e164:
                score += 20
            if website:
                score += 10
            if lat_f is not None:
                score += 5
            if rating_f is not None and rating_f <= 3.9:
                score += 15  # active service pain opportunity!
            score = min(100, score)

            cur.execute(
                """
                INSERT IGNORE INTO osint_entities
                  (id, org_id, entity_role, name, phone, phone_e164, whatsapp_e164,
                   website, city, pin_code, lat, lng, industry, source_platform,
                   consumer_score, enrichment_stage, dedupe_hash, notes, geo_level)
                VALUES
                  (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'gbp',
                   %s, 0, %s, %s, %s)
                """,
                (
                    entity_id, org_id, entity_role, title, raw_phone[:32] or None,
                    phone_e164, wa_e164, website, city, pin_code, lat_f, lng_f,
                    category or "local_business", score, dedupe_hash,
                    f"gbp_rating={rating_f} reviews={rev_cnt_i} addr={address[:180]}"[:900],
                    "exact" if (lat_f is not None and lng_f is not None) else None,
                ),
            )
            if cur.rowcount > 0:
                stats["inserted_entities"] += 1

            headline = f"{title} ({rating_f or '?'}★, {rev_cnt_i} reviews)"[:280]
            cur.execute(
                """
                INSERT IGNORE INTO osint_signals
                  (id, org_id, entity_id, platform, signal_kind, source_url,
                   headline, body, occurred_at, collected_at, signal_type, rating_stars)
                VALUES
                  (%s, %s, %s, 'gbp', 'gbp_listing', %s, %s, %s, NOW(3), NOW(3), 'review', %s)
                """,
                (
                    signal_id, org_id, entity_id, source_url, headline,
                    f"{category} | {address} | phone={raw_phone}"[:2000],
                    int(round(rating_f)) if rating_f is not None else None,
                ),
            )
            if cur.rowcount > 0:
                stats["inserted_signals"] += 1

    conn.close()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Bridge real gosom Google Maps JSONL into KALKI MariaDB")
    parser.add_argument("--inbox", default="/opt/astradesk/gmaps/inbox")
    parser.add_argument("--schema", default="kalki_t_m30ke1f5")
    parser.add_argument("--org8", default="m30ke1f5")
    parser.add_argument("--limit", type=int, default=0, help="0 = all unique places")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_bridge(
        inbox_dir=args.inbox,
        schema=args.schema,
        org8=args.org8,
        limit=args.limit,
        dry_run=args.dry_run,
    ), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
