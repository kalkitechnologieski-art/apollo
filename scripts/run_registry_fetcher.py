#!/usr/bin/env python3
"""Smart-capped real-time RERA + New Company/Domain Launch Fetcher.

Populates ``rera_projects``, ``company_launches``, and ``registry_fetch_caps`` inside
the tenant MariaDB schema, upgrades high-ticket buyers (Real Estate, Builders,
Interior Designers, Architects, Jewellers) into ``osint_entities`` (``consumer``),
and routes newly launched rival Astrology/Vastu/Occult companies into ``competitor``
for Watchlist monitoring — never polluting buyer outreach.

Smart Capping:
  - Enforces per-source hourly & daily caps persisted in ``registry_fetch_caps``.
  - Direct VPS IP first (0 MB mobile proxy); strictly public zero-CAPTCHA sources.
  - Uses our upgraded 19,300+ India Post PIN SQLite DB for 0-ms geocoding.
  - Publishes live ``signal_dot``, ``new_consumer``, and ``job_update`` events to Redis.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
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

_UUID_NS = uuid.UUID("9f32b44e-1b21-4f88-90c4-5d2e7a81c309")
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
_SSL_CTX = ssl._create_unverified_context()

_SOURCE_CAPS: dict[str, tuple[int, int]] = {
    # (hourly_cap, daily_cap)
    "maharera_live": (30, 200),
    "rera_news_rss": (25, 160),
    "overpass_re_interior": (40, 280),
    "company_launch_rss": (30, 200),
    "certstream_live": (40, 300),
}

_OVERPASS_CITIES: tuple[tuple[str, str, str, float, float, float, float], ...] = (
    ("Indore", "Madhya Pradesh", "452001", 22.62, 75.76, 22.80, 75.96),
    ("Bhopal", "Madhya Pradesh", "462001", 23.16, 77.32, 23.33, 77.52),
    ("Pune", "Maharashtra", "411001", 18.45, 73.76, 18.61, 73.96),
    ("Jaipur", "Rajasthan", "302001", 26.80, 75.70, 26.98, 75.88),
    ("Delhi", "Delhi", "110001", 28.50, 77.08, 28.74, 77.32),
    ("Mumbai", "Maharashtra", "400001", 18.90, 72.78, 19.22, 72.96),
    ("Bengaluru", "Karnataka", "560001", 12.85, 77.48, 13.08, 77.72),
    ("Hyderabad", "Telangana", "500001", 17.28, 78.34, 17.52, 78.60),
    ("Ahmedabad", "Gujarat", "380001", 22.92, 72.46, 23.14, 72.68),
    ("Surat", "Gujarat", "395001", 21.08, 72.72, 21.26, 72.92),
    ("Lucknow", "Uttar Pradesh", "226001", 26.76, 80.84, 26.94, 81.04),
    ("Patna", "Bihar", "800001", 25.54, 85.04, 25.66, 85.24),
)

_CT_DOMAIN_RE = re.compile(
    r"(?:astro|jyotish|vastu|vaastu|tarot|numerolog|kundli|palmist|occult|reiki|chakras|"
    r"realty|realtor|builders|estates?|infra|infratech|developers|housing|township|"
    r"interiors?|interior-?design|architects?|archstudio|decor|jewels?|jewellers|gemstones?|rudraksha)",
    re.I,
)
_OCCULT_RE = re.compile(r"\b(astro\w*|jyotish\w*|vastu|vaastu|tarot|numerolog\w*|kundli|palmist\w*|occult|reiki|vashikaran|pandit|spiritual)\b", re.I)
_INTERIOR_RE = re.compile(r"\b(interior\w*|decor|furnishing|modular kitchen|fitout)\b", re.I)
_ARCH_RE = re.compile(r"\b(architect\w*|archstudio|urban design)\b", re.I)
_RE_RE = re.compile(r"\b(rera|realty|realtor|real estate|builder\w*|developer\w*|estate\w*|infra\w*|housing|township|residenc\w*|plaza|tower\w*|homes)\b", re.I)
_JEWEL_RE = re.compile(r"\b(jewel\w*|gem\w*|diamond\w*|rudraksha|ratna)\b", re.I)

_IN_STATES: dict[str, str] = {
    "madhya pradesh": "MP", "indore": "MP", "bhopal": "MP", "ujjain": "MP", "gwalior": "MP",
    "maharashtra": "MH", "mumbai": "MH", "pune": "MH", "thane": "MH", "nagpur": "MH",
    "uttar pradesh": "UP", "noida": "UP", "lucknow": "UP", "kanpur": "UP", "ghaziabad": "UP",
    "karnataka": "KA", "bengaluru": "KA", "bangalore": "KA", "mysuru": "KA",
    "rajasthan": "RJ", "jaipur": "RJ", "udaipur": "RJ", "jodhpur": "RJ",
    "gujarat": "GJ", "ahmedabad": "GJ", "surat": "GJ", "vadodara": "GJ",
    "haryana": "HR", "gurugram": "HR", "gurgaon": "HR", "faridabad": "HR",
    "delhi": "DL", "new delhi": "DL", "telangana": "TS", "hyderabad": "TS",
    "tamil nadu": "TN", "chennai": "TN", "bihar": "BR", "patna": "BR", "west bengal": "WB", "kolkata": "WB",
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


def _classify_vertical(text: str) -> tuple[str, str]:
    """Return ``(vertical, entity_role)``; occult rivals become ``competitor``, buyers ``consumer``."""
    low = (text or "").lower()
    if _OCCULT_RE.search(low):
        if "vastu" in low or "vaastu" in low:
            return "vastu", "competitor"
        if "astro" in low or "jyotish" in low or "kundli" in low:
            return "astrology", "competitor"
        return "occult", "competitor"
    if _INTERIOR_RE.search(low):
        return "interior_design", "consumer"
    if _ARCH_RE.search(low):
        return "architecture", "consumer"
    if _JEWEL_RE.search(low):
        return "jewellery", "consumer"
    if _RE_RE.search(low):
        return "real_estate", "consumer"
    return "builder", "consumer"


def _validate_in_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        import phonenumbers  # noqa: PLC0415

        parsed = phonenumbers.parse(raw, "IN")
        if not phonenumbers.is_valid_number(parsed):
            return None
        if phonenumbers.number_type(parsed) in (
            phonenumbers.PhoneNumberType.FIXED_LINE,
            phonenumbers.PhoneNumberType.TOLL_FREE,
            phonenumbers.PhoneNumberType.PREMIUM_RATE,
        ):
            return None
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except Exception:
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 10 and digits[0] in "6789":
            return "+91" + digits
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return "+" + digits
        return None


def _geocode_text(text: str, pins_conn: sqlite3.Connection | None) -> tuple[str | None, str | None, str | None, float | None, float | None]:
    if pins_conn is None:
        return None, None, None, None, None
    low = (text or "").lower()
    pin_m = re.search(r"\b([1-8]\d{5})\b", low)
    if pin_m:
        row = pins_conn.execute(
            "SELECT pin_code, district, state, lat, lng FROM pins WHERE pin_code = ?",
            (pin_m.group(1),),
        ).fetchone()
        if row:
            return str(row[0]), str(row[1]), str(row[2]), float(row[3]), float(row[4])
    for place in sorted(_IN_STATES.keys(), key=len, reverse=True):
        if len(place) < 4:
            continue
        if re.search(rf"\b{re.escape(place)}\b", low):
            drow = pins_conn.execute(
                "SELECT district, state, lat, lng FROM district_centroids WHERE LOWER(district) = ? LIMIT 1",
                (place,),
            ).fetchone()
            if drow:
                prow = pins_conn.execute(
                    "SELECT pin_code FROM pins WHERE LOWER(district) = ? LIMIT 1",
                    (place,),
                ).fetchone()
                return (str(prow[0]) if prow else None), str(drow[0]), str(drow[1]), float(drow[2]), float(drow[3])
    return None, None, None, None, None


def _remaining_cap(conn: Any, source_name: str) -> tuple[int, str | None]:
    hourly_cap, daily_cap = _SOURCE_CAPS.get(source_name, (30, 200))
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    hour = now.strftime("%Y-%m-%d %H")
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM registry_fetch_caps WHERE source_name = %s", (source_name,))
        row = cur.fetchone()
        if not row:
            cur.execute(
                """
                INSERT INTO registry_fetch_caps (source_name, window_day, window_hour, daily_cap, hourly_cap, cursor_value)
                VALUES (%s, %s, %s, %s, %s, '1')
                """,
                (source_name, day, hour, daily_cap, hourly_cap),
            )
            return hourly_cap, "1"
        ft = int(row["fetched_today"]) if row["window_day"] == day else 0
        fh = int(row["fetched_hour"]) if row["window_hour"] == hour else 0
        cur.execute(
            """
            UPDATE registry_fetch_caps
            SET window_day = %s, window_hour = %s, fetched_today = %s, fetched_hour = %s,
                daily_cap = %s, hourly_cap = %s
            WHERE source_name = %s
            """,
            (day, hour, ft, fh, daily_cap, hourly_cap, source_name),
        )
        return max(0, min(hourly_cap - fh, daily_cap - ft)), row.get("cursor_value")


def _record_cap(conn: Any, source_name: str, added: int, *, cursor_value: str | None = None, status: str = "ok", error: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE registry_fetch_caps
            SET fetched_today = fetched_today + %s,
                fetched_hour = fetched_hour + %s,
                cursor_value = COALESCE(%s, cursor_value),
                last_status = %s,
                last_error = %s
            WHERE source_name = %s
            """,
            (max(0, added), max(0, added), cursor_value, status[:24], (error or "")[:240] or None, source_name),
        )


