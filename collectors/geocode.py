"""The local India PIN geocoder: a small read-only SQLite file, no network.

Why local: the alternatives are a licensed commercial geocoding API per lead (a
per-row cost we do not pass on to a client) or an outbound request per enrichment
hop (bandwidth and latency we do not have on 2 cores). A SQLite file answers a
PIN in microseconds and never leaves the box, which also means a client's lead
list never becomes somebody else's query log.

Why it degrades *honestly*: a wrong lat/lng on a map is worse than an empty map,
because a human will act on it. When the file is missing, or a PIN/city/state is
not in it, the result says so (level ``unknown``, no coordinates) and the caller
writes no coordinates rather than approximations.

Resolution levels, highest confidence first:

* ``pin_exact`` (95) -- the exact 6-digit PIN row in ``pins``.
* ``city`` (70) -- a city/district name matched against ``district_centroids``
  (or a PIN head-post locality) after normalisation + alias resolution. This is
  a district/city centre, never an address; the level says so.
* ``state`` (50) -- only a state was usable; coordinates are the mean of that
  state's district centroids *present in this file*. Derived, coarse, and
  labelled as such -- useful for a heat bucket, useless as an address.
* ``unknown`` (0) -- nothing matched. ``lat``/``lng`` stay ``None``. Never guess.

Coverage honesty: the shipped ``geodata/pins.sqlite3`` is a 49-PIN / 49-district
seed, not the ~19k-row national file the original design assumed. Exact hits in
it are served (``health()`` reports ``partial: true`` + the row count so the
gap is visible), and everything outside those 49 pins/districts resolves only
if the city/state alias tables land on a seeded row. The tables below are
renames of the *same* city (Bombay == Mumbai), never neighbour-city guesses
(Secunderabad is not silently folded into Hyderabad).
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Final, Mapping

from collectors import validate
from collectors.provenance import SourceTier

#: Env-provided path. Nothing here guesses a location: a silently wrong database
#: is worse than a loud missing one.
PIN_DB_ENV: Final[str] = "KALKI_PIN_DB_PATH"
DEFAULT_PIN_DB: Final[str] = "/var/lib/kalki/geodata/pins.sqlite3"

#: Fallback locations tried, in order, when the configured path does not exist.
#: The worker compose env historically pointed at ``india_pin.sqlite`` while the
#: mounted file is ``pins.sqlite3``; serving "missing" forever for a typo was
#: indistinguishable from an honestly absent index. Every candidate actually
#: opened is reported by ``health()``.
PIN_DB_CANDIDATES: Final[tuple[str, ...]] = (
    "/var/lib/kalki/geodata/pins.sqlite3",
    "/var/lib/kalki/geodata/india_pins.sqlite3",
    "/var/lib/kalki/geodata/india_pin.sqlite",
    "/var/lib/kalki/geo/india_pins.sqlite3",
    "/var/lib/kalki/geo/pins.sqlite3",
    "/opt/kalki/geodata/pins.sqlite3",
)

#: Row count of the full national dataset this file is shaped like. Used only
#: for health reporting (``partial``), never to refuse an exact hit: the shipped
#: seed is deliberately far below it, and refusing its 49 known-good PINs made
#: the map empty for no accuracy gain.
EXPECTED_MIN_ROWS: Final[int] = 15000

# --------------------------------------------------------------------------- #
# resolution levels + confidence
# --------------------------------------------------------------------------- #

LEVEL_PIN_EXACT: Final[str] = "pin_exact"
LEVEL_CITY: Final[str] = "city"
LEVEL_STATE: Final[str] = "state"
LEVEL_UNKNOWN: Final[str] = "unknown"

#: Highest first. ``city`` equals the ``cross_match`` base confidence in
#: ``collectors.provenance`` (a district centroid is a cross-match, not an
#: address); ``pin_exact`` equals the ``official_gov`` base.
CONFIDENCE_BY_LEVEL: Final[Mapping[str, int]] = {
    LEVEL_PIN_EXACT: 95,
    LEVEL_CITY: 70,
    LEVEL_STATE: 50,
    LEVEL_UNKNOWN: 0,
}

#: The ordering the levels must keep, independent of the numbers above.
LEVEL_ORDER: Final[tuple[str, ...]] = (LEVEL_PIN_EXACT, LEVEL_CITY, LEVEL_STATE, LEVEL_UNKNOWN)


@dataclass(frozen=True, slots=True)
class GeocodeResult:
    """One resolution attempt. ``unknown`` carries no coordinates, ever."""

    level: str = LEVEL_UNKNOWN
    confidence: int = 0
    lat: float | None = None
    lng: float | None = None
    city: str | None = None
    state: str | None = None
    pin_code: str | None = None
    source: str = ""

    @property
    def resolved(self) -> bool:
        return self.lat is not None and self.lng is not None and self.level != LEVEL_UNKNOWN


# --------------------------------------------------------------------------- #
# place-name normalisation (pure, deterministic, no I/O)
# --------------------------------------------------------------------------- #

_PIN_IN_TEXT_RE: Final = re.compile(r"\b([1-9][0-9]{5})\b")
_NON_ALNUM_RE: Final = re.compile(r"[^a-z0-9]+")

#: Generic words that wrap a place name in scraped text ("Pune District",
#: "Dist. Pune", "Bangalore City"). Stripped from the *key* only; display
#: labels keep the caller's spelling.
_GENERIC_TOKENS: Final[frozenset[str]] = frozenset({"district", "dist", "distt", "city"})
#: District-name suffixes whose removal yields the city people actually type
#: ("Kanpur Nagar" -> "kanpur", "Bengaluru Urban" -> "bengaluru").
_DISTRICT_SUFFIX_TOKENS: Final[tuple[str, ...]] = ("nagar", "urban", "metropolitan", "suburban")

CANONICAL_STATES: Final[tuple[str, ...]] = (
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa",
    "Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala",
    "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya", "Mizoram", "Nagaland",
    "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura",
    "Uttar Pradesh", "Uttarakhand", "West Bengal",
    "Andaman and Nicobar Islands", "Chandigarh", "Dadra and Nagar Haveli and Daman and Diu",
    "Delhi", "Jammu & Kashmir", "Ladakh", "Lakshadweep", "Puducherry",
)

def normalize_place_key(value: Any) -> str:
    """Lowercase, punctuation-as-space, collapsed whitespace. The lookup key.

    ``"Dist.  Pune,"`` -> ``"dist pune"``; ``"Jammu & Kashmir"`` ->
    ``"jammu kashmir"``. Display names are never rebuilt from this -- the index
    keeps the file's own spelling for anything it returns.
    """
    if value is None:
        return ""
    return _collapse(_NON_ALNUM_RE.sub(" ", str(value).lower()))


def _collapse(text: str) -> str:
    return " ".join(text.split())


#: Aliases by normalised key. Values are normalised keys of the *same* city's
#: current name. Renames only -- a different-but-nearby city is not an alias.
CITY_ALIASES: Final[Mapping[str, str]] = {
    "bombay": "mumbai",
    "bangalore": "bengaluru",
    "banglore": "bengaluru",
    "madras": "chennai",
    "calcutta": "kolkata",
    "poona": "pune",
    "baroda": "vadodara",
    "mysore": "mysuru",
    "gurgaon": "gurugram",
    "cochin": "kochi",
    "panjim": "panaji",
    "trivandrum": "thiruvananthapuram",
    "vizag": "visakhapatnam",
    "benaras": "varanasi",
    "banaras": "varanasi",
    "allahabad": "prayagraj",
    "delhi": "new delhi",
}

#: Normalised-key / abbreviation -> canonical state display name.
STATE_ALIASES: Final[Mapping[str, str]] = {
    "orissa": "Odisha",
    "uttaranchal": "Uttarakhand",
    "jammu and kashmir": "Jammu & Kashmir",
    "mh": "Maharashtra",
    "ka": "Karnataka",
    "tn": "Tamil Nadu",
    "dl": "Delhi",
    "up": "Uttar Pradesh",
    "wb": "West Bengal",
    "gj": "Gujarat",
    "rj": "Rajasthan",
    "mp": "Madhya Pradesh",
    "ap": "Andhra Pradesh",
    "ts": "Telangana",
    "kl": "Kerala",
    "hr": "Haryana",
    "pb": "Punjab",
    "br": "Bihar",
    "jh": "Jharkhand",
    "od": "Odisha",
    "or": "Odisha",
    "as": "Assam",
    "cg": "Chhattisgarh",
    "ga": "Goa",
    "hp": "Himachal Pradesh",
    "jk": "Jammu & Kashmir",
    "uk": "Uttarakhand",
    "ut": "Uttarakhand",
    "an": "Andaman and Nicobar Islands",
    "ch": "Chandigarh",
    "py": "Puducherry",
    "ld": "Lakshadweep",
    "ml": "Meghalaya",
    "mn": "Manipur",
    "mz": "Mizoram",
    "nl": "Nagaland",
    "ar": "Arunachal Pradesh",
    "sk": "Sikkim",
    "tr": "Tripura",
}

#: Normalised state key -> display name. Keys are ``normalize_place_key``
#: output, so "Jammu & Kashmir", "Jammu and Kashmir" and "jammu kashmir"
#: are one key even though the spellings differ.
STATE_BY_KEY: Final[Mapping[str, str]] = {
    normalize_place_key(name): name for name in CANONICAL_STATES
}


def canonical_state_key(value: Any) -> str:
    """Normalised canonical state key for a raw state string, or ``""``."""
    key = normalize_place_key(value)
    if not key:
        return ""
    if key in STATE_BY_KEY:
        return key
    alias = STATE_ALIASES.get(key)
    return normalize_place_key(alias) if alias else ""


def canonical_state_name(value: Any) -> str | None:
    key = canonical_state_key(value)
    return STATE_BY_KEY.get(key) if key else None


def canonical_city_key(city_key: str) -> str:
    """Apply the rename table to an already-normalised city key."""
    return CITY_ALIASES.get(city_key, city_key)


def extract_pin_code(value: Any) -> str | None:
    """First plausible Indian PIN embedded in free text, else ``None``."""
    if value is None:
        return None
    match = _PIN_IN_TEXT_RE.search(str(value))
    return match.group(1) if match else None


@dataclass(frozen=True, slots=True)
class ParsedPlace:
    city_label: str = ""
    city_key: str = ""
    state_label: str = ""
    state_key: str = ""
    pin_code: str | None = None


def _strip_pin(text: str) -> str:
    return _collapse(_PIN_IN_TEXT_RE.sub(" ", text))


def _strip_generic_edges(label: str) -> str:
    """Drop leading/trailing generic wrappers from a display label."""
    words = label.split()
    while words and normalize_place_key(words[0]) in _GENERIC_TOKENS:
        words.pop(0)
    while words and normalize_place_key(words[-1]) in _GENERIC_TOKENS:
        words.pop()
    return " ".join(words)


def parse_place(city: Any = None, state: Any = None) -> ParsedPlace:
    """Split scraped ``city``/``state`` cells into (city, state, pin) candidates.

    Handles, deterministically: ``"Pune, Maharashtra"``, ``"Pune, MH"``,
    ``"Dist. Pune, Maharashtra"``, ``"Pune District"``, ``"Mumbai 400001"``
    and ``"Maharashtra, India"`` in the state column. An explicit state column
    wins over a state parsed out of the city string. Anything unrecognised is
    returned as the city key and simply will not match the index -- parsing
    never invents a place.
    """
    pin = extract_pin_code(city) or extract_pin_code(state)

    # -- state column: first segment that is a known state wins -------------
    state_label = ""
    state_key = ""
    if state:
        for segment in re.split(r"[,;]", str(state)):
            cleaned = _strip_pin(segment).strip()
            if not cleaned or normalize_place_key(cleaned) == "india":
                continue
            key = canonical_state_key(cleaned)
            if key:
                state_label, state_key = STATE_BY_KEY[key], key
                break
            if not state_label:
                state_label = cleaned  # keep caller's words; lookup will miss honestly

    # -- city column: drop pin, drop trailing state/country segments --------
    city_label = ""
    if city:
        segments = [_strip_pin(s).strip(" \t-") for s in re.split(r"[,;]", str(city))]
        segments = [s for s in segments if s and normalize_place_key(s) != "india"]
        # A trailing segment that names a state is metadata, not the city.
        while segments:
            if len(segments) == 1 and canonical_city_key(normalize_place_key(segments[-1])) != normalize_place_key(segments[-1]):
                break  # lone "Delhi" is a city with a rename alias, not just its UT
            key = canonical_state_key(segments[-1])
            if not key:
                break
            if not state_key:
                state_label, state_key = STATE_BY_KEY[key], key
            segments.pop()
        if segments:
            city_label = _strip_generic_edges(_collapse(segments[0]))
        # "Maharashtra" typed into the city column alone is a state, not a city.
        # ("Delhi" is both a UT and a city -- its rename alias keeps it a city.)
        if city_label and not state_key:
            key = canonical_state_key(city_label)
            if (key and canonical_city_key(normalize_place_key(city_label)) == normalize_place_key(city_label)
                    and len(segments) == 1 and normalize_place_key(segments[0]) == key):
                state_label, state_key = STATE_BY_KEY[key], key
                city_label = ""
    return ParsedPlace(
        city_label=city_label,
        city_key=normalize_place_key(city_label),
        state_label=state_label,
        state_key=state_key,
        pin_code=pin,
    )


def _valid_pin(value: Any) -> str | None:
    try:
        return validate.pin_code(value)
    except (validate.UnsafeInput, TypeError, ValueError):
        return extract_pin_code(value)


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #


class GeocodeUnavailable(RuntimeError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"pin geocoder unavailable: {reason}")


@dataclass(frozen=True, slots=True)
class PinRecord:
    pin_code: str
    lat: float
    lng: float
    head_post: str
    district: str
    state: str
    region: str | None = None
    #: How we got the coordinates. ``official_gov`` = exact PIN row from the
    #: postal dataset. ``cross_match`` = district centroid, i.e. we are honest
    #: that the pin itself was unknown. Never promoted.
    source_tier: SourceTier = SourceTier.OFFICIAL_GOV
    confidence: int = 95

    def as_entity_columns(self) -> dict[str, Any]:
        return {
            "pin_code": self.pin_code,
            "lat": self.lat,
            "lng": self.lng,
            "district": self.district,
            "state": self.state,
        }


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pins (
    pin_code   TEXT PRIMARY KEY,
    head_post  TEXT NOT NULL,
    district   TEXT NOT NULL,
    state      TEXT NOT NULL,
    region     TEXT,
    lat        REAL NOT NULL,
    lng        REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS district_centroids (
    district TEXT PRIMARY KEY,
    state    TEXT NOT NULL,
    lat      REAL NOT NULL,
    lng      REAL NOT NULL
);
"""

