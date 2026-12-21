"""The local India PIN geocoder: a ~19k-row SQLite file, read-only, no network.

Why local: the alternatives are a licensed commercial geocoding API per lead (a
per-row cost we do not pass on to a client) or an outbound request per enrichment
hop (bandwidth and latency we do not have on 2 cores). A 4 MB SQLite file answers
a PIN in microseconds and never leaves the box, which also means a client's lead
list never becomes somebody else's query log.

Why it degrades *honestly*: a wrong lat/lng on a map is worse than an empty map,
because a human will act on it. When the file is missing, or a PIN is not in it,
the result says so and the caller writes no coordinates rather than approximations.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Final, Mapping

from collectors import validate
from collectors.provenance import SourceTier

#: Env-provided path. Nothing here guesses a location: a silently wrong database
#: is worse than a loud missing one.
PIN_DB_ENV: Final[str] = "KALKI_PIN_DB_PATH"
DEFAULT_PIN_DB: Final[str] = "/var/lib/kalki/geo/india_pins.sqlite3"

#: Expected row count of the shipped dataset. Used only as a sanity check on load:
#: a truncated scp of the file otherwise presents as "PIN not found" for most of
#: India, which is indistinguishable from reality and therefore poisonous.
EXPECTED_MIN_ROWS: Final[int] = 15000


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


@dataclass(slots=True)
class PinIndex:
    """One read-only connection per worker process, guarded by a lock.

    sqlite3's default check_same_thread would forbid reuse across the threadpool;
    serialising access is cheaper than one handle per job and, at ~20k rows, the
    file never becomes a contention point.
    """

    path: str = ""
    _conn: sqlite3.Connection | None = None
    _lock: Any = field(default_factory=threading.Lock)
    row_count: int = 0
    status: str = "uninitialised"
    error: str = ""

    def __post_init__(self) -> None:
        self.path = self.path or os.environ.get(PIN_DB_ENV, "") or DEFAULT_PIN_DB

    # -- lifecycle ---------------------------------------------------------- #

    def open(self, *, create_missing: bool = False) -> bool:
        """Load the index. Returns False (and records why) instead of raising."""
        with self._lock:
            if self._conn is not None:
                return self.status == "ready"
            exists = os.path.exists(self.path)
            if not exists and not create_missing:
                self.status = "missing"
                self.error = "database file not present"
                return False
            try:
                uri = f"file:{self.path}?mode={'rw' if not exists else 'ro'}"
                conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                if not exists:
                    conn.executescript(_SCHEMA_SQL)
                    conn.commit()
                row = conn.execute("SELECT COUNT(*) AS n FROM pins").fetchone()
                self.row_count = int(row["n"]) if row else 0
                self._conn = conn
                self.status = "ready" if self.row_count >= EXPECTED_MIN_ROWS else "truncated"
                if self.status == "truncated":
                    self.error = f"only {self.row_count} rows, expected >={EXPECTED_MIN_ROWS}"
                return True
            except sqlite3.Error as exc:
                self.status = "error"
                self.error = type(exc).__name__
                self._conn = None
                return False

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self.status = "closed"

    # -- queries ------------------------------------------------------------ #

    def resolve(self, pin: Any) -> PinRecord | None:
        """Exact PIN lookup. ``None`` means "we do not know", never "close enough"."""
        try:
            code = validate.pin_code(pin)
        except validate.UnsafeInput:
            return None
        if not self.open():
            return None
        with self._lock:
            assert self._conn is not None
            if self.status == "truncated":
                # Refuse to serve a dataset we do not trust, rather than serve
                # confident-looking wrong coordinates for the 90% that is missing.
                return None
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

    def centroid_for(self, district: Any, state: Any = "") -> PinRecord | None:
        """District centroid, explicitly stamped ``cross_match``.

        Used when a lead named a district but no PIN. Coordinates at district
        resolution are genuinely useful for a map and genuinely not an address, so
        the evidence class has to carry that difference.
        """
        name = validate.free_text(district, max_len=60).strip().lower()
        if not name or not self.open():
            return None
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT district, state, lat, lng FROM district_centroids "
                "WHERE LOWER(district) = ? LIMIT 1",
                (name,),
            ).fetchone()
        if row is None:
            return None
        from collectors.provenance import compute_confidence

        return PinRecord(
            pin_code="",
            lat=float(row["lat"]),
            lng=float(row["lng"]),
            head_post="",
            district=str(row["district"]),
            state=str(row["state"]),
            source_tier=SourceTier.CROSS_MATCH,
            confidence=compute_confidence(SourceTier.CROSS_MATCH),
        )

    def nearest_pin(self, pin: Any, limit: int = 5) -> list[PinRecord]:
        """PIN-adjacency walk (numeric neighbours) for a not-found code.

        A mis-keyed last digit is the common failure; neighbours within ±5 that do
        exist are offered as *candidates* only. Callers must not write them without
        an explicit confirmation, which is why this returns a list, not a PinRecord.
        """
        try:
            code = validate.pin_code(pin)
        except validate.UnsafeInput:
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
        return {
            "status": self.status,
            "rows": self.row_count,
            "error": self.error,
            "path_present": bool(self.path) and os.path.exists(self.path),
        }


#: Process-wide handle. The worker calls ``health()`` in canary_probe and reports
#: it; nothing else needs to know the path.
INDEX = PinIndex()
