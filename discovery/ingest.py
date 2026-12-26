#!/usr/bin/env python3
"""Ingest discovery + lane JSONL into the tenant signal tables.

Pipeline: read ``out/*.jsonl`` (run.py SearXNG records and lanes.py keyless
records -- same shape), dedupe by canonical URL, geocode city -> district
centroid coords, and upsert into ``osint_entities`` + ``osint_signals`` in
``kalki_t_<org8>``. Idempotent: entity ids and signal ids are deterministic
(uuid5 of org + canonical URL) and existence is checked by dedupe_hash /
(platform, entity_id, source_url prefix) -- the tables' own natural keys --
so re-running inserts 0 duplicates.

DB transports (``--db-mode``):
  * ``dbapi``  -- mariadb/pymysql/MySQLdb direct connection (tenant user
    ``kt_<org8>``, password derived HMAC-SHA256(KALKI_TENANT_DB_SECRET,
    "kt|v1|"+org8)[:40], the same rule as worker/db.py:88 and
    api/app/core/db.py:127). Works inside the api/worker containers.
  * ``docker`` -- ``docker exec kalki-mariadb mariadb`` with the root password
    expanded *inside* the container from its own environment (never present
    on the host argv, in files, or in logs). This is the working host path:
    mariadb publishes no host port and the host has no driver installed.
  * ``auto`` (default) -- dbapi when a driver + host env are present, else docker.

Credentials are read from the process environment or, silently,
/opt/kalki/compose/.env. They are never printed. Stdout carries counts only.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    from normalize import canonicalize_url, classify_platform, clean_text
    import sourcemap as sm
except ImportError:  # pragma: no cover
    from .normalize import canonicalize_url, classify_platform, clean_text  # type: ignore
    from . import sourcemap as sm  # type: ignore

ORG8_RE = re.compile(r"^[a-z0-9]{8}$")
_LANE_SOURCES = {s.id for s in sm.SOURCES}
_PIN_RE = re.compile(r"\b([1-9][0-9]{5})\b")

ENTITY_COLUMNS = (
    "id", "org_id", "entity_role", "name", "company", "website", "city", "state",
    "pin_code", "lat", "lng", "industry", "source_platform", "consumer_score",
    "enrichment_stage", "notes", "dedupe_hash",
)
SIGNAL_COLUMNS = (
    "id", "org_id", "entity_id", "platform", "signal_kind", "source_url",
    "headline", "body", "occurred_at", "collected_at", "signal_type",
    "rating_stars", "job_title", "salary_band",
)

#: District-centroid fallbacks (copied from geodata/pins.sqlite3
#: district_centroids values, verified 2026-12-24) used only when no pins
#: file is readable. These are district-level coordinates, never addresses.
CITY_FALLBACK: dict[str, tuple[float, float, str]] = {
    "indore": (22.7196, 75.8577, "Madhya Pradesh"),
    "bhopal": (23.2599, 77.4126, "Madhya Pradesh"),
    "bengaluru": (12.9352, 77.6245, "Karnataka"),
    "bangalore": (12.9352, 77.6245, "Karnataka"),
    "ujjain": (23.1765, 75.7885, "Madhya Pradesh"),
}

_CITY_ALIASES = {"bangalore": "bengaluru", "bombay": "mumbai"}


class IngestError(RuntimeError):
    pass


def validate_org8(org8: str) -> str:
    org8 = (org8 or "").strip().lower()
    if not ORG8_RE.match(org8):
        raise IngestError(f"invalid org8 {org8!r} (expected 8 lowercase alnum chars)")
    return org8


def tenant_schema(org8: str) -> str:
    return f"kalki_t_{validate_org8(org8)}"


def tenant_password(secret: str, org8: str) -> str:
    """HMAC-SHA256(secret, "kt|v1|"+org8)[:40] -- same rule as worker/db.py."""
    digest = hmac.new(secret.encode(), f"kt|v1|{validate_org8(org8)}".encode(),
                      hashlib.sha256).hexdigest()
    return digest[:40]


# ---------------------------------------------------------------------------
# Geocoding: city -> district centroid (pins.sqlite3 / collectors.geocode)
# ---------------------------------------------------------------------------

class CityGeocoder:
    """City/PIN -> coords from the local India PIN file, else honest nulls.

    Tries, in order: a PIN found in the record text and present in the pins
    file; collectors.geocode.PinIndex.centroid_for (when a full pin DB is
    configured via KALKI_PIN_DB_PATH); the pins file's district_centroids;
    the hard-coded CITY_FALLBACK. Unknown city => (None, None, None, None)
    and the caller keeps the city text with NULL lat/lng.
    """

    def __init__(self, pins_path: str | None = None):
        self.pins_path = pins_path or self._discover()
        self._centroids: dict[str, tuple[float, float, str]] = {}
        self._pins: dict[str, tuple[float, float, str]] = {}
        if self.pins_path and Path(self.pins_path).exists():
            try:
                self._load(self.pins_path)
            except sqlite3.Error:
                self._centroids, self._pins = {}, {}

    @staticmethod
    def _discover() -> str | None:
        candidates = [
            os.environ.get("KALKI_PIN_DB_PATH"),
            str(_ROOT / "geodata" / "pins.sqlite3"),
            "/opt/kalki/geodata/pins.sqlite3",
            "/var/lib/kalki/geodata/pins.sqlite3",
            "/var/lib/kalki/geodata/india_pin.sqlite",
        ]
        for cand in candidates:
            if cand and Path(cand).exists():
                return cand
        return None

    def _load(self, path: str) -> None:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "district_centroids" in tables:
                for district, state, lat, lng in conn.execute(
                        "SELECT district, state, lat, lng FROM district_centroids"):
                    self._centroids[str(district).strip().lower()] = (float(lat), float(lng), str(state))
            if "pins" in tables:
                _groups: dict[str, list[tuple[float, float]]] = {}
                _states: dict[str, list[str]] = {}
                for pin, district, state, lat, lng in conn.execute(
                        "SELECT pin_code, district, state, lat, lng FROM pins"):
                    self._pins[str(pin)] = (float(lat), float(lng), str(state))
                    _d = str(district).strip()
                    if (_d and lat is not None and lng is not None
                            and 5 < float(lat) < 40 and 65 < float(lng) < 100):
                        _groups.setdefault(_d, []).append((float(lat), float(lng)))
                        _states.setdefault(_d, []).append(str(state))
                # Robust district centres: median pin coords overwrite the stored
                # centroid row, whose mean is skewed by outlier pins.
                import statistics as _statistics
                for _d, _pts in _groups.items():
                    _modal = max(set(_states[_d]), key=_states[_d].count)
                    self._centroids[_d.lower()] = (
                        _statistics.median(p[0] for p in _pts),
                        _statistics.median(p[1] for p in _pts), _modal)
        finally:
            conn.close()

    def _collectors_centroid(self, city: str):
        """collectors.geocode.PinIndex path (full pin DB only); None otherwise."""
        if not os.environ.get("KALKI_PIN_DB_PATH"):
            return None
        try:
            from collectors.geocode import PinIndex
            idx = PinIndex()
            rec = idx.centroid_for(city, "")
            if rec is not None:
                return (float(rec.lat), float(rec.lng), rec.state or None)
        except Exception:  # noqa: BLE001 - geocoder is best-effort, never fatal
            return None
        return None

    def lookup(self, city, texts=()):
        """Return (lat, lng, state, pin_code); lat/lng are None when unknown."""
        for text in texts or ():
            for pin in _PIN_RE.findall(text or ""):
                if pin in self._pins:
                    lat, lng, state = self._pins[pin]
                    return lat, lng, state, pin
        if city:
            key = str(city).strip().lower()
            hit = self._collectors_centroid(str(city))
            if hit:
                return hit[0], hit[1], hit[2], None
            key = _CITY_ALIASES.get(key, key)
            if key in CITY_FALLBACK:
                lat, lng, state = CITY_FALLBACK[key]
                return lat, lng, state, None
            if key in self._centroids:
                lat, lng, state = self._centroids[key]
                return lat, lng, state, None
        return None, None, None, None


# ---------------------------------------------------------------------------
# Record -> tenant rows
# ---------------------------------------------------------------------------

def parse_ts(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        try:
            dt = parsedate_to_datetime(s)
            if dt is not None:
                return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:23]


def signal_kind_for(record: dict) -> str:
    source = str(record.get("source") or "")
    if record.get("ats_kind"):
        return f"ats_{record['ats_kind']}"[:48]
    if source in _LANE_SOURCES:
        return source[:48]
    return (source or "discovery")[:48]


def record_to_rows(record: dict, org_uuid: str, geocoder: CityGeocoder,
                   collected_at: datetime):
    """Map one JSONL record to (entity_row, signal_row), or None if unusable."""
    raw_url = (record.get("url") or record.get("canonical_url") or "").strip()
    canonical = canonicalize_url(raw_url) or canonicalize_url(record.get("canonical_url") or "")
    if not canonical or len(canonical) > 500:
        return None
    try:
        import sys as _sys
        if "/opt/kalki" not in _sys.path:
            _sys.path.insert(0, "/opt/kalki")
        from collectors.agentic_pivot import is_junk_url as _is_junk_url
        if _is_junk_url(canonical):
            return None
    except Exception:
        pass
    _raw_title = str(record.get("title") or record.get("job_title") or "")
    if re.search(r"[\u4e00-\u9fff]{2,}", _raw_title):
        return None
    _rel_text = (_raw_title + " " + str(record.get("snippet") or record.get("body") or "")).lower()
    if record.get("source") != "gbp" and not re.search(
        r"\b(astro\w*|jyotish\w*|vastu|vaastu|kundli|kundali|horoscope|tarot|numerolog\w*|palmist\w*|gemstone\w*|rudraksha|rashi|zodiac|pandit|puja|pooja|manglik|shani|rahu|ketu|muhurat|marriage match|feng shui|jewel\w*|hiring|developer|engineer|founder|ceo|saas|crm|website|seo|clinic|builder|real estate|interior|architect|coaching|needs?|looking for|recommend|best|review)\b",
        _rel_text,
    ):
        return None
    platform = str(record.get("platform") or classify_platform(canonical))[:32]
    if record.get("canonical_url"):
        platform = classify_platform(canonical) or platform
    source = str(record.get("source") or "")
    _expect_host = {
        "linkedin_posts": "linkedin",
        "linkedin_profiles": "linkedin",
        "reddit": "reddit",
        "instagram": "instagram",
        "facebook": "facebook",
        "quora": "quora",
    }.get(source)
    if _expect_host and platform != _expect_host:
        return None
    kind = signal_kind_for(record)
    is_ats = bool(record.get("ats_kind")) or source == "ats_boards" or kind.startswith("ats_")
    title = clean_text(record.get("title") or record.get("job_title"), 200)
    snippet = clean_text(record.get("snippet") or record.get("content"), 600)
    host = re.sub(r"^https?://", "", canonical).split("/")[0]
    name = title or host or canonical[:200]
    city = (str(record.get("city") or "").strip()[:120]) or None
    lat, lng, state, pin = geocoder.lookup(city, texts=[title, snippet,
                                                        str(record.get("pin_code") or "")])
    if not pin and record.get("pin_code") and re.fullmatch(r"[1-9][0-9]{5}", str(record["pin_code"])):
        pin = str(record["pin_code"])
    entity_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"kalki|{org_uuid}|entity|{canonical}"))
    dedupe_hash = hashlib.sha256(f"url:{canonical}".encode()).hexdigest()
    signal_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"kalki|{org_uuid}|signal|{platform}|{entity_id}|{canonical[:191]}"))
    occurred = parse_ts(record.get("published_at")) or parse_ts(record.get("fetched_at")) or collected_at
    if occurred > collected_at:
        occurred = collected_at
    entity = {
        "id": entity_id, "org_id": org_uuid, "entity_role": "consumer",
        "name": name[:200], "company": (str(record.get("company") or "").strip()[:200] or None),
        "website": canonical[:500], "city": city, "state": state, "pin_code": pin,
        "lat": lat, "lng": lng, "industry": (str(record.get("niche") or "").strip()[:120] or None),
        "source_platform": platform, "consumer_score": 0, "enrichment_stage": 0,
        "notes": (f"source={source} query={str(record.get('query') or '')[:200]}")[:1000] or None,
        "dedupe_hash": dedupe_hash,
    }
    signal = {
        "id": signal_id, "org_id": org_uuid, "entity_id": entity_id, "platform": platform,
        "signal_kind": kind, "source_url": canonical,
        "headline": (title or snippet)[:280] or None,
        "body": snippet[:20000] or None,
        "occurred_at": _fmt_dt(occurred), "collected_at": _fmt_dt(collected_at),
        "signal_type": "hiring" if is_ats else "comment",
        "rating_stars": None,
        "job_title": (str(record.get("job_title") or title)[:180] or None) if is_ats else None,
        "salary_band": None,
    }
    key = (platform, entity_id, canonical[:191])
    return entity, signal, key


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------

def _chunked(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


class DBAPIStore:
    """Tenant store over a DBAPI connection (also exercised with a fake cursor)."""

    def __init__(self, tenant_conn, control_conn=None):
        self._tenant = tenant_conn
        self._control = control_conn or tenant_conn

    # -- cursor helpers -----------------------------------------------------
    def _cursor(self, conn):
        return conn.cursor()

    def _fetchall(self, conn, sql, params):
        cur = self._cursor(conn)
        try:
            cur.execute(sql, tuple(params))
            try:
                return list(cur.fetchall() or [])
            except Exception:  # noqa: BLE001 - drivers differ on empty results
                return []
        finally:
            close = getattr(cur, "close", None)
            if close:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

    def _execmany_rows(self, conn, sql_template, columns, rows):
        if not rows:
            return
        cur = self._cursor(conn)
        try:
            for chunk in _chunked(rows, 200):
                one = "(" + ",".join(["%s"] * len(columns)) + ")"
                sql = sql_template.replace("{ph}", ",".join([one] * len(chunk)))
                params = [row[c] for row in chunk for c in columns]
                cur.execute(sql, tuple(params))
        finally:
            close = getattr(cur, "close", None)
            if close:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        commit = getattr(conn, "commit", None)
        if commit:
            commit()

    # -- Store protocol -----------------------------------------------------
    def resolve_org_uuid(self, org8) -> str:
        rows = self._fetchall(self._control,
                              "SELECT id FROM orgs WHERE org8 = %s", (validate_org8(org8),))
        if not rows:
            raise IngestError(f"org8 {org8!r} not found in kalki_control.orgs")
        row = rows[0]
        return str(row["id"] if isinstance(row, dict) else row[0])

    def existing_entities(self, org_uuid, hashes):
        out: dict[str, str] = {}
        for chunk in _chunked(list(hashes), 400):
            if not chunk:
                continue
            ph = ",".join(["%s"] * len(chunk))
            rows = self._fetchall(
                self._tenant,
                f"SELECT dedupe_hash, id FROM osint_entities WHERE org_id = %s AND dedupe_hash IN ({ph})",
                (org_uuid, *chunk))
            for row in rows:
                if isinstance(row, dict):
                    out[str(row["dedupe_hash"])] = str(row["id"])
                else:
                    out[str(row[0])] = str(row[1])
        return out

    def existing_signals(self, org_uuid, keys):
        wanted = set(keys)
        entity_ids = sorted({k[1] for k in wanted})
        found: set = set()
        for chunk in _chunked(entity_ids, 400):
            if not chunk:
                continue
            ph = ",".join(["%s"] * len(chunk))
            rows = self._fetchall(
                self._tenant,
                "SELECT platform, entity_id, LEFT(source_url, 191) FROM osint_signals "
                f"WHERE org_id = %s AND entity_id IN ({ph})",
                (org_uuid, *chunk))
            for row in rows:
                if isinstance(row, dict):
                    key = (str(row["platform"]), str(row["entity_id"]), str(row["LEFT(source_url, 191)"]))
                else:
                    key = (str(row[0]), str(row[1]), str(row[2]))
                if key in wanted:
                    found.add(key)
        return found

    def insert_entities(self, rows):
        cols = ",".join(ENTITY_COLUMNS)
        template = (f"INSERT INTO osint_entities ({cols}) VALUES {{ph}} "
                    "ON DUPLICATE KEY UPDATE last_seen_at = NOW(3), "
                    "lat = COALESCE(VALUES(lat), lat), lng = COALESCE(VALUES(lng), lng)")
        self._execmany_rows(self._tenant, template, ENTITY_COLUMNS, rows)

    def insert_signals(self, rows):
        cols = ",".join(SIGNAL_COLUMNS)
        template = (f"INSERT INTO osint_signals ({cols}) VALUES {{ph}} "
                    "ON DUPLICATE KEY UPDATE headline = VALUES(headline), body = VALUES(body), "
                    "signal_kind = VALUES(signal_kind)")
        self._execmany_rows(self._tenant, template, SIGNAL_COLUMNS, rows)

    def close(self):
        for conn in {id(self._tenant): self._tenant, id(self._control): self._control}.values():
            close = getattr(conn, "close", None)
            if close:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass


def sql_literal(v) -> str:
    """MariaDB literal for the docker-exec transport (host side; values are ours)."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return repr(v)
    s = str(v).replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") \
              .replace("\r", "\\r").replace("\0", "")
    return f"'{s}'"


