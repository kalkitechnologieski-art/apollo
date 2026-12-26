#!/usr/bin/env python3
"""Unified 5-Channel India Buyer Demand Harvester & 120-Scenario OSINT Enricher.

Covers the 5 highest-yield Indian demand pools on a strict low-RAM, proxy-frugal budget
(runs inside ``/opt/kalki-osint-venv``, zero browser binary, strictly public data):

1. **Reddit** (`platform='reddit'`, `signal_kind='reddit_ask'`)
   - Indian astrology, Vastu, real estate, and startup/tech subs.
   - Direct ``api.pullpush.io`` first (0 MB); polite fallback to ``KALKI_PROXY_OSINT_URL``
     tracked strictly inside a persistent ``100 MB/mo`` JSON ledger (~6 KB/call).
   - Anonymous handles get bounded ``socialscan`` + ``enola`` (407-site Go binary) pivots.

2. **Quora** (`platform='quora'`, `signal_kind='quora_question'`)
   - Google News India RSS (``site:quora.com ...``) — 0 MB proxy, paced rotation.
   - Vedic Astrology, Kundli, Vastu, Software/CRM/AI hiring asks.

3. **YouTube Comments** (`platform='youtube'`, `signal_kind='youtube_comment'`)
   - ``youtube-comment-downloader`` (0 MB proxy) on trending astrology predictions,
     Vastu home tours, gemstone consults, and AI agent tutorials in India.

4. **LinkedIn** (`platform='linkedin'`, `signal_kind='linkedin_demand'`)
   - Google News India RSS (``site:linkedin.com/posts ...``) — 0 MB proxy, paced rotation.
   - Real Indian founder/HR/agency demand & hiring posts (cleanly separated from SEO blog noise).

5. **Facebook Groups** (`platform='facebook'`, `signal_kind='fb_group_demand'`)
   - Google News India RSS (``site:facebook.com/groups ...``) — 0 MB proxy, paced rotation.
   - Tier-2/Tier-3 city real estate, homebuyer, interior, Vastu & astrology asks.

Every captured signal passes through:
- ``collectors.scenario_engine.evaluate_scenarios`` (120 scenarios; hard-kills noise,
  routes rival promoters to ``entity_role='competitor'``).
- 19,300-PIN + 727-district India Post SQLite geocoder (``pins.sqlite3``).
- Contact hygiene (``email_hygiene`` + ``phonenumbers`` Indian mobile carrier validation).
- Bounded OSINT pivots (``enola``, ``socialscan``, ``holehe``) + ``mega_dossier`` seed.
- Contactable-Only Map Gate: publishes ``signal_dot`` ONLY when verified Email and/or
  ``+91`` WhatsApp-ready mobile AND ``lat/lng`` are confirmed.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.agentic_pivot import is_junk_url  # noqa: E402
from collectors.email_hygiene import verify_email_hygiene  # noqa: E402
from collectors.scenario_engine import evaluate_scenarios  # noqa: E402
from scripts.live_publisher import LivePublisher  # noqa: E402

_UUID_NS = uuid.UUID("7f3b92e1-4c0a-4a51-9e12-55d8f01bc901")
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
_RSS_UA = "Mozilla/5.0 (compatible; KalkiFiveChannelRadar/1.0; +https://astradesk.kalki-intelligence.in)"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{2,120}\.[A-Za-z]{2,12}")
_WA_RE = re.compile(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=|\+?91[\s-]?)([6-9]\d{9})\b", re.I)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_PIN_RE = re.compile(r"\b([1-8]\d{5})\b")
_GENERIC_HANDLE_RE = re.compile(r"^(?:user|admin|test|info|guest|owner|india|astro|vastu|deleted|automoderator)\d*$", re.I)
_GENERIC_PRAISE_RE = re.compile(
    r"^(?:thanks?|thank you|nice|good|great|super|awesome|har har mahadev|radhe radhe|jai shri ram|om namah shivaya|amen|first|hello|hi)[\s!.\U00010000-\U0010ffff\u2600-\u27bf]*$",
    re.I,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

# Proxy hard ceilings for this collector (tiny slice of the 2.5 GB/mo DataImpulse pool).
_LANE_MONTHLY_CAPS_MB: dict[str, float] = {
    "reddit_fallback": 100.0,
    "searxng_fallback": 80.0,
}

# ── Channel Rotation Queues ──────────────────────────────────────────────────

_REDDIT_SUBS: tuple[tuple[str, str, int], ...] = (
    ("vedicastrology", "astrology", 82),
    ("Vastu", "vastu", 85),
    ("indianrealestate", "vastu", 74),
    ("astrology", "astrology", 72),
    ("startupsindia", "tech_saas", 76),
    ("developersIndia", "tech_saas", 70),
    ("AskIndia", "general", 60),
)

_GNEWS_ROTATION: tuple[tuple[str, str, str, str, str, int], ...] = (
    # (platform, signal_kind, signal_type, niche, query, base_score)
    (
        "quora",
        "quora_question",
        "comment",
        "astrology",
        'site:quora.com ("vedic astrology" OR kundli OR "marriage timing" OR "birth chart" OR manglik) india',
        76,
    ),
    (
        "facebook",
        "fb_group_demand",
        "comment",
        "vastu",
        'site:facebook.com/groups (vastu OR "interior designer" OR flat OR plot) (indore OR bhopal OR pune OR jaipur OR patna OR lucknow OR nagpur OR surat OR ahmedabad)',
        78,
    ),
    (
        "linkedin",
        "linkedin_demand",
        "hiring",
        "tech_saas",
        'site:linkedin.com/posts ("looking for" OR "need a" OR recommend OR hiring) (developer OR "ai agent" OR crm OR seo OR agency) india',
        80,
    ),
    (
        "quora",
        "quora_question",
        "comment",
        "vastu",
        'site:quora.com (vastu OR "vastu dosh" OR "north facing" OR "main door" OR "flat purchase") india',
        76,
    ),
    (
        "facebook",
        "fb_group_demand",
        "comment",
        "astrology",
        'site:facebook.com/groups ("looking for" OR suggest OR recommend OR need) (astrologer OR pandit OR kundli OR vastu) india',
        77,
    ),
    (
        "quora",
        "quora_question",
        "comment",
        "tech_saas",
        'site:quora.com ("hire developer" OR "best crm" OR "ai automation" OR "whatsapp bot" OR "software agency") india',
        74,
    ),
    (
        "linkedin",
        "linkedin_demand",
        "comment",
        "vastu",
        'site:linkedin.com/posts (vastu OR "real estate" OR "interior design" OR architect OR "new launch") (indore OR bhopal OR pune OR mumbai OR delhi OR bengaluru OR jaipur)',
        77,
    ),
)

_YT_QUERIES: tuple[tuple[str, str], ...] = (
    ("vedic astrology prediction 2026 marriage career", "astrology"),
    ("vastu home tour entrance kitchen dosh india", "vastu"),
    ("ai agent business automation whatsapp bot india", "tech_saas"),
    ("gemstone pukhraj neelam consultation india", "astrology"),
)


# ── Env, DB, Budget & Geocode Helpers ────────────────────────────────────────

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


class _MonthlyLedger:
    """Tiny persistent JSON ledger capping proxy bandwidth per lane per calendar month."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.month = datetime.now(timezone.utc).strftime("%Y-%m")
        self.used_bytes: dict[str, int] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("month") == self.month and isinstance(data.get("used_bytes"), dict):
                self.used_bytes = {str(k): int(v) for k, v in data["used_bytes"].items()}
        except Exception:
            self.used_bytes = {}

    def allowed(self, lane: str) -> bool:
        cap_mb = _LANE_MONTHLY_CAPS_MB.get(lane, 0.0)
        if cap_mb <= 0:
            return False
        return (self.used_bytes.get(lane, 0) / (1024 * 1024)) < cap_mb

    def record(self, lane: str, nbytes: int) -> None:
        self.used_bytes[lane] = self.used_bytes.get(lane, 0) + max(0, int(nbytes))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps({"month": self.month, "used_bytes": self.used_bytes}, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def summary_mb(self) -> dict[str, float]:
        return {k: round(v / (1024 * 1024), 4) for k, v in self.used_bytes.items()}


class _IndiaGeocoder:
    """Resolves 6-digit PINs (19,300 rows) and district/city names (727 centroids) via pins.sqlite3."""

    def __init__(self, db_path: str) -> None:
        self.conn: sqlite3.Connection | None = None
        self.districts: list[tuple[str, str, float, float]] = []
        p = Path(db_path)
        if not p.is_file():
            return
        try:
            self.conn = sqlite3.connect(str(p))
            rows = self.conn.execute("SELECT district, state, lat, lng FROM district_centroids").fetchall()
            # Sort longest first so multi-word districts match before shorter substrings.
            self.districts = sorted(
                [(str(d).strip(), str(s).strip(), float(la), float(lo)) for d, s, la, lo in rows if d],
                key=lambda x: len(x[0]),
                reverse=True,
            )
        except Exception:
            self.conn = None
            self.districts = []

        self._aliases: dict[str, tuple[str, str, float, float]] = {
            "bangalore": ("Bengaluru", "Karnataka", 12.9716, 77.5946),
            "bengaluru": ("Bengaluru", "Karnataka", 12.9716, 77.5946),
            "bombay": ("Mumbai", "Maharashtra", 18.9388, 72.8354),
            "gurugram": ("Gurugram", "Haryana", 28.4595, 77.0266),
            "gurgaon": ("Gurugram", "Haryana", 28.4595, 77.0266),
            "noida": ("Noida", "Uttar Pradesh", 28.5355, 77.3910),
            "new delhi": ("New Delhi", "Delhi", 28.6139, 77.2090),
            "delhi": ("Delhi", "Delhi", 28.6139, 77.2090),
            "calcutta": ("Kolkata", "West Bengal", 22.5726, 88.3639),
            "madras": ("Chennai", "Tamil Nadu", 13.0827, 80.2707),
            "vizag": ("Visakhapatnam", "Andhra Pradesh", 17.6868, 83.2185),
        }

    def resolve(self, text: str) -> tuple[str | None, str | None, str | None, float | None, float | None]:
        if not text:
            return None, None, None, None, None
        m = _PIN_RE.search(text)
        if m and self.conn is not None:
            row = self.conn.execute(
                "SELECT pin_code, district, state, lat, lng FROM pins WHERE pin_code = ?",
                (m.group(1),),
            ).fetchone()
            if row:
                return str(row[0]), str(row[1]), str(row[2]), float(row[3]), float(row[4])
        low = text.lower()
        for alias, (city, state, lat, lng) in self._aliases.items():
            if re.search(rf"\b{re.escape(alias)}\b", low):
                return None, city, state, lat, lng
        for dist, state, lat, lng in self.districts:
            if len(dist) >= 4 and re.search(rf"\b{re.escape(dist.lower())}\b", low):
                return None, dist, state, lat, lng
        return None, None, None, None, None

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass


def _validate_in_phone(raw: str | None) -> tuple[str | None, str | None]:
    """Return (e164, carrier) for valid Indian mobile/personal numbers; reject landlines/toll-free."""
    if not raw:
        return None, None
    try:
        import phonenumbers  # noqa: PLC0415
        from phonenumbers import carrier as pn_carrier  # noqa: PLC0415

        parsed = phonenumbers.parse(raw, "IN")
        if not phonenumbers.is_valid_number(parsed):
            return None, None
        num_type = phonenumbers.number_type(parsed)
        if num_type in (
            phonenumbers.PhoneNumberType.FIXED_LINE,
            phonenumbers.PhoneNumberType.TOLL_FREE,
            phonenumbers.PhoneNumberType.PREMIUM_RATE,
        ):
            return None, None
        e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        cname = pn_carrier.name_for_number(parsed, "en") or None
        return e164, cname
    except Exception:
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 10 and digits[0] in "6789":
            return "+91" + digits, None
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return "+" + digits, None
        return None, None


def _extract_contacts(text: str) -> tuple[str | None, bool | None, str | None, str | None, str | None]:
    """Return (email, dns_mx, wa_e164, carrier, website)."""
    email = None
    dns_mx: bool | None = None
    for m in _EMAIL_RE.finditer(text or ""):
        res = verify_email_hygiene(m.group(0), check_mx=True)
        if res.valid_syntax and not res.is_junk and not res.is_disposable and res.has_mx is not False:
            email = res.normalized
            dns_mx = res.has_mx
            break
    wa = None
    carrier = None
    wm = _WA_RE.search(text or "")
    if wm:
        wa, carrier = _validate_in_phone(wm.group(1))
    website = None
    for um in _URL_RE.finditer(text or ""):
        u = um.group(0).rstrip(".,;:")
        if not is_junk_url(u):
            website = u[:500]
            break
    return email, dns_mx, wa, carrier, website


def _http_get(url: str, *, headers: dict[str, str], timeout: float = 10.0, proxy_url: str | None = None) -> tuple[bytes, int]:
    req = urllib.request.Request(url, headers=headers)
    if proxy_url:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        with op.open(req, timeout=timeout) as resp:
            return resp.read(), int(resp.status)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), int(resp.status)