_HEAD_POST_SUFFIXES: Final[tuple[str, ...]] = ("gpo", "ho", "so", "bo")


def _head_post_city(head_post: str) -> str:
    """``"Noida Sector 19"``/``"Mumbai GPO"`` -> display city candidate."""
    words = [w for w in str(head_post).split() if w]
    while words and normalize_place_key(words[-1]) in _HEAD_POST_SUFFIXES:
        words.pop()
    # Trailing sector/ward numbers name a locality inside the city, not the city.
    while words and words[-1].isdigit():
        words.pop()
    if words and normalize_place_key(words[-1]) == "sector":
        words.pop()
        while words and words[-1].isdigit():
            words.pop()
    return " ".join(words)


@dataclass(frozen=True, slots=True)
class _PlaceEntry:
    lat: float
    lng: float
    city: str
    state: str
    source: str


# --------------------------------------------------------------------------- #
# the index
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class PinIndex:
    """One read-only connection per worker process, guarded by a lock.

    sqlite3's default check_same_thread would forbid reuse across the threadpool;
    serialising access is cheaper than one handle per job and, at ~20k rows, the
    file never becomes a contention point. City/state indexes are derived from
    the same file in memory on open (sorted, first-wins), never stored back.
    """

    path: str = ""
    _conn: sqlite3.Connection | None = field(default=None, repr=False)
    _lock: Any = field(default_factory=threading.Lock, repr=False)
    _by_key: dict[str, _PlaceEntry] = field(default_factory=dict, repr=False)
    _by_key_state: dict[tuple[str, str], _PlaceEntry] = field(default_factory=dict, repr=False)
    _state_entries: dict[str, _PlaceEntry] = field(default_factory=dict, repr=False)
    _distinct_districts: int = 0
    row_count: int = 0
    status: str = "uninitialised"
    error: str = ""
    #: The file actually opened (may be a fallback candidate); see health().
    active_path: str = ""

    def __post_init__(self) -> None:
        self.path = self.path or os.environ.get(PIN_DB_ENV, "") or DEFAULT_PIN_DB

    # -- lifecycle ---------------------------------------------------------- #

    def _candidate_paths(self) -> list[str]:
        seen: list[str] = []
        for candidate in (self.path, *PIN_DB_CANDIDATES):
            if candidate and candidate not in seen:
                seen.append(candidate)
        return seen

    def open(self, *, create_missing: bool = False) -> bool:
        """Load the index. Returns False (and records why) instead of raising."""
        with self._lock:
            if self._conn is not None:
                return self.status in ("ready", "partial")
            chosen = next((p for p in self._candidate_paths() if os.path.exists(p)), "")
            exists = bool(chosen)
            if not exists and not create_missing:
                self.status = "missing"
                self.error = "database file not present"
                return False
            path = chosen or self.path
            try:
                uri = f"file:{path}?mode={'rw' if not exists else 'ro'}"
                conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                if not exists:
                    conn.executescript(_SCHEMA_SQL)
                    conn.commit()
                row = conn.execute("SELECT COUNT(*) AS n FROM pins").fetchone()
                self.row_count = int(row["n"]) if row else 0
                self._conn = conn
                self.active_path = path
                self._build_indexes()
                # A seed file far below EXPECTED_MIN_ROWS is partial coverage,
                # not corruption: serve its exact rows, say so in health().
                self.status = "ready" if self.row_count >= EXPECTED_MIN_ROWS else "partial"
                self.error = ""
                return True
            except sqlite3.Error as exc:
                self.status = "error"
                self.error = type(exc).__name__
                self._conn = None
                return False

    def _build_indexes(self) -> None:
        """Derive city/state indexes. Caller holds the lock and owns ``_conn``."""
        assert self._conn is not None
        self._by_key, self._by_key_state, self._state_entries = {}, {}, {}
        state_sums: dict[str, list[Any]] = {}

        def add(city_label: str, state_label: str, lat: float, lng: float, source: str,
                override: bool = False) -> None:
            entry = _PlaceEntry(lat=float(lat), lng=float(lng), city=city_label,
                                state=state_label, source=source)
            state_key = canonical_state_key(state_label) or normalize_place_key(state_label)
            keys = {normalize_place_key(city_label)}
            # "Kanpur Nagar" is also entered as "kanpur": progressive suffix removal.
            words = city_label.split()
            while words and normalize_place_key(words[-1]) in _DISTRICT_SUFFIX_TOKENS:
                words.pop()
                if words:
                    keys.add(normalize_place_key(" ".join(words)))
            for key in keys:
                if not key:
                    continue
                if override:
                    self._by_key_state[(key, state_key)] = entry
                    self._by_key[key] = entry
                else:
                    self._by_key_state.setdefault((key, state_key), entry)
                    self._by_key.setdefault(key, entry)

        try:
            centroids = self._conn.execute(
                "SELECT district, state, lat, lng FROM district_centroids ORDER BY state, district"
            ).fetchall()
        except sqlite3.Error:
            centroids = []
        self._distinct_districts = len(centroids)
        for row in centroids:
            add(str(row["district"]), str(row["state"]), float(row["lat"]), float(row["lng"]),
                f"district_centroids:{row['district']}")
            state_key = canonical_state_key(row["state"]) or normalize_place_key(row["state"])
            acc = state_sums.setdefault(state_key, [0.0, 0.0, 0, str(row["state"])])
            acc[0] += float(row["lat"]); acc[1] += float(row["lng"]); acc[2] += 1

        try:
            pins = self._conn.execute(
                "SELECT pin_code, head_post, district, state, lat, lng FROM pins ORDER BY pin_code"
            ).fetchall()
        except sqlite3.Error:
            pins = []
        for row in pins:
            if str(row["district"]):
                add(str(row["district"]), str(row["state"]), float(row["lat"]), float(row["lng"]),
                    f"pins:{row['pin_code']}")
            head_city = _head_post_city(str(row["head_post"]))
            if head_city:
                add(head_city, str(row["state"]), float(row["lat"]), float(row["lng"]),
                    f"pins:{row['pin_code']}")

        # Robust district centres override the stored centroid (added
        # first-wins above): the median pin coordinate resists the outlier
        # pins that skew a mean centroid by tens of kilometres.
        import statistics as _statistics

        _district_pts: dict[str, list[tuple[float, float, str]]] = {}
        for _row in pins:
            _d = str(_row["district"] or "").strip()
            if not _d or _row["lat"] is None or _row["lng"] is None:
                continue
            _la, _ln = float(_row["lat"]), float(_row["lng"])
            if 5 < _la < 40 and 65 < _ln < 100:
                _district_pts.setdefault(_d, []).append((_la, _ln, str(_row["state"] or "")))
        for _d, _pts in _district_pts.items():
            _modal_state = max((p[2] for p in _pts), key=lambda s: sum(1 for p in _pts if p[2] == s))
            add(_d, _modal_state,
                _statistics.median(p[0] for p in _pts),
                _statistics.median(p[1] for p in _pts),
                f"district_median:{_d}", override=True)

        for state_key, (sum_lat, sum_lng, n, label) in sorted(state_sums.items()):
            self._state_entries[state_key] = _PlaceEntry(
                lat=sum_lat / n, lng=sum_lng / n, city="", state=label,
                source=f"state_mean:{label}",
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._by_key, self._by_key_state, self._state_entries = {}, {}, {}
            self.status = "closed"

    # -- queries ------------------------------------------------------------ #

    def resolve(self, pin: Any) -> PinRecord | None:
        """Exact PIN lookup. ``None`` means "we do not know", never "close enough"."""
        code = _valid_pin(pin)
        if code is None or not self.open():
            return None
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT pin_code, head_post, district, state, region, lat, lng "
                "FROM pins WHERE pin_code = ?",
                (code,),
            ).fetchone()
        if row is None:
            return None
        return PinRecord(
            pin_code=str(row["pin_code"]),
            lat=float(row["lat"]),
            lng=float(row["lng"]),
            head_post=str(row["head_post"]),
            district=str(row["district"]),
            state=str(row["state"]),
            region=str(row["region"]) if row["region"] else None,
        )

    def lookup_city(self, city: Any, state: Any = None) -> GeocodeResult | None:
        """City/district centroid after normalisation + aliases, else ``None``."""
        if not self.open():
            return None
        parsed = parse_place(city, state)
        if not parsed.city_key:
            return None
        keys = [parsed.city_key]
        aliased = canonical_city_key(parsed.city_key)
        if aliased != parsed.city_key:
            keys.append(aliased)
        with self._lock:
            entry = None
            if parsed.state_key:
                for key in keys:
                    entry = self._by_key_state.get((key, parsed.state_key))
                    if entry is not None:
                        break
            if entry is None:
                for key in keys:
                    entry = self._by_key.get(key)
                    if entry is not None:
                        break
        if entry is None:
            return None
        return GeocodeResult(level=LEVEL_CITY, confidence=CONFIDENCE_BY_LEVEL[LEVEL_CITY],
                             lat=entry.lat, lng=entry.lng, city=entry.city or None,
                             state=entry.state or None, source=entry.source)

    def lookup_state(self, state: Any) -> GeocodeResult | None:
        """State-level mean of seeded district centroids, else ``None``."""
        if not self.open():
            return None
        key = canonical_state_key(state) or normalize_place_key(state)
        if not key:
            return None
        with self._lock:
            entry = self._state_entries.get(key)
        if entry is None:
            return None
        return GeocodeResult(level=LEVEL_STATE, confidence=CONFIDENCE_BY_LEVEL[LEVEL_STATE],
                             lat=entry.lat, lng=entry.lng, city=None,
                             state=entry.state or None, source=entry.source)

    def resolve_location(self, pin_code: Any = None, city: Any = None,
                         state: Any = None) -> GeocodeResult:
        """``pin_exact`` > ``city`` > ``state`` > ``unknown`` for this index."""
        return resolve_location(pin_code=pin_code, city=city, state=state, index=self)

    def centroid_for(self, district: Any, state: Any = "") -> PinRecord | None:
        """District centroid, explicitly stamped ``cross_match``.

        Used when a lead named a district but no PIN. Coordinates at district
        resolution are genuinely useful for a map and genuinely not an address, so
        the evidence class has to carry that difference.
        """
        hit = self.lookup_city(district, state)
        if hit is None:
            return None
        from collectors.provenance import compute_confidence

        return PinRecord(
            pin_code="",
            lat=float(hit.lat or 0.0),
            lng=float(hit.lng or 0.0),
            head_post="",
            district=hit.city or "",
            state=hit.state or "",
            source_tier=SourceTier.CROSS_MATCH,
            confidence=compute_confidence(SourceTier.CROSS_MATCH),
        )

    def nearest_pin(self, pin: Any, limit: int = 5) -> list[PinRecord]:
        """PIN-adjacency walk (numeric neighbours) for a not-found code.

        A mis-keyed last digit is the common failure; neighbours within ±5 that do
        exist are offered as *candidates* only. Callers must not write them without
        an explicit confirmation, which is why this returns a list, not a PinRecord.
        """
        code = _valid_pin(pin)
        if code is None:
            return []
        n = int(code)
        out: list[PinRecord] = []
        for offset in range(-limit, limit + 1):
            if offset == 0:
                continue
            candidate = self.resolve(str(n + offset).zfill(6))
            if candidate is not None:
                out.append(candidate)
        return out

    def health(self) -> Mapping[str, Any]:
        with self._lock:
            partial = 0 < self.row_count < EXPECTED_MIN_ROWS
            return {
                "status": self.status,
                "rows": self.row_count,
                "districts": self._distinct_districts,
                "cities_indexed": len(self._by_key),
                "states_indexed": len(self._state_entries),
                "expected_min_rows": EXPECTED_MIN_ROWS,
                "partial": partial,
                "error": self.error,
                "path": self.active_path or self.path,
                "path_present": bool(self.active_path
                                     or next((p for p in self._candidate_paths()
                                              if os.path.exists(p)), "")),
            }


