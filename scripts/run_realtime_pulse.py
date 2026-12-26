#!/usr/bin/env python3
"""Continuous 24/7 real-time consumer demand capture + micro-batch enrichment + live SSE map pulse.

Designed for 4 GB free RAM VPS stability (runs in an isolated <=192 MB container every 2 min):
1. Quarantines off-topic / dormant noise inside ``osint_entities`` (no ASMR/gaming/lyrics/news spam).
2. Polls LIVE high-intent consumer demand at 0 MB proxy:
   - PullPush Reddit JSON (real people asking for astrology, vastu, gemstones, SaaS, hiring, advice)
   - Public Telegram channels (``t.me/s/<channel>``)
   - Google News India real-time buyer/hiring RSS (strict intent filter)
3. Runs micro-batch direct-first website enrichment (0 MB proxy; mobile proxy retry ONLY on 403/429/503)
   prioritizing real Indian businesses & active demand rows with unenriched websites.
4. Publishes live ``signal_dot``, ``new_consumer``, and ``job_update`` frames to Redis ``k:<org8>:ev:*``
   so ``/map``, ``/leads``, ``/signals``, and Overview counters update in <1 second without refreshing.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.agentic_pivot import is_junk_url  # noqa: E402
from collectors.email_hygiene import verify_email_hygiene  # noqa: E402
from collectors.proxy_router import ProxyBudgetTracker  # noqa: E402
from collectors.site_enricher import enrich_website  # noqa: E402
from scripts.live_publisher import LivePublisher  # noqa: E402

_UUID_NS = uuid.UUID("a3f07c2e-5f44-4d8e-9b1c-8e2f6a91d402")
_UA = "Mozilla/5.0 (compatible; KalkiIntelPulse/2.0; +https://astradesk.kalki-intelligence.in)"

_INTENT_RE = re.compile(
    r"\b("
    r"astro\w*|jyotish\w*|vastu|vaastu|kundli|kundali|horoscope|tarot|numerolog\w*|"
    r"palmist\w*|gemstone\w*|rudraksha|rashi|zodiac|manglik|shani|rahu|ketu|"
    r"mahadasha|dasha|saturn|marriage timing|career reading|birth chart|muhurat|"
    r"puja|pooja|feng shui|pukhraj|neelam|panna|moonga|manik|"
    r"looking for|need help|pls help|please help|recommend|suggest|urgent|stuck|"
    r"hiring|we are hiring|job opening|developer|engineer|founder|saas|crm|"
    r"website developer|seo agency|digital marketing|app developer|freelancer|"
    r"clinic|interior designer|architect|real estate|builder|jewel\w*"
    r")\b",
    re.I,
)
_NOISE_RE = re.compile(
    r"\b(asmr|mouth sounds|full movie|watch hd|download movie|torrent|123movies|"
    r"filmyzilla|tamilrockers|genshin impact|minecraft|fortnite|lyrics|official video|"
    r"hip hop|rap song|car driving game|lidl|black week|amhara war|fifa|cricket live|"
    r"unspoken rules|box office|bollywood|trailer|teaser|ep \d+|season \d+|meme|"
    r"recipe|unboxing|makeup tutorial|workout|find your account)\b",
    re.I,
)
_RIVAL_PROMO_RE = re.compile(
    r"\b(dm for paid reading|call now|whatsapp now \+91|guaranteed solution|"
    r"vashikaran specialist|black magic removal|100% guarantee|book consultation at|"
    r"love problem solution baba|astrologer in [a-z]+ call)\b",
    re.I,
)
_ACTIVE_ASK_RE = re.compile(
    r"\b(help|please|pls|need|looking for|recommend|suggest|advice|when will|stuck|"
    r"problem|facing|issue|review|timing|reading|check my|chart|hiring|urgent|want)\b",
    re.I,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{2,120}\.[A-Za-z]{2,12}")
_WA_RE = re.compile(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=|\+?91[\s-]?)([6-9]\d{9})\b", re.I)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

_SKIP_ENRICH_HOSTS = (
    "news.google.com", "youtube.com", "youtu.be", "t.me/",
    "reddit.com", "quora.com", "facebook.com", "instagram.com",
    "linkedin.com", "x.com", "twitter.com", "pullpush.io",
)

# Live zero-proxy consumer demand feeds
_REDDIT_SUBS: tuple[tuple[str, str, int], ...] = (
    ("vedicastrology", "astrology", 82),
    ("astrology", "astrology", 72),
    ("Vastu", "vastu", 85),
    ("indianrealestate", "vastu", 70),
    ("developersIndia", "tech_saas", 68),
    ("startupsindia", "tech_saas", 75),
    ("AskIndia", "general", 60),
)
_TELEGRAM_CHANNELS: tuple[tuple[str, str, int], ...] = (
    ("vastu", "vastu", 80),
    ("indore", "local_in", 68),
    ("founders", "tech_saas", 76),
    ("yourstoryofficial", "tech_saas", 66),
    ("ProductManagement", "tech_saas", 64),
)
_CITY_FALLBACKS: dict[str, tuple[str, str, float, float]] = {
    "indore": ("452001", "Madhya Pradesh", 22.7196, 75.8577),
    "bhopal": ("462001", "Madhya Pradesh", 23.2599, 77.4126),
    "ujjain": ("456001", "Madhya Pradesh", 23.1765, 75.7885),
    "delhi": ("110001", "Delhi", 28.6139, 77.2090),
    "new delhi": ("110001", "Delhi", 28.6139, 77.2090),
    "mumbai": ("400001", "Maharashtra", 18.9388, 72.8354),
    "pune": ("411001", "Maharashtra", 18.5204, 73.8567),
    "nagpur": ("440001", "Maharashtra", 21.1458, 79.0882),
    "bengaluru": ("560001", "Karnataka", 12.9716, 77.5946),
    "bangalore": ("560001", "Karnataka", 12.9716, 77.5946),
    "hyderabad": ("500001", "Telangana", 17.3850, 78.4867),
    "chennai": ("600001", "Tamil Nadu", 13.0827, 80.2707),
    "kolkata": ("700001", "West Bengal", 22.5726, 88.3639),
    "jaipur": ("302001", "Rajasthan", 26.9124, 75.7873),
    "ahmedabad": ("380001", "Gujarat", 23.0225, 72.5714),
    "surat": ("395001", "Gujarat", 21.1702, 72.8311),
    "lucknow": ("226001", "Uttar Pradesh", 26.8467, 80.9462),
    "noida": ("201301", "Uttar Pradesh", 28.5355, 77.3910),
    "gurgaon": ("122001", "Haryana", 28.4595, 77.0266),
    "gurugram": ("122001", "Haryana", 28.4595, 77.0266),
    "patna": ("800001", "Bihar", 25.5941, 85.1376),
    "chandigarh": ("160001", "Chandigarh", 30.7333, 76.7794),
    "kochi": ("682001", "Kerala", 9.9312, 76.2673),
    "varanasi": ("221001", "Uttar Pradesh", 25.3176, 82.9739),
    "dehradun": ("248001", "Uttarakhand", 30.3165, 78.0322),
    "kanpur": ("208001", "Uttar Pradesh", 26.4499, 80.3319),
    "gwalior": ("474001", "Madhya Pradesh", 26.2183, 78.1828),
    "jabalpur": ("482001", "Madhya Pradesh", 23.1815, 79.9864),
    "raipur": ("492001", "Chhattisgarh", 21.2514, 81.6296),
    "ranchi": ("834001", "Jharkhand", 23.3441, 85.3096),
}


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


def _det_uuid(kind: str, key: str) -> str:
    return str(uuid.uuid5(_UUID_NS, f"{kind}:{key}"))


def _strip_tags(raw: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", raw or "")).strip()


def _extract_geo(text: str, pins_conn: sqlite3.Connection | None) -> tuple[str | None, str | None, str | None, float | None, float | None]:
    low = (text or "").lower()
    pin_m = re.search(r"\b([1-8]\d{5})\b", low)
    if pin_m and pins_conn is not None:
        row = pins_conn.execute(
            "SELECT pin_code, district, state, lat, lng FROM pins WHERE pin_code = ?",
            (pin_m.group(1),),
        ).fetchone()
        if row:
            return str(row[0]), str(row[1]), str(row[2]), float(row[3]), float(row[4])
    for city, (pin, state, lat, lng) in _CITY_FALLBACKS.items():
        if re.search(rf"\b{re.escape(city)}\b", low):
            return pin, city.title(), state, lat, lng
    return None, None, None, None, None


def _extract_contacts(text: str) -> tuple[str | None, str | None, str | None]:
    email = None
    for m in _EMAIL_RE.finditer(text or ""):
        cand = m.group(0).strip().lower()
        res = verify_email_hygiene(cand, check_mx=False)
        if not res.is_junk and not res.is_disposable and res.valid_syntax:
            email = cand
            break
    wa = None
    wm = _WA_RE.search(text or "")
    if wm:
        wa = f"+91{wm.group(1)}"
    website = None
    for um in _URL_RE.finditer(text or ""):
        u = um.group(0).rstrip(".,;:")
        if not is_junk_url(u) and not any(h in u.lower() for h in _SKIP_ENRICH_HOSTS):
            website = u[:500]
            break
    return email, wa, website


def _http_get_text(url: str, timeout: float = 8.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json,text/html,application/xml"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_pullpush_demand(max_subs: int = 3) -> list[dict[str, Any]]:
    """Fetch live Reddit buyer/help posts via PullPush (0 MB mobile proxy)."""
    out: list[dict[str, Any]] = []
    # Rotate across subreddits by 2-minute bucket so every sub stays fresh with low load.
    bucket = int(time.time() // 120)
    chosen = [_REDDIT_SUBS[(bucket + i) % len(_REDDIT_SUBS)] for i in range(min(max_subs, len(_REDDIT_SUBS)))]
    for sub, niche, base_score in chosen:
        url = f"https://api.pullpush.io/reddit/search/submission/?subreddit={sub}&sort=desc&size=20"
        try:
            data = json.loads(_http_get_text(url, timeout=9.0))
        except Exception:
            continue
        for item in data.get("data", []) or []:
            title = str(item.get("title") or "").strip()
            body = str(item.get("selftext") or "").strip()
            author = str(item.get("author") or "").strip()
            if not title or author in ("", "[deleted]", "AutoModerator"):
                continue
            combined = f"{title} {body}"
            if _NOISE_RE.search(combined) or _CJK_RE.search(combined):
                continue
            if _RIVAL_PROMO_RE.search(combined):
                continue
            if niche in ("general", "tech_saas") and not _INTENT_RE.search(combined):
                continue
            if sub == "developersIndia" and not re.search(
                r"\b(hiring|freelance|agency|build.*(?:app|site|website|saas)|looking for.*(?:dev|designer|agency)|need.*(?:developer|website|crm|seo)|client)\b",
                combined,
                re.I,
            ):
                continue
            permalink = str(item.get("permalink") or "")
            source_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else str(item.get("url") or url)
            score = base_score + (10 if _ACTIVE_ASK_RE.search(combined) else 0)
            out.append(
                {
                    "platform": "reddit",
                    "signal_kind": "reddit_ask",
                    "signal_type": "hiring" if re.search(r"\b(hiring|looking for.*developer|need.*agency)\b", combined, re.I) else "comment",
                    "niche": niche,
                    "name": author[:120] if not author.startswith("u/") else author[:120],
                    "headline": title[:260],
                    "body": combined[:1800],
                    "source_url": source_url[:500],
                    "score": min(98, score),
                    "occurred_at": int(item.get("created_utc") or time.time()),
                }
            )
    return out


def fetch_telegram_demand(max_channels: int = 3) -> list[dict[str, Any]]:
    """Fetch public Telegram channel posts via t.me/s/ preview (0 MB mobile proxy)."""
    out: list[dict[str, Any]] = []
    bucket = int(time.time() // 120)
    chosen = [_TELEGRAM_CHANNELS[(bucket + i) % len(_TELEGRAM_CHANNELS)] for i in range(min(max_channels, len(_TELEGRAM_CHANNELS)))]
    msg_re = re.compile(
        r'data-post="([^"]+)".*?tgme_widget_message_text[^>]*>(.*?)</div>',
        re.S,
    )
    for ch, niche, base_score in chosen:
        try:
            page = _http_get_text(f"https://t.me/s/{ch}", timeout=8.0)
        except Exception:
            continue
        for post_id, raw_html in msg_re.findall(page)[-10:]:
            text = _strip_tags(raw_html)
            if len(text) < 25 or _NOISE_RE.search(text) or _CJK_RE.search(text) or _RIVAL_PROMO_RE.search(text):
                continue
            if not _INTENT_RE.search(text):
                continue
            score = base_score + (10 if _ACTIVE_ASK_RE.search(text) else 0)
            out.append(
                {
                    "platform": "telegram",
                    "signal_kind": "telegram_demand",
                    "signal_type": "hiring" if re.search(r"\b(hiring|job|opening|developer|engineer)\b", text, re.I) else "comment",
                    "niche": niche,
                    "name": f"TG {ch} #{post_id.split('/')[-1]}"[:120],
                    "headline": text[:240],
                    "body": text[:1600],
                    "source_url": f"https://t.me/{post_id}"[:500],
                    "score": min(98, score),
                    "occurred_at": int(time.time()),
                }
            )
    return out


def fetch_gnews_intent() -> list[dict[str, Any]]:
    """Targeted India buyer/expansion/hiring news signals (0 MB proxy, strict filter)."""
    queries = (
        ("hiring software engineer Indore OR Bangalore OR Pune", "tech_saas"),
        ("vastu residential OR commercial project India", "vastu"),
    )
    out: list[dict[str, Any]] = []
    q, niche = queries[int(time.time() // 120) % len(queries)]
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote_plus(q)}&hl=en-IN&gl=IN&ceid=IN:en"
    try:
        xml_text = _http_get_text(url, timeout=8.0)
        root = ET.fromstring(xml_text)
    except Exception:
        return out
    for item in root.findall(".//item")[:8]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link or _NOISE_RE.search(title) or _CJK_RE.search(title):
            continue
        if not _INTENT_RE.search(title):
            continue
        out.append(
            {
                "platform": "other",
                "signal_kind": "buyer_intent_rss",
                "signal_type": "hiring" if "hiring" in title.lower() else "comment",
                "niche": niche,
                "name": title[:160],
                "headline": title[:260],
                "body": title[:800],
                "source_url": link[:500],
                "score": 66 if "hiring" in title.lower() else 58,
                "occurred_at": int(time.time()),
            }
        )
    return out


def quarantine_stale_noise(conn: Any, *, max_scan: int = 2000) -> int:
    """Quick bounded scan quarantining remaining ASMR/gaming/lyrics/off-topic non-GBP rows."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, website, source_platform
            FROM osint_entities
            WHERE entity_role = 'consumer'
              AND source_platform != 'gbp'
              AND enrichment_stage = 0
            ORDER BY last_seen_at DESC
            LIMIT %s
            """,
            (max_scan,),
        )
        rows = cur.fetchall()
    bad_ids: list[str] = []
    for r in rows:
        name = str(r.get("name") or "")
        site = str(r.get("website") or "")
        if _NOISE_RE.search(name) or _CJK_RE.search(name) or is_junk_url(site) or not _INTENT_RE.search(name):
            # Keep rows that already have a real non-junk website pointing to a business domain.
            if site and not is_junk_url(site) and not any(h in site.lower() for h in _SKIP_ENRICH_HOSTS):
                continue
            bad_ids.append(r["id"])
    if not bad_ids:
        return 0
    with conn.cursor() as cur:
        for i in range(0, len(bad_ids), 250):
            part = bad_ids[i : i + 250]
            ph = ",".join(["%s"] * len(part))
            cur.execute(
                f"""
                UPDATE osint_entities
                SET entity_role = 'suppressed',
                    suppression_reason = 'offtopic_non_consumer',
                    consumer_score = 0
                WHERE id IN ({ph})
                """,
                part,
            )
    return len(bad_ids)


def store_live_signals(
    conn: Any,
    *,
    org_id: str,
    signals: list[dict[str, Any]],
    pins_conn: sqlite3.Connection | None,
    pub: LivePublisher,
) -> tuple[int, int]:
    """Upsert active consumer signals and immediately publish live SSE events."""
    inserted = 0
    dots_sent = 0
    with conn.cursor() as cur:
        for sig in signals:
            email, wa, website = _extract_contacts(sig["body"])
            pin, city, state, lat, lng = _extract_geo(sig["body"], pins_conn)
            entity_key = f"{sig['platform']}:{sig['name']}:{sig['source_url']}"
            entity_id = _det_uuid("entity", entity_key)
            signal_id = _det_uuid("signal", sig["source_url"])
            dedupe_hash = hashlib.sha256(entity_key.encode("utf-8")).hexdigest()
            score = int(sig["score"])
            if email:
                score = min(100, score + 10)
            if wa:
                score = min(100, score + 12)
            occ_dt = datetime.fromtimestamp(int(sig["occurred_at"]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")

            cur.execute(
                """
                INSERT INTO osint_entities
                  (id, org_id, entity_role, name, email, phone_e164, whatsapp_e164, website,
                   city, state, pin_code, lat, lng, industry, source_platform,
                   consumer_score, enrichment_stage, notes, dedupe_hash, first_seen_at, last_seen_at)
                VALUES
                  (%s, %s, 'consumer', %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, NOW(3), NOW(3))
                ON DUPLICATE KEY UPDATE
                  email = COALESCE(VALUES(email), email),
                  whatsapp_e164 = COALESCE(VALUES(whatsapp_e164), whatsapp_e164),
                  consumer_score = GREATEST(consumer_score, VALUES(consumer_score)),
                  last_seen_at = NOW(3)
                """,
                (
                    entity_id, org_id, sig["name"][:180], email, wa, wa, website,
                    city, state, pin, lat, lng, sig["niche"][:120], sig["platform"][:32],
                    score, 1 if (email or wa) else 0, sig["headline"][:500], dedupe_hash,
                ),
            )
            is_new = cur.rowcount == 1
            cur.execute(
                """
                INSERT IGNORE INTO osint_signals
                  (id, org_id, entity_id, platform, signal_kind, signal_type, source_url,
                   headline, body, occurred_at, collected_at, lat, lng, geo_level, geo_confidence)
                VALUES
                  (%s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, NOW(3), %s, %s, %s, %s)
                """,
                (
                    signal_id, org_id, entity_id, sig["platform"][:32], sig["signal_kind"][:48],
                    sig["signal_type"][:16], sig["source_url"][:500], sig["headline"][:280],
                    sig["body"][:4000], occ_dt, lat, lng,
                    "pin" if pin else None, 75 if pin else None,
                ),
            )
            if is_new or cur.rowcount == 1:
                inserted += 1
                pub.publish_new_consumer(
                    entity_id=entity_id,
                    name=sig["name"],
                    platform=sig["platform"],
                    pin_code=pin,
                    score=score,
                )
                if (email or wa) and lat is not None and lng is not None:
                    if pub.publish_signal_dot(
                        signal_id=signal_id,
                        entity_id=entity_id,
                        signal_type=sig["signal_type"],
                        platform=sig["platform"],
                        signal_kind=sig["signal_kind"],
                        name=sig["name"],
                        email=email,
                        phone=wa,
                        pin_code=pin,
                        lat=lat,
                        lng=lng,
                        score=score,
                        signal_text=sig["headline"],
                        source_url=sig["source_url"],
                    ):
                        dots_sent += 1
    return inserted, dots_sent


def run_micro_enrich(
    conn: Any,
    *,
    limit: int,
    workers: int,
    pub: LivePublisher,
    pins_conn: sqlite3.Connection | None,
    job_id: str,
) -> dict[str, Any]:
    """Enrich top unenriched consumers and stream newly contactable leads straight to /map."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.id, e.org_id, e.name, e.website, e.city, e.pin_code, e.lat, e.lng,
                   e.email, e.whatsapp_e164, e.phone_e164, e.consumer_score, e.source_platform
            FROM osint_entities e
            WHERE e.entity_role = 'consumer'
              AND e.enrichment_stage = 0
              AND e.website IS NOT NULL AND e.website <> ''
              AND e.website NOT LIKE '%%maps.google.com/%%'
              AND e.website NOT LIKE '%%google.com/maps%%'
              AND e.website NOT LIKE '%%youtube.com%%'
              AND e.website NOT LIKE '%%youtu.be%%'
              AND e.website NOT LIKE '%%reddit.com%%'
              AND e.website NOT LIKE '%%news.google.com%%'
              AND e.website NOT LIKE '%%t.me/%%'
              AND e.website NOT LIKE '%%facebook.com%%'
              AND e.website NOT LIKE '%%instagram.com%%'
              AND e.website NOT LIKE '%%linkedin.com%%'
              AND e.website NOT LIKE '%%x.com/%%'
              AND e.website NOT LIKE '%%twitter.com%%'
            ORDER BY
              (e.source_platform = 'gbp') DESC,
              (e.website LIKE '%%.in/%%' OR e.website LIKE '%%.in' OR e.website LIKE '%%.co.in%%') DESC,
              e.consumer_score DESC,
              e.last_seen_at DESC
            LIMIT %s
            """,
            (limit * 4,),
        )
        candidates = [
            r for r in cur.fetchall()
            if r.get("website") and not is_junk_url(str(r["website"]))
            and not any(h in str(r["website"]).lower() for h in _SKIP_ENRICH_HOSTS)
        ][:limit]

    budget = ProxyBudgetTracker()
    aftership = os.environ.get("KALKI_EMAIL_VERIFIER_URL") or None
    out: dict[str, Any] = {
        "candidates": len(candidates),
        "enriched": 0,
        "dual_gold": 0,
        "single_ready": 0,
        "dots_published": 0,
        "proxy_retries": 0,
    }
    if not candidates:
        return out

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
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 6))) as pool:
        futs = [pool.submit(_work, r) for r in candidates]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                continue

    with conn.cursor() as cur:
        for idx, (row, res) in enumerate(results, start=1):
            out["enriched"] += 1
            if res.proxy_used:
                out["proxy_retries"] += 1

            # Double-check email hygiene before storing or blinking.
            clean_email = None
            if res.best_email:
                eh = verify_email_hygiene(res.best_email, check_mx=False)
                if eh.valid_syntax and not eh.is_junk and not eh.is_disposable:
                    clean_email = eh.normalized
            final_email = clean_email or row.get("email")
            final_wa = (f"+{res.best_wa}" if res.best_wa else None) or row.get("whatsapp_e164") or row.get("phone_e164")
            pin = (res.pin_codes[0] if res.pin_codes else None) or row.get("pin_code")
            lat, lng = row.get("lat"), row.get("lng")
            if (lat is None or lng is None) and pin and pins_conn is not None:
                p_row = pins_conn.execute("SELECT lat, lng FROM pins WHERE pin_code = ?", (pin,)).fetchone()
                if p_row:
                    lat, lng = float(p_row[0]), float(p_row[1])

            if final_email and final_wa:
                out["dual_gold"] += 1
                stage = 2
            elif final_email or final_wa:
                out["single_ready"] += 1
                stage = 2
            else:
                stage = 1

            score = max(int(row.get("consumer_score") or 0), 35)
            if final_email:
                score = max(score, 65) + (15 if final_wa else 0)
            if final_wa:
                score = max(score, 65)
            score = min(100, score)

            cur.execute(
                """
                UPDATE osint_entities
                SET email = COALESCE(%s, email),
                    phone_e164 = COALESCE(%s, phone_e164),
                    whatsapp_e164 = COALESCE(%s, whatsapp_e164),
                    pin_code = COALESCE(%s, pin_code),
                    lat = COALESCE(%s, lat),
                    lng = COALESCE(%s, lng),
                    enrichment_stage = GREATEST(enrichment_stage, %s),
                    consumer_score = %s,
                    last_enriched_at = NOW(3)
                WHERE id = %s AND org_id = %s
                """,
                (clean_email, final_wa, final_wa, pin, lat, lng, stage, score, row["id"], row["org_id"]),
            )
            if final_email or final_wa:
                # Ensure a linked signal exists so /map/signals snapshot picks up this newly enriched lead too.
                cur.execute(
                    "SELECT id, signal_type, platform, signal_kind, headline, source_url FROM osint_signals WHERE entity_id = %s LIMIT 1",
                    (row["id"],),
                )
                sig = cur.fetchone()
                sig_id = str(sig["id"]) if sig else _det_uuid("enrich_sig", str(row["id"]))
                if not sig:
                    cur.execute(
                        """
                        INSERT IGNORE INTO osint_signals
                          (id, org_id, entity_id, platform, signal_kind, signal_type, source_url,
                           headline, body, occurred_at, collected_at, lat, lng)
                        VALUES (%s, %s, %s, %s, 'enriched_consumer', 'comment', %s, %s, %s, NOW(3), NOW(3), %s, %s)
                        """,
                        (
                            sig_id, row["org_id"], row["id"], str(row.get("source_platform") or "gbp")[:32],
                            str(row["website"])[:500], str(row["name"])[:240], str(row["name"])[:500], lat, lng,
                        ),
                    )
                if pub.publish_signal_dot(
                    signal_id=sig_id,
                    entity_id=str(row["id"]),
                    signal_type=str((sig or {}).get("signal_type") or "comment"),
                    platform=str((sig or {}).get("platform") or row.get("source_platform") or "gbp"),
                    signal_kind=str((sig or {}).get("signal_kind") or "enriched_consumer"),
                    name=str(row["name"]),
                    email=final_email,
                    phone=final_wa,
                    pin_code=str(pin) if pin else None,
                    lat=float(lat) if lat is not None else None,
                    lng=float(lng) if lng is not None else None,
                    score=score,
                    signal_text=str((sig or {}).get("headline") or row["name"]),
                    source_url=str((sig or {}).get("source_url") or row["website"]),
                ):
                    out["dots_published"] += 1
                pub.publish_new_consumer(
                    entity_id=str(row["id"]),
                    name=str(row["name"]),
                    platform=str(row.get("source_platform") or "gbp"),
                    pin_code=str(pin) if pin else None,
                    score=score,
                )
            if idx % 5 == 0 or idx == len(results):
                pub.publish_job_update(job_id=job_id, kind="realtime_enrich", status="running" if idx < len(results) else "done", done=idx, total=len(results))

    out["proxy_budget"] = budget.snapshot()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Continuous Real-Time Consumer Signal & Enrichment Pulse")
    parser.add_argument("--schema", default="kalki_t_m30ke1f5")
    parser.add_argument("--org8", default="m30ke1f5")
    parser.add_argument("--org-id", default="0f000000-0000-4000-8000-0000000000a1")
    parser.add_argument("--enrich-limit", type=int, default=20)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--env-file", default="/opt/kalki/compose/.env")
    parser.add_argument("--pins-db", default="/opt/kalki/geodata/pins.sqlite3")
    parser.add_argument("--skip-quarantine", action="store_true")
    args = parser.parse_args()

    _load_env_file(args.env_file)
    pub = LivePublisher(org8=args.org8)
    job_id = f"pulse-{int(time.time())}"
    pub.publish_job_update(job_id=job_id, kind="realtime_pulse", status="running", done=0, total=3)

    conn = _connect_db(args.schema)
    pins_conn = sqlite3.connect(args.pins_db) if Path(args.pins_db).is_file() else None
    try:
        quarantined = 0 if args.skip_quarantine else quarantine_stale_noise(conn, max_scan=1500)
        pub.publish_job_update(job_id=job_id, kind="realtime_pulse", status="running", done=1, total=3)

        live_signals = fetch_pullpush_demand(max_subs=3) + fetch_telegram_demand(max_channels=3) + fetch_gnews_intent()
        sig_inserted, sig_dots = store_live_signals(conn, org_id=args.org_id, signals=live_signals, pins_conn=pins_conn, pub=pub)
        pub.publish_job_update(job_id=job_id, kind="realtime_pulse", status="running", done=2, total=3)

        enrich_stats = run_micro_enrich(
            conn,
            limit=args.enrich_limit,
            workers=args.workers,
            pub=pub,
            pins_conn=pins_conn,
            job_id=job_id,
        )
        pub.publish_job_update(job_id=job_id, kind="realtime_pulse", status="done", done=3, total=3)

        summary = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "schema": args.schema,
            "quarantined_noise": quarantined,
            "live_signals_fetched": len(live_signals),
            "live_signals_stored": sig_inserted,
            "live_signal_dots_sent": sig_dots,
            "enrich": enrich_stats,
            "redis_published": pub.published,
        }
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        if pins_conn is not None:
            pins_conn.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