# ── Bounded OSINT Pivots ─────────────────────────────────────────────────────

def _run_enola_pivot(handle: str, timeout_s: float = 10.0) -> list[str]:
    clean = handle.lstrip("@").strip()
    if clean.lower().startswith("u/"):
        clean = clean[2:]
    if len(clean) < 7 or not re.fullmatch(r"[A-Za-z0-9._-]{7,40}", clean) or _GENERIC_HANDLE_RE.match(clean):
        return []
    bin_path = shutil.which("enola")
    if not bin_path:
        return []
    try:
        proc = subprocess.run((bin_path, clean), capture_output=True, text=True, timeout=timeout_s, check=False)
        urls: list[str] = []
        for line in (proc.stdout or "").splitlines():
            m = re.search(r"https?://\S+", line)
            if m and not is_junk_url(m.group(0)):
                urls.append(m.group(0).rstrip(".,;)"))
            if len(urls) >= 10:
                break
        return urls
    except (OSError, subprocess.SubprocessError):
        return []


def _run_socialscan(handle: str) -> list[str]:
    clean = handle.lstrip("@").strip()
    if clean.lower().startswith("u/"):
        clean = clean[2:]
    if len(clean) < 5 or _GENERIC_HANDLE_RE.match(clean):
        return []
    try:
        import asyncio  # noqa: PLC0415
        from socialscan.util import Platforms, execute_queries  # noqa: PLC0415

        async def _go() -> list[str]:
            platforms = [Platforms.GITHUB, Platforms.GITLAB, Platforms.TWITTER, Platforms.INSTAGRAM, Platforms.REDDIT]
            res = await execute_queries([clean], platforms)
            return [str(r.platform) for r in res if getattr(r, "success", False) and getattr(r, "available", True) is False]

        return asyncio.run(_go())
    except Exception:
        return []


