"""India PIN geocoder over a read-only SQLite file (~19k rows).

Why SQLite here: the table is static reference data, ~2 MB, queried by PIN prefix and by name
substring. Putting it in MariaDB would mean a second pool per request for data that never
changes, and putting it in the tenant schema would duplicate it 200 times.

Opened read-only (`mode=ro`) on a single thread-executor call: no writes are possible even if a
bug asks for one, and the connection is never shared across the event loop.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from typing import Any

log = logging.getLogger("kalki.geo")

PIN_RE = re.compile(r"^\d{6}$")
_QUERY_LIMITS = (1, 50)


class PinIndexStore:
    def __init__(self, path: str) -> None:
        self._path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._missing_logged = False

    @property
    def ready(self) -> bool:
        return self._conn is not None

    def open(self) -> bool:
        with self._lock:
            if self._conn is not None:
                return True
            if not os.path.isfile(self._path):
                if not self._missing_logged:
                    self._missing_logged = True
                    log.warning("pin index unavailable at %s — map resolves by count only", self._path)
                return False
            try:
                self._conn = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True, check_same_thread=False)
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA query_only=ON")
            except sqlite3.Error:
                log.warning("pin index could not be opened — map resolves by count only")
                self._conn = None
                return False
            return True

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def lookup(self, pin: str) -> dict[str, Any] | None:
        if not PIN_RE.fullmatch(pin or ""):
            return None
        if not self.open():
            return None
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT pin_code AS pin, head_post AS office, district, state, region, lat, lng "
            "FROM pins WHERE pin_code = ?", (pin,)).fetchone()
        return dict(row) if row else None

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        text = (query or "").strip()
        if len(text) < 2 or len(text) > 60:
            return []
        if not self.open():
            return []
        assert self._conn is not None
        capped = max(_QUERY_LIMITS[0], min(int(limit), _QUERY_LIMITS[1]))
        # LIKE with escaped wildcards: the pattern is built by us, the value is bound.
        escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self._conn.execute(
            "SELECT pin_code AS pin, head_post AS office, district, state, region, lat, lng "
            "FROM pins "
            "WHERE head_post LIKE ? ESCAPE '\\' OR district LIKE ? ESCAPE '\\' OR state LIKE ? ESCAPE '\\' "
            "ORDER BY pin_code LIMIT ?", (f"{escaped}%", f"{escaped}%", f"{escaped}%", capped)).fetchall()
        return [dict(r) for r in rows]


class EmptyPinIndex:
    """Used when the data file is not mounted: counts still work, names do not."""

    def __init__(self) -> None:
        self.opened = False

    @property
    def ready(self) -> bool:
        return False

    def lookup(self, pin: str) -> dict[str, Any] | None:
        return None

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        return []