def _strip_tags(raw: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw or ""))).strip()


def fetch_maharera(limit: int, cursor_value: str | None) -> tuple[list[dict[str, Any]], str]:
    """Fetch public MahaRERA registered project cards (no CAPTCHA, 0 MB proxy)."""
    page = int(cursor_value) if (cursor_value and cursor_value.isdigit()) else 1
    if page > 25:
        page = 1
    url = f"https://maharera.maharashtra.gov.in/projects-search-result?project_type=0&project_state=27&page={page}"
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    body = urllib.request.urlopen(req, timeout=14, context=_SSL_CTX).read().decode("utf-8", "replace")
    rows: list[dict[str, Any]] = []
    # Split cleanly around each MahaRERA registration number (e.g. P51700000002).
    chunks = re.split(r'(?=\bP\d{11}\b)', body)
    seen: set[str] = set()
    for ch in chunks[1:]:
        m_reg = re.match(r"(P\d{11})\b", ch)
        if not m_reg:
            continue
        reg = m_reg.group(1)
        if reg in seen:
            continue
        seen.add(reg)
        text = _strip_tags(ch[:2500])
        # Extract project title & promoter safely from card text.
        after = text[len(reg):].strip(" -|:#")
        parts = [p.strip() for p in re.split(r"\s+(?:Promoter|District|State|Pincode|Last Modified|View Details)\b", after) if p.strip()]
        project_name = (parts[0][:200] if parts else f"MahaRERA Project {reg}").strip()
        m_prom = re.search(r"Promoter(?:\s+Name)?\s*:?\s*([A-Za-z0-9&.,'() -]{3,140})", text, re.I)
        promoter = m_prom.group(1).strip() if m_prom else None
        m_dist = re.search(r"District\s*:?\s*([A-Za-z ]{3,60})", text, re.I)
        district = m_dist.group(1).strip().title() if m_dist else None
        m_pin = re.search(r"\b([4]\d{5})\b", text)
        rows.append(
            {
                "state_code": "MH",
                "reg_no": reg,
                "project_name": project_name or f"MahaRERA {reg}",
                "promoter_name": promoter,
                "project_type": "residential",
                "district": district,
                "state": "Maharashtra",
                "pin_code": m_pin.group(1) if m_pin else None,
                "source_name": "maharera_live",
                "source_url": url,
                "raw_text": text[:600],
            }
        )
        if len(rows) >= limit:
            break
    return rows, str(page + 1)