def _run_holehe_count(email: str, timeout_s: float = 12.0) -> int:
    holehe_bin = shutil.which("holehe") or "/opt/kalki-osint-venv/bin/holehe"
    if not Path(holehe_bin).is_file():
        return 0
    try:
        proc = subprocess.run(
            (holehe_bin, "--only-used", "--no-color", "--no-clear", email),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return sum(1 for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("[+]"))
    except (OSError, subprocess.SubprocessError):
        return 0


# ── Channel 1: Reddit (direct first, tracked proxy fallback on 403/429) ─────

def harvest_reddit(ledger: _MonthlyLedger, *, max_subs: int = 2, max_posts: int = 18) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    out: list[dict[str, Any]] = []
    meta = {"mode": "direct", "errors": 0}
    proxy_url = os.environ.get("KALKI_PROXY_OSINT_URL") or None
    bucket = int(time.time() // 300)
    chosen = [_REDDIT_SUBS[(bucket + i) % len(_REDDIT_SUBS)] for i in range(min(max_subs, len(_REDDIT_SUBS)))]

    for sub, niche, base_score in chosen:
        if len(out) >= max_posts:
            break
        url = f"https://api.pullpush.io/reddit/search/submission/?subreddit={sub}&sort=desc&size=20"
        raw: bytes | None = None
        try:
            b, status = _http_get(url, headers={"User-Agent": _RSS_UA, "Accept": "application/json"}, timeout=8.0)
            if status == 200 and b.lstrip().startswith(b"{"):
                raw = b
        except Exception:
            raw = None

        if raw is None and proxy_url and ledger.allowed("reddit_fallback"):
            try:
                b, status = _http_get(
                    url,
                    headers={"User-Agent": _RSS_UA, "Accept": "application/json"},
                    timeout=14.0,
                    proxy_url=proxy_url,
                )
                ledger.record("reddit_fallback", len(b))
                if status == 200 and b.lstrip().startswith(b"{"):
                    raw = b
                    meta["mode"] = "proxy_fallback"
            except Exception:
                meta["errors"] += 1
                continue

        if raw is None:
            meta["errors"] += 1
            continue

        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            meta["errors"] += 1
            continue

        for item in data.get("data", []) or []:
            title = str(item.get("title") or "").strip()
            body = str(item.get("selftext") or "").strip()
            author = str(item.get("author") or "").strip()
            if not title or not author or author.lower() in ("[deleted]", "automoderator", "none"):
                continue
            combined = f"{title} {body}"
            if len(combined) < 24 or _CJK_RE.search(combined):
                continue
            if sub == "developersIndia" and not re.search(
                r"\b(hiring|freelance|agency|build.*(?:app|site|website|saas)|looking for.*(?:dev|designer|agency)|need.*(?:developer|website|crm|seo)|client|ai agent)\b",
                combined,
                re.I,
            ):
                continue
            permalink = str(item.get("permalink") or "")
            src_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else str(item.get("url") or url)
            out.append(
                {
                    "platform": "reddit",
                    "signal_kind": "reddit_ask",
                    "signal_type": "hiring" if re.search(r"\b(hiring|looking for.*developer|need.*agency)\b", combined, re.I) else "comment",
                    "niche": niche,
                    "name": author[:120],
                    "handle": author[:60],
                    "headline": title[:260],
                    "body": combined[:1800],
                    "source_url": src_url[:500],
                    "base_score": base_score,
                    "occurred_at": int(item.get("created_utc") or time.time()),
                }
            )
            if len(out) >= max_posts:
                break
    return out, meta


# ── Channels 2, 4, 5: Quora / LinkedIn / Facebook Groups (Google News India RSS) ──

def _clean_rss_title(title: str, platform: str) -> str:
    t = html.unescape(title or "").strip()
    suffix_map = {"quora": " - Quora", "linkedin": " - LinkedIn", "facebook": " - Facebook"}
    suf = suffix_map.get(platform)
    if suf and t.endswith(suf):
        t = t[: -len(suf)].strip()
    return re.sub(r"\s+", " ", t)


def _decode_gnews_url(rss_url: str, ledger: _MonthlyLedger) -> str | None:
    """Decode an opaque ``news.google.com/rss/articles/...`` URL to its real platform URL."""
    if "news.google.com/rss/articles/" not in (rss_url or ""):
        return None
    proxy_url = os.environ.get("KALKI_PROXY_OSINT_URL") or None
    if proxy_url and not ledger.allowed("searxng_fallback"):
        return None
    try:
        from googlenewsdecoder import gnewsdecoder  # noqa: PLC0415

        res = gnewsdecoder(rss_url, proxy=proxy_url, interval=0)
        if proxy_url:
            ledger.record("searxng_fallback", 3500)
        if isinstance(res, dict) and res.get("success") and res.get("decoded_url"):
            u = str(res["decoded_url"]).strip()
            if u.startswith(("http://", "https://")):
                return u[:500]
    except Exception:
        pass
    return None


def _extract_handle_from_decoded_url(url: str, platform: str) -> str:
    if not url:
        return ""
    if platform == "linkedin":
        m = re.search(r"linkedin\.com/posts/([A-Za-z0-9-]+)_", url)
        if m:
            return m.group(1)[:60]
    if platform == "quora":
        m = re.search(r"quora\.com/profile/([A-Za-z0-9-]+)", url)
        if m:
            return m.group(1)[:60]
    return ""


def harvest_gnews_social(ledger: _MonthlyLedger, *, max_items: int = 24, max_decode: int = 6) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch 1 rotated India RSS feed per run across Quora, LinkedIn Posts & Facebook Groups."""
    bucket = int(time.time() // 300)
    platform, signal_kind, signal_type, niche, query, base_score = _GNEWS_ROTATION[bucket % len(_GNEWS_ROTATION)]
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote_plus(query)}&hl=en-IN&gl=IN&ceid=IN:en"
    meta: dict[str, Any] = {"platform": platform, "signal_kind": signal_kind, "mode": "direct", "decoded": 0, "errors": 0}
    raw: bytes | None = None
    proxy_url = os.environ.get("KALKI_PROXY_OSINT_URL") or None

    try:
        b, status = _http_get(url, headers={"User-Agent": _RSS_UA, "Accept-Language": "en-IN,en;q=0.9"}, timeout=10.0)
        if status == 200 and b"<item>" in b:
            raw = b
    except urllib.error.HTTPError as exc:
        if exc.code != 429:
            meta["errors"] += 1
    except Exception:
        pass

    if raw is None and proxy_url and ledger.allowed("searxng_fallback"):
        try:
            b, status = _http_get(
                url,
                headers={"User-Agent": _RSS_UA, "Accept-Language": "en-IN,en;q=0.9"},
                timeout=14.0,
                proxy_url=proxy_url,
            )
            ledger.record("searxng_fallback", len(b))
            if status == 200 and b"<item>" in b:
                raw = b
                meta["mode"] = "proxy_fallback"
        except Exception:
            meta["errors"] += 1

    if raw is None:
        return [], meta

    try:
        root = ET.fromstring(raw.decode("utf-8", "replace"))
    except ET.ParseError:
        meta["errors"] += 1
        return [], meta

    out: list[dict[str, Any]] = []
    decode_left = max_decode
    for it in root.findall(".//item"):
        if len(out) >= max_items:
            break
        raw_title = it.findtext("title") or ""
        title = _clean_rss_title(raw_title, platform)
        link = (it.findtext("link") or "").strip()
        desc = html.unescape(re.sub(r"<[^>]+>", " ", it.findtext("description") or "")).strip()
        pub_raw = (it.findtext("pubDate") or "").strip()
        if not title or not link or len(title) < 20 or _CJK_RE.search(title):
            continue
        # Parse pubDate safely for occurred_at (fall back to now).
        occ_ts = int(time.time())
        if pub_raw:
            try:
                occ_ts = int(parsedate_to_datetime(pub_raw).timestamp())
            except Exception:
                pass
        # Keep only posts from the last 180 days on Quora evergreen Q&As, 45 days on LI/FB.
        max_age_s = 180 * 86400 if platform == "quora" else 45 * 86400
        if time.time() - occ_ts > max_age_s:
            continue
        decoded_handle = ""
        if decode_left > 0 and "news.google.com/rss/articles/" in link:
            decode_left -= 1
            decoded = _decode_gnews_url(link, ledger)
            if decoded:
                link = decoded
                decoded_handle = _extract_handle_from_decoded_url(decoded, platform)
                meta["decoded"] += 1
        combined = f"{title} {desc}".strip()
        sig_type = signal_type
        if re.search(r"\b(hiring|job|engineer|developer|opening|role)\b", title, re.I) and platform == "linkedin":
            sig_type = "hiring"
        out.append(
            {
                "platform": platform,
                "signal_kind": signal_kind,
                "signal_type": sig_type,
                "niche": niche,
                "name": title[:160],
                "handle": decoded_handle,
                "headline": title[:260],
                "body": combined[:1800],
                "source_url": link[:500],
                "base_score": base_score,
                "occurred_at": occ_ts,
            }
        )
    return out, meta


# ── Channel 3: YouTube Comments (0 MB proxy) ────────────────────────────────

def harvest_youtube_comments(*, max_comments: int = 18) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        from youtube_comment_downloader import SORT_BY_RECENT, YoutubeCommentDownloader  # noqa: PLC0415
    except ImportError:
        return out
    q, niche = _YT_QUERIES[int(time.time() // 300) % len(_YT_QUERIES)]
    u = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(q)
    try:
        b, _ = _http_get(u, headers={"User-Agent": _UA, "Accept-Language": "en-IN,en;q=0.9"}, timeout=10.0)
        page = b.decode("utf-8", "replace")
    except Exception:
        return out
    vids = list(dict.fromkeys(re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', page)))[:5]
    dl = YoutubeCommentDownloader()
    for vid in vids:
        if len(out) >= max_comments:
            break
        try:
            for c in dl.get_comments_from_url(f"https://www.youtube.com/watch?v={vid}", sort_by=SORT_BY_RECENT):
                txt = (c.get("text") or "").strip().replace("\n", " ")
                author = (c.get("author") or "").strip()
                if not author or len(txt) < 28 or _GENERIC_PRAISE_RE.match(txt) or _CJK_RE.search(txt):
                    continue
                cid = str(c.get("cid") or hashlib.sha256(f"{vid}:{author}:{txt}".encode()).hexdigest()[:16])
                out.append(
                    {
                        "platform": "youtube",
                        "signal_kind": "youtube_comment",
                        "signal_type": "comment",
                        "niche": niche,
                        "name": author[:120],
                        "handle": author.lstrip("@")[:60],
                        "headline": txt[:250],
                        "body": txt[:1800],
                        "source_url": f"https://www.youtube.com/watch?v={vid}&lc={cid}"[:500],
                        "base_score": 72,
                        "occurred_at": int(time.time()),
                    }
                )
                if len(out) >= max_comments:
                    break
        except Exception:
            continue
    return out


# ── Unified Storage + 120-Scenario Gate + OSINT Pivots + Map Publish ─────────

def process_and_store(
    conn: Any,
    *,
    org_id: str,
    signals: list[dict[str, Any]],
    geocoder: _IndiaGeocoder,
    pub: LivePublisher,
    max_pivots: int = 6,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "stored": 0,
        "rivals_routed": 0,
        "noise_dropped": 0,
        "dots_sent": 0,
        "enola_pivots": 0,
        "socialscan_hits": 0,
        "holehe_verified": 0,
        "by_platform": {},
    }
    pivots_left = max_pivots

    with conn.cursor() as cur:
        for sig in signals:
            raw_combined = f"{sig.get('headline','')} {sig.get('body','')}"
            combined = unicodedata.normalize("NFKC", raw_combined)
            email, dns_mx, wa, carrier, website = _extract_contacts(combined)
            verdict = evaluate_scenarios(
                combined,
                source_platform=sig["platform"],
                has_email=bool(email),
                has_wa=bool(wa),
            )
            role = verdict.entity_role
            if role == "suppressed":
                stats["noise_dropped"] += 1
                continue
            # Catch fancy-font FB/social self-promo ads (pricing flyers, Pt./pandit promos, vendor contact ads)
            if role == "consumer" and re.search(
                r"\b(2d\s+vastu\s+plan|3d\s+(?:interior|floor\s+plan|elevation)|₹\s*\d{3,5}\s*/?-|pt\.\s+[a-z]+|vasthu\s+designer|builder\s+contact|contact\s*[-:]\s*[6-9]\d{9}|our\s+services\s+include|book\s+your\s+(?:slot|consultation))\b",
                combined,
                re.I,
            ) and not re.search(r"\b(i need|looking for|can someone|please suggest|help me|pls help)\b", combined, re.I):
                role = "competitor"

            pin, city, state, lat, lng = geocoder.resolve(combined)
            score = max(int(sig.get("base_score") or 65), verdict.intent_score)
            if email:
                score = min(100, score + 8)
            if wa:
                score = min(100, score + 10)
            score = 0 if role == "competitor" else min(100, score)

            # Bounded OSINT pivots on high-intent consumer handles/emails (Reddit & YouTube).
            osint_notes: list[str] = []
            sc_hits: list[str] = []
            enola_urls: list[str] = []
            holehe_hits = 0
            handle = str(sig.get("handle") or "").strip()
            if role == "consumer" and pivots_left > 0 and sig["platform"] in ("reddit", "youtube") and handle:
                pivots_left -= 1
                enola_urls = _run_enola_pivot(handle, timeout_s=10.0)
                if enola_urls:
                    stats["enola_pivots"] += 1
                    osint_notes.append(f"enola:{len(enola_urls)}")
                    if not website:
                        website = enola_urls[0][:500]
                sc_hits = _run_socialscan(handle)
                if sc_hits:
                    stats["socialscan_hits"] += 1
                    osint_notes.append("socialscan:" + ",".join(sc_hits[:3]))

            if role == "consumer" and email and pivots_left > 0 and score >= 72:
                pivots_left -= 1
                holehe_hits = _run_holehe_count(email, timeout_s=12.0)
                if holehe_hits > 0:
                    stats["holehe_verified"] += 1
                    osint_notes.append(f"holehe:{holehe_hits}")

            entity_key = f"{sig['platform']}:{sig['signal_kind']}:{sig['source_url']}"
            entity_id = _det_uuid("entity", entity_key)
            signal_id = _det_uuid("signal", sig["source_url"])
            dedupe_hash = hashlib.sha256(entity_key.encode("utf-8")).hexdigest()
            occ_dt = datetime.fromtimestamp(int(sig.get("occurred_at") or time.time()), tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S.000"
            )
            notes = f"[{verdict.primary_scenario_id}] {verdict.primary_label} | {unicodedata.normalize('NFKC', sig['headline'])[:240]}"
            if osint_notes:
                notes += f" | [{' ; '.join(osint_notes)}]"

            urgency_out = "HOT" if verdict.urgency_tier == "HOT" else ("WARM" if verdict.urgency_tier in ("WARM", "GRAY_ZONE") else "COLD")
            custom_fields = json.dumps(
                {
                    "mega_dossier": {
                        "scenario_id": verdict.primary_scenario_id,
                        "scenario_label": verdict.primary_label,
                        "family": verdict.primary_family,
                        "urgency": urgency_out,
                        "recommended_channel": verdict.recommended_channel,
                        "dns": {"has_mx": dns_mx} if dns_mx is not None else {},
                        "holehe_hits": holehe_hits,
                        "carrier": carrier,
                        "socialscan_hits": sc_hits[:5],
                        "enola_urls": enola_urls[:5],
                        "identity_score": 45 if (email or wa) else (25 if sc_hits else 0),
                    }
                }
            )
            stage = 2 if (email or wa) else (1 if osint_notes else 0)

            cur.execute(
                """
                INSERT INTO osint_entities
                  (id, org_id, entity_role, name, email, phone_e164, whatsapp_e164, website,
                   city, state, pin_code, lat, lng, industry, source_platform,
                   consumer_score, enrichment_stage, notes, custom_fields, dedupe_hash, first_seen_at, last_seen_at)
                VALUES
                  (%s, %s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s, NOW(3), NOW(3))
                ON DUPLICATE KEY UPDATE
                  email = COALESCE(VALUES(email), email),
                  whatsapp_e164 = COALESCE(VALUES(whatsapp_e164), whatsapp_e164),
                  city = COALESCE(VALUES(city), city),
                  state = COALESCE(VALUES(state), state),
                  lat = COALESCE(VALUES(lat), lat),
                  lng = COALESCE(VALUES(lng), lng),
                  consumer_score = GREATEST(consumer_score, VALUES(consumer_score)),
                  enrichment_stage = GREATEST(enrichment_stage, VALUES(enrichment_stage)),
                  last_seen_at = NOW(3)
                """,
                (
                    entity_id, org_id, role, unicodedata.normalize("NFKC", sig["name"])[:180],
                    email, wa, wa, website,
                    city, state, pin, lat, lng, sig.get("niche", "demand")[:120], sig["platform"][:32],
                    score, stage, notes[:500], custom_fields, dedupe_hash,
                ),
            )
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
                    sig["signal_type"][:16], sig["source_url"][:500],
                    unicodedata.normalize("NFKC", sig["headline"])[:280],
                    combined[:4000], occ_dt, lat, lng, "district" if lat is not None else None,
                    70 if lat is not None else None,
                ),
            )
            if cur.rowcount == 1:
                if role == "competitor":
                    stats["rivals_routed"] += 1
                    continue
                stats["stored"] += 1
                stats["by_platform"][sig["platform"]] = stats["by_platform"].get(sig["platform"], 0) + 1
                pub.publish_new_consumer(
                    entity_id=entity_id,
                    name=sig["name"],
                    platform=sig["platform"],
                    pin_code=pin,
                    score=score,
                )
                # Strict Contactable-Only Map Gate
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
                        lat=float(lat),
                        lng=float(lng),
                        score=score,
                        signal_text=sig["headline"],
                        source_url=sig["source_url"],
                    ):
                        stats["dots_sent"] += 1
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="ASTRADESK 5-Channel India Buyer Demand Harvester")
    parser.add_argument("--schema", default="kalki_t_m30ke1f5")
    parser.add_argument("--org8", default="m30ke1f5")
    parser.add_argument("--org-id", default="0f000000-0000-4000-8000-0000000000a1")
    parser.add_argument("--env-file", default="/opt/kalki/compose/.env")
    parser.add_argument("--pins-db", default="/opt/kalki/geodata/pins.sqlite3")
    parser.add_argument("--ledger", default="/opt/kalki/data/five_channel_proxy_budget.json")
    parser.add_argument("--max-pivots", type=int, default=6)
    args = parser.parse_args()

    _load_env_file(args.env_file)
    if os.environ.get("KALKI_MARIADB_HOST") in (None, "", "mariadb"):
        os.environ["KALKI_MARIADB_HOST"] = "127.0.0.1"
    if not os.environ.get("KALKI_REDIS_URL"):
        os.environ["KALKI_REDIS_URL"] = "redis://127.0.0.1:6379/0"

    ledger = _MonthlyLedger(Path(args.ledger))
    geocoder = _IndiaGeocoder(args.pins_db)
    pub = LivePublisher(org8=args.org8)
    job_id = f"fivech-{int(time.time())}"
    pub.publish_job_update(job_id=job_id, kind="five_channel_demand", status="running", done=0, total=3)

    reddit, r_meta = harvest_reddit(ledger, max_subs=2, max_posts=18)
    pub.publish_job_update(job_id=job_id, kind="five_channel_demand", status="running", done=1, total=3)

    gnews, g_meta = harvest_gnews_social(ledger, max_items=24)
    yt = harvest_youtube_comments(max_comments=16)
    pub.publish_job_update(job_id=job_id, kind="five_channel_demand", status="running", done=2, total=3)

    conn = _connect_db(args.schema)
    try:
        st = process_and_store(
            conn,
            org_id=args.org_id,
            signals=reddit + gnews + yt,
            geocoder=geocoder,
            pub=pub,
            max_pivots=args.max_pivots,
        )
    finally:
        conn.close()
        geocoder.close()
    pub.publish_job_update(job_id=job_id, kind="five_channel_demand", status="done", done=3, total=3)

    print(
        json.dumps(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "fetched": {
                    "reddit": len(reddit),
                    "gnews_social": len(gnews),
                    "youtube": len(yt),
                },
                "reddit_meta": r_meta,
                "gnews_meta": g_meta,
                "result": st,
                "proxy_used_mb": ledger.summary_mb(),
                "redis_published": pub.published,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
