"""Polite SearXNG JSON client -- stdlib only.

Every request goes to the *self-hosted* SearXNG instance; this client never
talks to a result's target site.  It provides:

* request timeout,
* retry with exponential backoff on transient failures,
* per-request pacing (default: at least 2 seconds between request starts),
* a hard per-run request budget that even retries must respect,
* a polite, honest User-Agent,
* counters for ops (requests, retries, errors, unresponsive engines).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

DEFAULT_BASE_URL = "http://127.0.0.1:8888"
DEFAULT_USER_AGENT = (
    "kalki-discovery/0.1 (public-data OSINT; polite; +http://127.0.0.1:8888)"
)


class BudgetExhausted(RuntimeError):
    """Raised when the per-run request budget is used up."""


class SearxError(RuntimeError):
    """A failed SearXNG request; ``retryable`` marks transient failures."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def backoff_delay(attempt: int, base: float = 2.0, cap: float = 15.0) -> float:
    """Delay before retry number ``attempt`` (0-based): base, 2*base, 4*base..."""
    return min(cap, base * (2 ** attempt))


class Pacing:
    """Keeps request *starts* at least ``min_interval`` seconds apart.

    ``clock`` and ``sleep`` are injectable so the pacing math is unit-testable
    without real waiting.
    """

    def __init__(self, min_interval: float, clock=time.monotonic, sleep=time.sleep):
        self.min_interval = max(0.0, float(min_interval))
        self._clock = clock
        self._sleep = sleep
        self._last_start: float | None = None

    def wait(self) -> float:
        """Block until the next request may start; return seconds slept."""
        now = self._clock()
        slept = 0.0
        if self._last_start is not None:
            delay = self._last_start + self.min_interval - now
            if delay > 0:
                self._sleep(delay)
                slept = delay
                now = self._clock()
        self._last_start = now
        return slept


class SearxClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 30.0,
        min_interval: float = 2.0,
        max_retries: int = 2,
        backoff_base: float = 2.0,
        max_backoff: float = 15.0,
        budget: int = 40,
        user_agent: str = DEFAULT_USER_AGENT,
        clock=time.monotonic,
        sleep=time.sleep,
        transport=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self.user_agent = user_agent
        self._budget_initial = budget
        self._budget_left = budget
        self._pacing = Pacing(min_interval, clock=clock, sleep=sleep)
        self._sleep = sleep
        self._transport = transport  # test hook: callable(params) -> dict
        self.stats: Counter = Counter()
        self.unresponsive: Counter = Counter()

    # -- budget ---------------------------------------------------------
    @property
    def budget_left(self) -> int:
        return self._budget_left

    def _spend(self) -> None:
        if self._budget_left <= 0:
            raise BudgetExhausted(
                f"request budget of {self._budget_initial} exhausted for this run"
            )
        self._budget_left -= 1
        self.stats["requests"] += 1

    # -- public API ------------------------------------------------------
    def search(
        self,
        q: str,
        *,
        categories: str | None = None,
        engines: str | None = None,
        language: str | None = None,
        pageno: int = 1,
        time_range: str | None = None,
    ) -> dict:
        """Run one JSON search; returns the parsed response dict."""
        params: dict[str, str] = {"q": q, "format": "json"}
        if categories:
            params["categories"] = categories
        if engines:
            params["engines"] = engines
        if language:
            params["language"] = language
        if pageno > 1:
            params["pageno"] = str(pageno)
        if time_range:
            params["time_range"] = time_range

        last_error: SearxError | None = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                self.stats["retries"] += 1
                self._sleep(backoff_delay(attempt - 1, self.backoff_base, self.max_backoff))
            self._spend()
            self._pacing.wait()
            try:
                data = self._fetch(params)
            except SearxError as exc:
                self.stats["errors"] += 1
                if not exc.retryable or attempt == self.max_retries:
                    raise
                last_error = exc
                continue
            for name, reason in data.get("unresponsive_engines") or []:
                self.unresponsive[(name, str(reason))] += 1
            self.stats["ok"] += 1
            return data
        raise last_error  # pragma: no cover - loop always returns or raises

    # -- transport -------------------------------------------------------
    def _fetch(self, params: dict[str, str]) -> dict:
        if self._transport is not None:
            return self._transport(params)
        url = f"{self.base_url}/search?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code < 600
            raise SearxError(
                f"HTTP {exc.code} from SearXNG", status=exc.code, retryable=retryable
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SearxError(f"SearXNG unreachable: {exc}", retryable=True) from exc
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise SearxError("invalid JSON from SearXNG", retryable=True) from exc