def resolve_location(pin_code: Any = None, city: Any = None, state: Any = None,
                     index: Any = None) -> GeocodeResult:
    """Resolve one place, best level first. Pure given ``index`` (no I/O beyond it).

    ``index`` is any object with ``resolve(pin)``, ``lookup_city(city, state)``
    and ``lookup_state(state)`` -- :class:`PinIndex` in production, a two-method
    stub in tests. Unknown is a result, not an exception, and carries no
    coordinates: callers must leave lat/lng null for it.
    """
    idx = index if index is not None else INDEX
    parsed = parse_place(city, state)
    pin = _valid_pin(pin_code) or parsed.pin_code
    if pin is not None:
        record = idx.resolve(pin) if hasattr(idx, "resolve") else None
        if record is not None:
            head_city = _head_post_city(str(record.head_post))
            return GeocodeResult(
                level=LEVEL_PIN_EXACT, confidence=CONFIDENCE_BY_LEVEL[LEVEL_PIN_EXACT],
                lat=float(record.lat), lng=float(record.lng),
                city=head_city or (str(record.district) or None),
                state=str(record.state) or None,
                pin_code=str(record.pin_code),
                source=f"pins:{record.pin_code}",
            )
    if parsed.city_key and hasattr(idx, "lookup_city"):
        hit = idx.lookup_city(parsed.city_label, parsed.state_label or None)
        if hit is not None and hit.resolved:
            return hit
    state_for_lookup = parsed.state_label or state
    if state_for_lookup and hasattr(idx, "lookup_state"):
        hit = idx.lookup_state(state_for_lookup)
        if hit is not None and hit.resolved:
            return GeocodeResult(level=LEVEL_STATE, confidence=hit.confidence,
                                 lat=hit.lat, lng=hit.lng, city=None, state=hit.state,
                                 pin_code=pin, source=hit.source)
    return GeocodeResult(level=LEVEL_UNKNOWN, confidence=0, pin_code=pin)


#: Process-wide handle. The worker calls ``health()`` in canary_probe and reports
#: it; nothing else needs to know the path.
INDEX = PinIndex()