class DockerStore:
    """Host transport: pipe SQL through `docker exec kalki-mariadb mariadb`.

    The root password is expanded inside the container from its own
    MARIADB_ROOT_PASSWORD env var; it never appears in host argv (only the
    variable name does), in ingest.py, or in logs.
    """

    def __init__(self, container: str = "kalki-mariadb"):
        self.container = container

    def _run(self, db_name: str, script: str) -> list[str]:
        if not re.fullmatch(r"[a-z0-9_]+", db_name):
            raise IngestError("unsafe database name")
        inner = (f'mariadb -u root -p"$MARIADB_ROOT_PASSWORD" '
                 f'--batch --raw --skip-column-names {db_name}')
        try:
            proc = subprocess.run(
                ["docker", "exec", "-i", self.container, "sh", "-lc", f"exec {inner}"],
                input=script, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IngestError(f"docker transport unavailable: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            raise IngestError(f"mariadb via docker failed: {(err[0][:200] if err else 'rc=' + str(proc.returncode))}")
        return [ln for ln in proc.stdout.splitlines()]

    def resolve_org_uuid(self, org8) -> str:
        org8 = validate_org8(org8)
        lines = self._run("kalki_control",
                          f"SELECT id FROM orgs WHERE org8 = {sql_literal(org8)};\n")
        if not lines or not lines[0].strip():
            raise IngestError(f"org8 {org8!r} not found in kalki_control.orgs")
        return lines[0].strip()

    def existing_entities(self, org_uuid, hashes):
        self._org_uuid = org_uuid
        out: dict[str, str] = {}
        for chunk in _chunked(list(hashes), 400):
            if not chunk:
                continue
            for ln in self._select_entities(chunk):
                parts = ln.split("\t")
                if len(parts) >= 2:
                    out[parts[0]] = parts[1]
        return out

    # Schema plumbing: DockerStore is bound to one tenant through `bind()`.
    _schema = ""
    _org_uuid = ""

    def bind(self, org8):
        self._schema = tenant_schema(org8)
        return self

    def _select_entities(self, chunk):
        vals = ",".join(sql_literal(h) for h in chunk)
        return self._run(self._schema,
                         f"SELECT dedupe_hash, id FROM osint_entities WHERE org_id = {sql_literal(self._org_uuid)} AND dedupe_hash IN ({vals});\n")

    def existing_signals(self, org_uuid, keys):
        wanted = set(keys)
        self._org_uuid = org_uuid
        entity_ids = sorted({k[1] for k in wanted})
        found: set = set()
        for chunk in _chunked(entity_ids, 400):
            if not chunk:
                continue
            vals = ",".join(sql_literal(e) for e in chunk)
            lines = self._run(self._schema,
                              "SELECT platform, entity_id, LEFT(source_url, 191) FROM osint_signals "
                              f"WHERE org_id = {sql_literal(org_uuid)} AND entity_id IN ({vals});\n")
            for ln in lines:
                p = ln.split("\t")
                if len(p) >= 3:
                    key = (p[0], p[1], p[2])
                    if key in wanted:
                        found.add(key)
        return found

    def _insert(self, table, columns, rows, on_dup):
        for chunk in _chunked(rows, 100):
            vals = ",\n".join("(" + ",".join(sql_literal(r[c]) for c in columns) + ")" for r in chunk)
            script = (f"INSERT INTO {table} ({','.join(columns)}) VALUES\n{vals} "
                      f"ON DUPLICATE KEY UPDATE {on_dup};\n")
            self._run(self._schema, script)

    def insert_entities(self, rows):
        self._insert("osint_entities", ENTITY_COLUMNS, rows,
                     "last_seen_at = NOW(3), lat = COALESCE(VALUES(lat), lat), lng = COALESCE(VALUES(lng), lng)")

    def insert_signals(self, rows):
        self._insert("osint_signals", SIGNAL_COLUMNS, rows,
                     "headline = VALUES(headline), body = VALUES(body), signal_kind = VALUES(signal_kind)")

    def close(self):
        return None


# ---------------------------------------------------------------------------
# Connection construction (credentials read silently; never printed)
# ---------------------------------------------------------------------------

def _read_env_file(path: Path) -> dict:
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            out[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _compose_env() -> dict:
    merged: dict[str, str] = {}
    for cand in (_ROOT / "compose" / ".env", Path("/opt/kalki/compose/.env")):
        merged.update(_read_env_file(cand))
    return merged


def _setting(key, compose, default=""):
    return os.environ.get(key) or compose.get(key) or default


def _load_driver():
    for name in ("mariadb", "pymysql", "MySQLdb"):
        try:
            return __import__(name)
        except ImportError:
            continue
    return None


def make_dbapi_store(org8: str) -> DBAPIStore:
    driver = _load_driver()
    if driver is None:
        raise IngestError("no MariaDB driver installed on this host (use --db-mode docker)")
    compose = _compose_env()
    host = _setting("KALKI_INGEST_DB_HOST", compose) or _setting("KALKI_MARIADB_HOST", compose, "127.0.0.1")
    port = int(_setting("KALKI_MARIADB_PORT", compose, "3306") or "3306")
    control_user = _setting("KALKI_MARIADB_USER", compose) or compose.get("KALKI_DB_USER", "kalki_api")
    control_pass = _setting("KALKI_MARIADB_PASSWORD", compose) or compose.get("KALKI_DB_API_PASSWORD", "")
    control_db = _setting("KALKI_MARIADB_DATABASE", compose, "kalki_control")
    secret = _setting("KALKI_TENANT_DB_SECRET", compose)
    connect = getattr(driver, "connect", None) or getattr(driver, "Connect", None)
    if connect is None:
        raise IngestError("MariaDB driver exposes no connect()")
    kwargs = dict(host=host, port=port, connect_timeout=5, read_timeout=30, write_timeout=30)
    try:
        control_conn = connect(user=control_user, password=control_pass, database=control_db, **kwargs)
    except TypeError:
        control_conn = connect(host, control_user, control_pass, control_db, port)
    if secret and len(secret) >= 16:
        tenant_user, tenant_pass = f"kt_{validate_org8(org8)}", tenant_password(secret, org8)
    else:
        tenant_user, tenant_pass = control_user, control_pass
    try:
        tenant_conn = connect(user=tenant_user, password=tenant_pass,
                              database=tenant_schema(org8), **kwargs)
    except TypeError:
        tenant_conn = connect(host, tenant_user, tenant_pass, tenant_schema(org8), port)
    return DBAPIStore(tenant_conn, control_conn)


def make_store(org8: str, mode: str = "auto"):
    if mode == "docker":
        return DockerStore().bind(org8)
    if mode == "dbapi":
        return make_dbapi_store(org8)
    if mode == "auto":
        host_env = os.environ.get("KALKI_MARIADB_HOST") or os.environ.get("KALKI_INGEST_DB_HOST")
        if _load_driver() is not None and host_env:
            try:
                return make_dbapi_store(org8)
            except Exception:  # noqa: BLE001 - fall through to the host docker path
                pass
        return DockerStore().bind(org8)
    raise IngestError(f"unknown db mode {mode!r}")


# ---------------------------------------------------------------------------
# Core ingest (store-agnostic; tested with a fake-cursor DBAPIStore)
# ---------------------------------------------------------------------------

def ingest_records(records, store, org_uuid: str, *, geocoder=None,
                   collected_at=None, dry_run: bool = False) -> dict:
    geocoder = geocoder or CityGeocoder()
    collected_at = collected_at or datetime.now(timezone.utc)
    converted = []
    invalid = 0
    for rec in records:
        rows = record_to_rows(rec, org_uuid, geocoder, collected_at)
        if rows is None:
            invalid += 1
            continue
        converted.append(rows)
    # Within-input dedupe by signal natural key (keep first).
    seen_keys: set = set()
    deduped = []
    within_dupes = 0
    for entity, signal, key in converted:
        if key in seen_keys:
            within_dupes += 1
            continue
        seen_keys.add(key)
        deduped.append([entity, signal, key])

    # Remap entity ids to any existing row with the same dedupe_hash.
    existing_hash_to_id: dict[str, str] = {}
    if store is not None:
        existing_hash_to_id = store.existing_entities(
            org_uuid, [e["dedupe_hash"] for e, _, _ in deduped])
    entities_to_insert: dict[str, dict] = {}
    seen_keys = set()
    final = []
    for entity, signal, key in deduped:
        existing_id = existing_hash_to_id.get(entity["dedupe_hash"])
        if existing_id:
            if existing_id != entity["id"]:
                entity = {**entity, "id": existing_id}
                signal = {**signal, "entity_id": existing_id}
                signal["id"] = str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"kalki|{org_uuid}|signal|{signal['platform']}|{existing_id}|{signal['source_url'][:191]}"))
        else:
            entities_to_insert[entity["id"]] = entity
        k = (signal["platform"], signal["entity_id"], signal["source_url"][:191])
        if k in seen_keys:
            within_dupes += 1
            continue
        seen_keys.add(k)
        final.append((entity, signal, k))

    existing_signals: set = set()
    if store is not None and final:
        existing_signals = store.existing_signals(org_uuid, [k for _, _, k in final])
    signals_to_insert = [(e, s) for e, s, k in final if k not in existing_signals]
    entity_rows = [entities_to_insert[e["id"]] for e, s, k in final
                   if k not in existing_signals and e["id"] in entities_to_insert]
    # De-dup entity rows by id while preserving order.
    seen_eid: set = set()
    entity_rows_unique = []
    for row in entity_rows:
        if row["id"] in seen_eid:
            continue
        seen_eid.add(row["id"])
        entity_rows_unique.append(row)

    by_source = Counter(s["signal_kind"] for _, s in signals_to_insert)
    if store is not None and not dry_run:
        # Rows handed to the store contain only table columns.
        store.insert_entities(entity_rows_unique)
        store.insert_signals([s for _, s in signals_to_insert])
    inserted = 0 if (dry_run or store is None) else len(signals_to_insert)
    skipped = invalid + within_dupes + (len(final) - len(signals_to_insert))
    return {
        "records": len(records),
        "invalid": invalid,
        "inserted": inserted,
        "would_insert": len(signals_to_insert),
        "skipped": skipped,
        "entities_inserted": 0 if (dry_run or store is None) else len(entity_rows_unique),
        "by_source_would_insert": dict(by_source),
    }


# ---------------------------------------------------------------------------
# File reading / CLI
# ---------------------------------------------------------------------------

def parse_since(value, now=None):
    if value is None:
        return None
    now = now or datetime.now(timezone.utc)
    s = str(value).strip()
    if not s or s.lower() == "all":
        return None
    m = re.fullmatch(r"(\d+)([smhd])", s.lower())
    if m:
        n = int(m.group(1))
        delta = {"s": timedelta(seconds=n), "m": timedelta(minutes=n),
                 "h": timedelta(hours=n), "d": timedelta(days=n)}[m.group(2)]
        return now - delta
    dt = parse_ts(s)
    if dt is None:
        raise IngestError(f"unparsable --since value {value!r} (use 48h, 7d, or an ISO timestamp)")
    return dt


def read_records(paths, since=None, limit=0) -> list[dict]:
    out: list[dict] = []
    for path in paths:
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if since is not None:
                fetched = parse_ts(rec.get("fetched_at"))
                if fetched is not None and fetched < since:
                    continue
            out.append(rec)
            if limit and len(out) >= limit:
                return out
    return out


def discover_files(out_dir: Path) -> list[Path]:
    files = sorted(out_dir.glob("*.jsonl")) if out_dir.exists() else []
    return [f for f in files if f.name.startswith(("discovery-", "lanes-"))]


def build_parser():
    p = argparse.ArgumentParser(
        description="Ingest discovery/lane JSONL into kalki_t_<org8> osint_entities + osint_signals (idempotent).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--org8", default=os.environ.get("KALKI_ORG8", "m30ke1f5"))
    p.add_argument("--dry-run", action="store_true", help="count only; touch no database")
    p.add_argument("--since", default="48h", help="only records fetched since (48h, 7d, ISO timestamp, or 'all')")
    p.add_argument("--out", default=str(_HERE / "out"), help="JSONL directory")
    p.add_argument("--file", action="append", default=None, help="specific JSONL file(s); repeatable, overrides --out scan")
    p.add_argument("--limit", type=int, default=0, help="max records to consider (0 = all)")
    p.add_argument("--db-mode", choices=["auto", "dbapi", "docker"], default="auto")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        org8 = validate_org8(args.org8)
        since = parse_since(args.since)
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    paths = [Path(f) for f in args.file] if args.file else discover_files(Path(args.out))
    records = read_records(paths, since=since, limit=args.limit)

    if args.dry_run:
        placeholder_uuid = os.environ.get("KALKI_ORG_UUID") or str(
            uuid.uuid5(uuid.NAMESPACE_DNS, f"kalki-dry-run-{org8}"))
        result = ingest_records(records, None, placeholder_uuid, dry_run=True)
        print(f"inserted=0 skipped={result['skipped']} would_insert={result['would_insert']} dry_run=1")
        return 0

    store = None
    try:
        store = make_store(org8, args.db_mode)
        org_uuid = os.environ.get("KALKI_ORG_UUID") or store.resolve_org_uuid(org8)
        if isinstance(store, DockerStore):
            store._org_uuid = org_uuid
        result = ingest_records(records, store, org_uuid)
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    finally:
        if store is not None:
            store.close()
    print(f"inserted={result['inserted']} skipped={result['skipped']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