def fetch_rera_news_rss(limit: int) -> list[dict[str, Any]]:
    """Multi-state RERA new project launches (MP, KA, UP, RJ, GJ, HR, MH) via RSS (0 MB proxy)."""
    queries = (
        "MP-RERA OR MahaRERA OR UP-RERA new project registered launch",
        "RERA approved residential OR commercial project Indore OR Bhopal OR Pune OR Jaipur OR Bengaluru OR Noida",
    )
    q = queries[int(time.time() // 600) % len(queries)]
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote_plus(q)}&hl=en-IN&gl=IN&ceid=IN:en"
    xml_text = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": _UA}), timeout=10).read().decode("utf-8", "replace")
    root = ET.fromstring(xml_text)
    rows: list[dict[str, Any]] = []
    for item in root.findall(".//item")[:limit]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        low = title.lower()
        st_code = "IN"
        for k, code in _IN_STATES.items():
            if k in low:
                st_code = code
                break
        m_reg = re.search(r"\b(P\d{11}|UPRERAPRJ\d+|P-[A-Z]{3}-\d{2}-\d{3,5}|RAJ/P/\d{4}/\d+|PRM/KA/RERA/[^\s,;]+)\b", title, re.I)
        reg = m_reg.group(1).upper() if m_reg else "RSS-" + hashlib.sha256(link.encode()).hexdigest()[:12].upper()
        rows.append(
            {
                "state_code": st_code,
                "reg_no": reg[:120],
                "project_name": title[:220],
                "promoter_name": None,
                "project_type": "commercial" if "commercial" in low else "residential",
                "district": None,
                "state": None,
                "pin_code": None,
                "source_name": "rera_news_rss",
                "source_url": link[:500],
                "raw_text": title[:500],
            }
        )
    return rows


def fetch_overpass_re_interior(limit: int, cursor_value: str | None) -> tuple[list[dict[str, Any]], str]:
    """Fetch Real Estate, Interior Designers, Architects, Builders & Jewellers via OSM Overpass."""
    idx = int(cursor_value) if (cursor_value and cursor_value.isdigit()) else 0
    city, state, pin, s, w, n, e = _OVERPASS_CITIES[idx % len(_OVERPASS_CITIES)]
    q = (
        f'[out:json][timeout:14];('
        f'node["office"~"estate_agent|architect|interior_design|property_management"]({s},{w},{n},{e});'
        f'way["office"~"estate_agent|architect|interior_design|property_management"]({s},{w},{n},{e});'
        f'node["shop"~"interior_decoration|jewelry|furniture"]({s},{w},{n},{e});'
        f');out center {limit};'
    )
    req = urllib.request.Request(
        "https://overpass-api.de/api/interpreter",
        data=urllib.parse.urlencode({"data": q}).encode("utf-8"),
        headers={"User-Agent": "KalkiIntelRegistry/2.0"},
    )
    data = json.loads(urllib.request.urlopen(req, timeout=16).read().decode("utf-8", "replace"))
    out: list[dict[str, Any]] = []
    for el in data.get("elements", []) or []:
        tags = el.get("tags") or {}
        name = str(tags.get("name") or "").strip()
        if not name:
            continue
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lng = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lng is None:
            continue
        tag_desc = f"{name} {tags.get('office','')} {tags.get('shop','')} {tags.get('description','')}"
        vertical, role = _classify_vertical(tag_desc)
        if tags.get("office") == "estate_agent":
            vertical, role = "real_estate", "consumer"
        elif tags.get("office") == "architect":
            vertical, role = "architecture", "consumer"
        elif tags.get("office") == "interior_design" or tags.get("shop") == "interior_decoration":
            vertical, role = "interior_design", "consumer"
        elif tags.get("shop") == "jewelry":
            vertical, role = "jewellery", "consumer"
        website = str(tags.get("website") or tags.get("contact:website") or "").strip() or None
        if website and not website.startswith(("http://", "https://")):
            website = "https://" + website
        domain = None
        if website:
            try:
                domain = urllib.parse.urlparse(website).netloc.lower().removeprefix("www.") or None
            except Exception:
                domain = None
        phone = _validate_in_phone(str(tags.get("phone") or tags.get("contact:phone") or ""))
        email = str(tags.get("email") or tags.get("contact:email") or "").strip().lower() or None
        if email:
            eh = verify_email_hygiene(email, check_mx=False)
            email = eh.normalized if eh.valid_syntax and not eh.is_junk and not eh.is_disposable else None
        postcode = str(tags.get("addr:postcode") or "").strip()
        final_pin = postcode if (len(postcode) == 6 and postcode.isdigit()) else pin
        uid = f"{el.get('type','node')}/{el.get('id')}"
        out.append(
            {
                "source_name": "overpass_re_interior",
                "unique_key": uid,
                "vertical": vertical,
                "entity_role": role,
                "company_name": name[:220],
                "domain": domain,
                "cin_or_reg": None,
                "city": city,
                "state": state,
                "pin_code": final_pin,
                "lat": float(lat),
                "lng": float(lng),
                "website": website if website and not is_junk_url(website) else None,
                "email": email,
                "phone_e164": phone,
                "whatsapp_e164": phone,
                "source_url": f"https://www.openstreetmap.org/{uid}",
            }
        )
        if len(out) >= limit:
            break
    return out, str((idx + 1) % len(_OVERPASS_CITIES))


def fetch_company_launch_rss(limit: int) -> list[dict[str, Any]]:
    """Newly launched / incorporated Indian companies across Occult, Real Estate, Interior & Arch."""
    queries = (
        '("new company" OR "incorporated" OR "launches" OR "opens studio" OR "LLP" OR "Pvt Ltd") (astrology OR vastu OR numerology OR tarot) India',
        '("launches" OR "opens" OR "incorporated" OR "LLP" OR "Pvt Ltd") ("interior design" OR "architecture studio" OR "real estate developer" OR "builders") India',
    )
    q = queries[int(time.time() // 600) % len(queries)]
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote_plus(q)}&hl=en-IN&gl=IN&ceid=IN:en"
    xml_text = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": _UA}), timeout=10).read().decode("utf-8", "replace")
    root = ET.fromstring(xml_text)
    out: list[dict[str, Any]] = []
    for item in root.findall(".//item")[:limit]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        vertical, role = _classify_vertical(title)
        ukey = hashlib.sha256(link.encode("utf-8")).hexdigest()[:24]
        out.append(
            {
                "source_name": "company_launch_rss",
                "unique_key": ukey,
                "vertical": vertical,
                "entity_role": role,
                "company_name": title[:220],
                "domain": None,
                "cin_or_reg": None,
                "city": None,
                "state": None,
                "pin_code": None,
                "lat": None,
                "lng": None,
                "website": None,
                "email": None,
                "phone_e164": None,
                "whatsapp_e164": None,
                "source_url": link[:500],
            }
        )
    return out


def fetch_certstream_domains(limit: int, listen_s: float = 15.0) -> list[dict[str, Any]]:
    """Bounded live SSL CT stream listener catching brand-new Occult/Realty/Interior domains."""
    try:
        import websocket  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError:
        return []
    found: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + listen_s
    ws = None
    try:
        ws = websocket.create_connection("wss://certstream.calidog.io/", timeout=6, sslopt={"cert_reqs": ssl.CERT_NONE})
        while time.monotonic() < deadline and len(found) < limit:
            raw = ws.recv()
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("message_type") != "certificate_update":
                continue
            domains = ((msg.get("data") or {}).get("leaf_cert") or {}).get("all_domains") or []
            for dom in domains:
                d = str(dom).lower().strip().lstrip("*.")
                if not d or d in found or not d.endswith((".in", ".co.in", ".com")):
                    continue
                if not _CT_DOMAIN_RE.search(d):
                    continue
                # Prioritize .in / .co.in, or strong Indian/vertical keywords on .com
                if d.endswith(".com") and not re.search(r"(india|jyotish|vastu|vaastu|kundli|astro|realty|builders|interiors)", d):
                    continue
                vertical, role = _classify_vertical(d.replace("-", " ").replace(".", " "))
                found[d] = {
                    "source_name": "certstream_live",
                    "unique_key": d,
                    "vertical": vertical,
                    "entity_role": role,
                    "company_name": d.split(".")[0].replace("-", " ").title()[:200],
                    "domain": d[:255],
                    "cin_or_reg": None,
                    "city": None,
                    "state": None,
                    "pin_code": None,
                    "lat": None,
                    "lng": None,
                    "website": f"https://{d}",
                    "email": None,
                    "phone_e164": None,
                    "whatsapp_e164": None,
                    "source_url": f"https://{d}",
                }
                if len(found) >= limit:
                    break
    except Exception:
        pass
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
    return list(found.values())


def persist_rera(
    conn: Any,
    *,
    org_id: str,
    rows: list[dict[str, Any]],
    pins_conn: sqlite3.Connection | None,
    pub: LivePublisher,
) -> tuple[int, int]:
    inserted = 0
    dots = 0
    with conn.cursor() as cur:
        for r in rows:
            pin, dist, state, lat, lng = _geocode_text(
                f"{r.get('pin_code') or ''} {r.get('district') or ''} {r.get('state') or ''} {r.get('raw_text') or ''}",
                pins_conn,
            )
            pin = r.get("pin_code") or pin
            dist = r.get("district") or dist
            state = r.get("state") or state
            rid = _det_uuid("rera", f"{r['state_code']}:{r['reg_no']}")
            eid = _det_uuid("rera_ent", f"{r['state_code']}:{r['reg_no']}")
            sid = _det_uuid("rera_sig", f"{r['state_code']}:{r['reg_no']}")
            cur.execute(
                """
                INSERT INTO rera_projects
                  (id, org_id, state_code, reg_no, project_name, promoter_name, project_type, status,
                   city, district, state, pin_code, lat, lng, source_name, source_url, entity_id, raw_meta)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'registered',
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  last_seen_at = NOW(3),
                  project_name = VALUES(project_name)
                """,
                (
                    rid, org_id, r["state_code"][:16], r["reg_no"][:120], r["project_name"][:240],
                    r.get("promoter_name"), r.get("project_type"), dist, dist, state, pin, lat, lng,
                    r["source_name"][:48], r["source_url"][:500], eid, json.dumps({"raw": r.get("raw_text", "")[:400]}),
                ),
            )
            is_new = cur.rowcount == 1
            if is_new:
                inserted += 1
            # Promote RERA project/promoter into osint_entities as high-ticket consumer (Vastu + Tech/CRM).
            ent_name = (r.get("promoter_name") or r["project_name"])[:180]
            headline = f"RERA [{r['state_code']}] {r['reg_no']}: {r['project_name']}"[:260]
            dedupe = hashlib.sha256(f"rera:{r['state_code']}:{r['reg_no']}".encode()).hexdigest()
            cur.execute(
                """
                INSERT IGNORE INTO osint_entities
                  (id, org_id, entity_role, name, company, city, state, pin_code, lat, lng,
                   industry, source_platform, consumer_score, enrichment_stage, notes, dedupe_hash)
                VALUES (%s, %s, 'consumer', %s, %s, %s, %s, %s, %s, %s,
                        'real_estate_rera', 'other', 88, 0, %s, %s)
                """,
                (eid, org_id, ent_name, r.get("promoter_name"), dist, state, pin, lat, lng, headline, dedupe),
            )
            cur.execute(
                """
                INSERT IGNORE INTO osint_signals
                  (id, org_id, entity_id, platform, signal_kind, signal_type, source_url,
                   headline, body, occurred_at, collected_at, lat, lng, geo_level, geo_confidence)
                VALUES (%s, %s, %s, 'other', 'rera_project', 'review', %s, %s, %s, NOW(3), NOW(3), %s, %s, %s, %s)
                """,
                (sid, org_id, eid, r["source_url"][:500], headline, r.get("raw_text", headline)[:1500], lat, lng, "pin" if pin else None, 80 if pin else None),
            )
            if is_new:
                pub.publish_new_consumer(entity_id=eid, name=ent_name, platform="rera", pin_code=pin, score=88)
    return inserted, dots


def persist_company_launches(
    conn: Any,
    *,
    org_id: str,
    rows: list[dict[str, Any]],
    pins_conn: sqlite3.Connection | None,
    pub: LivePublisher,
    enrich_limit: int = 8,
) -> dict[str, int]:
    stats = {"inserted": 0, "enriched": 0, "dots_sent": 0, "rivals_tracked": 0, "buyers_added": 0}
    budget = ProxyBudgetTracker()
    enriched_left = enrich_limit
    with conn.cursor() as cur:
        for r in rows:
            email, phone, wa = r.get("email"), r.get("phone_e164"), r.get("whatsapp_e164")
            pin, city, state, lat, lng = r.get("pin_code"), r.get("city"), r.get("state"), r.get("lat"), r.get("lng")
            if lat is None or lng is None:
                p2, c2, s2, la2, lo2 = _geocode_text(f"{pin or ''} {city or ''} {state or ''} {r['company_name']}", pins_conn)
                pin, city, state, lat, lng = pin or p2, city or c2, state or s2, la2, lo2

            # Direct-first website enrichment on new company launches (0 MB proxy first).
            enr_status = "done" if (email or wa) else "pending"
            if enriched_left > 0 and r.get("website") and not (email and wa):
                enriched_left -= 1
                try:
                    eres = enrich_website(str(r["website"]), budget=budget, check_mx=True, follow_contact_links=True, timeout_s=6.0)
                    stats["enriched"] += 1
                    if eres.best_email:
                        eh = verify_email_hygiene(eres.best_email, check_mx=False)
                        if eh.valid_syntax and not eh.is_junk and not eh.is_disposable:
                            email = eh.normalized
                    if eres.best_wa:
                        wa = f"+{eres.best_wa}"
                        phone = phone or wa
                    if eres.pin_codes and not pin:
                        pin = eres.pin_codes[0]
                    enr_status = "enriched" if (email or wa) else "checked_none"
                except Exception:
                    enr_status = "retry"

            lid = _det_uuid("launch", f"{r['source_name']}:{r['unique_key']}")
            eid = _det_uuid("launch_ent", f"{r['source_name']}:{r['unique_key']}")
            sid = _det_uuid("launch_sig", f"{r['source_name']}:{r['unique_key']}")
            cur.execute(
                """
                INSERT INTO company_launches
                  (id, org_id, source_name, unique_key, vertical, entity_role, company_name, domain, cin_or_reg,
                   city, state, pin_code, lat, lng, website, email, phone_e164, whatsapp_e164,
                   enrichment_status, source_url, entity_id, enriched_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  email = COALESCE(VALUES(email), email),
                  whatsapp_e164 = COALESCE(VALUES(whatsapp_e164), whatsapp_e164),
                  enrichment_status = VALUES(enrichment_status)
                """,
                (
                    lid, org_id, r["source_name"][:48], r["unique_key"][:255], r["vertical"][:32],
                    r["entity_role"][:16], r["company_name"][:240], r.get("domain"), r.get("cin_or_reg"),
                    city, state, pin, lat, lng, r.get("website"), email, phone, wa,
                    enr_status, r["source_url"][:500], eid, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000") if enr_status in ("done", "enriched") else None,
                ),
            )
            is_new = cur.rowcount == 1
            if is_new:
                stats["inserted"] += 1
                if r["entity_role"] == "competitor":
                    stats["rivals_tracked"] += 1
                else:
                    stats["buyers_added"] += 1

            score = 78 + (10 if email else 0) + (12 if wa else 0)
            score = min(100, score)
            headline = f"New {r['vertical'].replace('_', ' ')} company: {r['company_name']}"[:260]
            dedupe = hashlib.sha256(f"launch:{r['source_name']}:{r['unique_key']}".encode()).hexdigest()
            cur.execute(
                """
                INSERT INTO osint_entities
                  (id, org_id, entity_role, name, company, email, phone_e164, whatsapp_e164, website,
                   city, state, pin_code, lat, lng, industry, source_platform,
                   consumer_score, enrichment_stage, notes, dedupe_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, 'other',
                        %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  email = COALESCE(VALUES(email), email),
                  whatsapp_e164 = COALESCE(VALUES(whatsapp_e164), whatsapp_e164),
                  consumer_score = GREATEST(consumer_score, VALUES(consumer_score)),
                  last_seen_at = NOW(3)
                """,
                (
                    eid, org_id, r["entity_role"], r["company_name"][:180], r["company_name"][:180],
                    email, phone, wa, r.get("website"), city, state, pin, lat, lng,
                    r["vertical"][:120], score, 2 if (email or wa) else 0, headline, dedupe,
                ),
            )
            if r["entity_role"] == "consumer":
                cur.execute(
                    """
                    INSERT IGNORE INTO osint_signals
                      (id, org_id, entity_id, platform, signal_kind, signal_type, source_url,
                       headline, body, occurred_at, collected_at, lat, lng, geo_level, geo_confidence)
                    VALUES (%s, %s, %s, 'other', 'company_launch', 'comment', %s, %s, %s, NOW(3), NOW(3), %s, %s, %s, %s)
                    """,
                    (sid, org_id, eid, r["source_url"][:500], headline, headline, lat, lng, "exact" if lat is not None else None, 85 if lat is not None else None),
                )
                if is_new:
                    pub.publish_new_consumer(entity_id=eid, name=r["company_name"], platform=r["vertical"], pin_code=pin, score=score)
                if (email or wa) and lat is not None and lng is not None:
                    if pub.publish_signal_dot(
                        signal_id=sid,
                        entity_id=eid,
                        signal_type="comment",
                        platform="other",
                        signal_kind="company_launch",
                        name=r["company_name"],
                        email=email,
                        phone=wa,
                        pin_code=pin,
                        lat=float(lat),
                        lng=float(lng),
                        score=score,
                        signal_text=headline,
                        source_url=r["source_url"],
                        company=r["company_name"],
                    ):
                        stats["dots_sent"] += 1
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Smart-Capped Real-Time RERA & New Company Fetcher")
    parser.add_argument("--schema", default="kalki_t_m30ke1f5")
    parser.add_argument("--org8", default="m30ke1f5")
    parser.add_argument("--org-id", default="0f000000-0000-4000-8000-0000000000a1")
    parser.add_argument("--env-file", default="/opt/kalki/compose/.env")
    parser.add_argument("--pins-db", default="/opt/kalki/geodata/pins.sqlite3")
    parser.add_argument("--ct-seconds", type=float, default=15.0)
    args = parser.parse_args()

    _load_env_file(args.env_file)
    if os.environ.get("KALKI_MARIADB_HOST") in (None, "", "mariadb"):
        os.environ["KALKI_MARIADB_HOST"] = "127.0.0.1"
    if not os.environ.get("KALKI_REDIS_URL"):
        os.environ["KALKI_REDIS_URL"] = "redis://127.0.0.1:6379/0"

    conn = _connect_db(args.schema)
    pins_conn = sqlite3.connect(args.pins_db) if Path(args.pins_db).is_file() else None
    pub = LivePublisher(org8=args.org8)
    job_id = f"registry-{int(time.time())}"
    pub.publish_job_update(job_id=job_id, kind="registry_fetch", status="running", done=0, total=5)

    summary: dict[str, Any] = {"ts": datetime.now(timezone.utc).isoformat(), "sources": {}}
    try:
        # 1. MahaRERA live projects
        rem, cur_val = _remaining_cap(conn, "maharera_live")
        if rem > 0:
            try:
                rows, next_cur = fetch_maharera(min(rem, 15), cur_val)
                ins, dots = persist_rera(conn, org_id=args.org_id, rows=rows, pins_conn=pins_conn, pub=pub)
                _record_cap(conn, "maharera_live", ins, cursor_value=next_cur, status="ok")
                summary["sources"]["maharera_live"] = {"fetched": len(rows), "inserted": ins, "next_page": next_cur}
            except Exception as exc:
                _record_cap(conn, "maharera_live", 0, status="error", error=str(exc))
                summary["sources"]["maharera_live"] = {"error": str(exc)[:120]}
        pub.publish_job_update(job_id=job_id, kind="registry_fetch", status="running", done=1, total=5)

        # 2. Multi-state RERA news RSS
        rem, _ = _remaining_cap(conn, "rera_news_rss")
        if rem > 0:
            try:
                rows = fetch_rera_news_rss(min(rem, 12))
                ins, _ = persist_rera(conn, org_id=args.org_id, rows=rows, pins_conn=pins_conn, pub=pub)
                _record_cap(conn, "rera_news_rss", ins, status="ok")
                summary["sources"]["rera_news_rss"] = {"fetched": len(rows), "inserted": ins}
            except Exception as exc:
                _record_cap(conn, "rera_news_rss", 0, status="error", error=str(exc))
                summary["sources"]["rera_news_rss"] = {"error": str(exc)[:120]}
        pub.publish_job_update(job_id=job_id, kind="registry_fetch", status="running", done=2, total=5)

        # 3. OSM Overpass Real Estate, Interior Designers, Architects, Builders & Jewellers
        rem, cur_val = _remaining_cap(conn, "overpass_re_interior")
        if rem > 0:
            try:
                rows, next_cur = fetch_overpass_re_interior(min(rem, 20), cur_val)
                st = persist_company_launches(conn, org_id=args.org_id, rows=rows, pins_conn=pins_conn, pub=pub, enrich_limit=8)
                _record_cap(conn, "overpass_re_interior", st["inserted"], cursor_value=next_cur, status="ok")
                summary["sources"]["overpass_re_interior"] = {"fetched": len(rows), **st}
            except Exception as exc:
                _record_cap(conn, "overpass_re_interior", 0, status="error", error=str(exc))
                summary["sources"]["overpass_re_interior"] = {"error": str(exc)[:120]}
        pub.publish_job_update(job_id=job_id, kind="registry_fetch", status="running", done=3, total=5)

        # 4. New Company Incorporation RSS (Occult + Real Estate + Interior + Arch)
        rem, _ = _remaining_cap(conn, "company_launch_rss")
        if rem > 0:
            try:
                rows = fetch_company_launch_rss(min(rem, 12))
                st = persist_company_launches(conn, org_id=args.org_id, rows=rows, pins_conn=pins_conn, pub=pub, enrich_limit=0)
                _record_cap(conn, "company_launch_rss", st["inserted"], status="ok")
                summary["sources"]["company_launch_rss"] = {"fetched": len(rows), **st}
            except Exception as exc:
                _record_cap(conn, "company_launch_rss", 0, status="error", error=str(exc))
                summary["sources"]["company_launch_rss"] = {"error": str(exc)[:120]}
        pub.publish_job_update(job_id=job_id, kind="registry_fetch", status="running", done=4, total=5)

        # 5. Live Certificate Transparency stream (brand-new domains in real time)
        rem, _ = _remaining_cap(conn, "certstream_live")
        if rem > 0 and args.ct_seconds > 0:
            try:
                rows = fetch_certstream_domains(min(rem, 15), listen_s=args.ct_seconds)
                st = persist_company_launches(conn, org_id=args.org_id, rows=rows, pins_conn=pins_conn, pub=pub, enrich_limit=6)
                _record_cap(conn, "certstream_live", st["inserted"], status="ok")
                summary["sources"]["certstream_live"] = {"fetched": len(rows), **st}
            except Exception as exc:
                _record_cap(conn, "certstream_live", 0, status="error", error=str(exc))
                summary["sources"]["certstream_live"] = {"error": str(exc)[:120]}

        pub.publish_job_update(job_id=job_id, kind="registry_fetch", status="done", done=5, total=5)
        summary["redis_published"] = pub.published
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        if pins_conn is not None:
            pins_conn.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
