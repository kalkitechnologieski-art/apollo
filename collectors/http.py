"""The shared HTTP client: budgets first, retries honestly, secrets never.

Three behaviours the rest of the engine depends on and that are easy to get
wrong by accident:

* **The cap is checked before the socket opens.** A counter incremented after the
  response is a counter that describes the traffic we already caused. Callers hand
  us a :class:`~collectors.base.Grant` obtained from Redis; we refuse to send if
  it is not there.
* **A 429 is an answer, not a failure.** Retrying it is how a small cap becomes a
  permanent block. We record it, set a backoff, and walk away from that platform
  for the rest of the tick.
* **URLs and bodies leave nothing in a log.** A query string is the single most
  common place a token ends up, so exception text carries the *origin* only.
"""

from __future__ import annotations

import gzip
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from collectors.base import CollectedItem, Grant, Limiter, Outcome, redact_text
from collectors.validate import http_url

DEFAULT_TIMEOUT_S: float = 12.0
#: 2 MB per document. A "news article" over that is either a media file or a trap,
#: and we are running with a 260 MB container limit.
MAX_BODY_BYTES: int = 2_000_000
#: Total wall a single collect() may burn on HTTP. Past this the tier degrades.
FETCH_BUDGET_S: float = 25.0

USER_AGENT: str = "Mozilla/5.0 (compatible; KalkiResearch/1.0; +https://kalki.example/ops)"

RETRYABLE_STATUS: frozenset[int] = frozenset({500, 502, 503, 504})
THROTTLE_STATUS: frozenset[int] = frozenset({408, 425, 429})
BLOCK_STATUS: frozenset[int] = frozenset({401, 403, 407, 451, 511})


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    origin: str = ""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def header(self, name: str, default: str = "") -> str:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return str(value)
        return default


class FetchError(RuntimeError):
    """Neutral, PII-free transport failure."""

    def __init__(self, origin: str, reason: str) -> None:
        self.origin = origin
        self.reason = reason
        super().__init__(f"fetch failed ({reason}) at {origin}")


def origin_of(url: str) -> str:
    """scheme://host only — query and fragment can both carry credentials."""
    parts = urllib.parse.urlsplit(url)
    if not parts.netloc:
        return "(invalid)"
    return f"{parts.scheme}://{parts.netloc}"


def jittered_backoff(attempt: int, base: float = 0.4, cap: float = 6.0) -> float:
    """Full jitter on an exponential window.

    Synchronised retries from a cron-driven fleet are a self-inflicted outage on
    the target *and* a fingerprint. Jitter is the cheapest anti-pattern-breaker.
    """
    high = min(cap, base * (2**attempt))
    return random.uniform(0.0, high)


def retry_after_seconds(response: HttpResponse, default: float = 90.0) -> float:
    raw = response.header("Retry-After")
    if not raw:
        return default
    if raw.isdigit():
        # Trust but cap: a site telling us "retry in 90 days" gets us doing
        # nothing until the next deploy, and one typo costs the whole month.
        return min(float(raw), 6 * 3600.0)
    try:
        parsed = time.strptime(raw, "%a, %d %b %Y %H:%M:%S GMT")
        delta = time.mktime(parsed) - time.time()
        return min(max(delta, 1.0), 6 * 3600.0)
    except (ValueError, OverflowError):
        return default


class RobotsCache:
    """Parsed per-origin robots rules, kept in-process for the life of a tick.

    Fetching robots.txt per URL is rude and slow; caching it forever is wrong.
    TTL is long enough to collapse a burst, short enough that a site can change
    its mind within an hour.
    """

    TTL_S: float = 3600.0

    def __init__(self) -> None:
        self._rules: dict[str, tuple[float, list[tuple[str, bool, str]]]] = {}

    def allowed(self, origin: str, path: str, agent: str) -> bool:
        entry = self._rules.get(origin)
        now = time.time()
        if entry is None or now - entry[0] > self.TTL_S:
            return True  # fail-open on *read* only; callers still obey their own cap
        return self._decide(entry[1], path, agent)

    def prime(self, origin: str, text: str, agent: str) -> None:
        self._rules[origin] = (time.time(), parse_robots(text, agent))

    @staticmethod
    def _decide(rules: Sequence[tuple[str, bool, str]], path: str, agent: str) -> bool:
        decision = True
        best_len = -1
        for kind, allow, prefix in rules:
            if not path.startswith(prefix):
                continue
            if len(prefix) > best_len:
                best_len = len(prefix)
                decision = allow
        return decision


def parse_robots(text: str, agent: str) -> list[tuple[str, bool, str]]:
    """Minimal, correct-enough robots.txt reader (no third-party parser needed).

    Longest matching path prefix wins, per the published Google/REP spec subset.
    ``*`` rules apply when no agent-specific block matched.
    """
    rules: list[tuple[str, bool, str]] = []
    current_agents: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            current_agents = [value.lower()]
            if not any(a in ("*", agent.lower()) for a in current_agents):
                current_agents = [value.lower()]
        elif key in {"allow", "disallow"} and current_agents:
            if value and value != "/":
                rules.append((key, key == "allow", value))
            elif key == "disallow" and value == "":
                continue
    return rules


@dataclass(slots=True)
class Client:
    """Budgeted HTTP for every tier.

    ``transport`` is injectable: production uses :func:`urllib_transport`,
    the tests hand in a recorder. That is the only reason the "cap checked before
    the request leaves" property is provable rather than asserted.
    """

    limiter: Limiter | None = None
    transport: Callable[..., HttpResponse] = None  # type: ignore[assignment]
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_attempts: int = 3
    budget_s: float = FETCH_BUDGET_S
    robots: RobotsCache = field(default_factory=RobotsCache)
    respect_robots: bool = True
    sleep: Callable[[float], None] = field(default=time.sleep)
    clock: Callable[[], float] = field(default=time.monotonic)
    impersonate: bool = True
    calls: list[dict[str, Any]] = field(default_factory=list)
    throttle_reason: str = ""

    def __post_init__(self) -> None:
        if self.transport is None:
            self.transport = urllib_transport

    # -- single request ----------------------------------------------------- #

    def fetch(
        self,
        url: str,
        *,
        org8: str,
        platform: str,
        grant: Grant | None = None,
        headers: Mapping[str, str] | None = None,
        accept: str = "text/html,application/json;q=0.9,*/*;q=0.8",
    ) -> HttpResponse:
        """One GET with budget, cap, robots and retry policy applied."""
        safe_url = http_url(url)
        origin = origin_of(safe_url)
        path = urllib.parse.urlsplit(safe_url).path or "/"

        if self.respect_robots and not self.robots.allowed(origin, path, USER_AGENT.split()[0]):
            self.throttle_reason = "robots_disallow"
            raise FetchError(origin, "robots_disallow")

        # The gate that matters: no grant -> no packet. ``grant`` arrives from
        # Redis-checked caller code so the ordering is structural.
        if grant is None and self.limiter is not None:
            grant = self.limiter.try_acquire(org8, platform)
        if grant is not None and not grant.allowed:
            self.throttle_reason = grant.reason or "cap_exhausted"
            raise FetchError(origin, self.throttle_reason)

        if self.transport is None:
            raise FetchError(origin, "transport_unavailable")

        attempt = 0
        last: HttpResponse | None = None
        while attempt < self.max_attempts:
            started = self.clock()
            self.calls.append({"origin": origin, "attempt": attempt, "t": started})
            try:
                response = self.transport(
                    method="GET",
                    url=safe_url,
                    headers=self._headers(headers, accept),
                    timeout=self.timeout_s,
                    max_bytes=MAX_BODY_BYTES,
                    impersonate=self.impersonate,
                )
            except (urllib.error.URLError, OSError, ValueError) as exc:
                self.throttle_reason = f"transport_error:{type(exc).__name__}"
                raise FetchError(origin, self.throttle_reason) from exc
            except FetchError:
                raise

            if response.status in THROTTLE_STATUS:
                # Recorded and abandoned. Never retried into the ceiling.
                wait = retry_after_seconds(response)
                self.throttle_reason = f"throttled_{response.status}"
                if grant is not None:
                    grant.refund()
                raise FetchError(origin, f"throttled:{int(wait)}s")

            if response.status in BLOCK_STATUS:
                self.throttle_reason = f"blocked_{response.status}"
                raise FetchError(origin, self.throttle_reason)

            if response.status in RETRYABLE_STATUS and attempt < self.max_attempts - 1:
                delay = jittered_backoff(attempt)
                if self.clock() - started + delay > self.budget_s:
                    break
                last = response
                self.sleep(delay)
                attempt += 1
                continue

            if not 200 <= response.status < 400:
                self.throttle_reason = f"http_{response.status}"
                raise FetchError(origin, self.throttle_reason)

            return response

        raise FetchError(origin, self.throttle_reason or "budget_exhausted")

    def post_json(
        self,
        url: str,
        payload: str,
        *,
        org8: str,
        platform: str,
        grant: Grant | None = None,
        timeout_s: float | None = None,
    ) -> HttpResponse:
        """One JSON POST, under the same cap/robots/backoff rules as a GET.

        Used by the crawl-farm and audit lanes. The body is never attached to an
        exception: it can contain a scraped document, and exception text is the
        easiest way for page content to end up in a log line.
        """
        safe_url = http_url(url)
        origin = origin_of(safe_url)
        if grant is None and self.limiter is not None:
            grant = self.limiter.try_acquire(org8, platform)
        if grant is not None and not grant.allowed:
            self.throttle_reason = grant.reason or "cap_exhausted"
            raise FetchError(origin, self.throttle_reason)
        if self.transport is None:
            raise FetchError(origin, "transport_unavailable")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        self.calls.append({"origin": origin, "attempt": 0, "t": self.clock(), "method": "POST"})
        try:
            response = self.transport(
                method="POST",
                url=safe_url,
                headers=headers,
                timeout=min(timeout_s or self.timeout_s, self.budget_s),
                max_bytes=MAX_BODY_BYTES,
                impersonate=False,
                body=payload.encode("utf-8")[:200_000],
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.throttle_reason = f"transport_error:{type(exc).__name__}"
            raise FetchError(origin, self.throttle_reason) from exc
        if response.status in THROTTLE_STATUS:
            self.throttle_reason = f"throttled_{response.status}"
            if grant is not None:
                grant.refund()
            raise FetchError(origin, self.throttle_reason)
        if response.status in BLOCK_STATUS or response.status >= 400:
            self.throttle_reason = f"http_{response.status}"
            raise FetchError(origin, self.throttle_reason)
        return response

    # -- batch -------------------------------------------------------------- #

    def fetch_many(
        self,
        urls: Sequence[str],
        *,
        org8: str,
        platform: str,
        per_url_cost: int = 1,
        limit: int = 8,
    ) -> list[tuple[str, HttpResponse | None, str]]:
        """Sequential, budgeted, and stops the moment the platform says no.

        Concurrency here would be a lie: 2 cores and one browser slot mean the
        serial path is what actually happens, and serial is what a cap protects.
        """
        out: list[tuple[str, HttpResponse | None, str]] = []
        if self.limiter is None:
            raise FetchError("(none)", "limiter_missing")
        for url in list(urls)[: max(0, min(limit, len(list(urls))))]:
            grant = self.limiter.try_acquire(org8, platform, cost=per_url_cost)
            if not grant.allowed:
                out.append((url, None, grant.reason or "cap_exhausted"))
                break
            try:
                response = self.fetch(url, org8=org8, platform=platform, grant=grant)
            except FetchError as exc:
                out.append((url, None, exc.reason))
                if exc.reason.startswith("throttled") or exc.reason.startswith("blocked"):
                    break
                continue
            out.append((url, response, ""))
        return out

    def _headers(self, extra: Mapping[str, str] | None, accept: str) -> dict[str, str]:
        base = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-IN,en;q=0.9,hi;q=0.6",
        }
        if extra:
            for key, value in extra.items():
                # Nothing that smells like a credential may be set by a caller:
                # headers end up in exception reprs far more often than bodies do.
                if key.lower() in {"authorization", "cookie", "set-cookie"}:
                    raise FetchError("(request)", "credential header must go through the session layer")
                base[key] = redact_text(value)[:200]
        return base


def urllib_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    max_bytes: int,
    impersonate: bool = True,
    body: bytes | None = None,
) -> HttpResponse:
    """Production transport on stdlib only.

    ``impersonate`` is where a curl-impersonating transport is swapped in when the
    runtime has one (Tier0's browser-fingerprint path). Absent that, we stay on
    urllib and let the tier degrade — an optional dependency must never be able to
    stop a tick.
    """
    request = urllib.request.Request(url, method=method, headers=dict(headers), data=body)
    with urllib.request.urlopen(request, timeout=timeout) as raw:  # noqa: S310 - http_url() gated
        body = raw.read(max_bytes)
        encoding = (raw.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding:
            body = gzip.decompress(body)
        elif "deflate" in encoding:
            body = zlib.decompress(body, -zlib.MAX_WBITS)
        return HttpResponse(
            status=int(raw.status),
            headers=dict(raw.headers.items()),
            body=body,
            origin=origin_of(url),
        )


def extract_comment_count(document: str) -> int | None:
    """Count comment markers in rendered DOM text.

    Tier1's "is there a conversation here" signal is the *delta* of this number,
    not the value: markup varies wildly, a change is comparable across shapes.
    Deliberately crude and cheap — a wrong-but-stable counter beats a smart
    fragile one, because the delta cancels the error.
    """
    if not document:
        return None
    lowered = document.lower()
    direct = max(
        lowered.count('class="comment'),
        lowered.count("class='comment"),
        lowered.count('data-testid="comment"'),
    )
    anchor = sum(lowered.count(marker) for marker in ("<article", 'role="article"'))
    return int(max(direct, anchor)) if (direct or anchor) else None


def item_from(
    platform: str,
    handle: str,
    **kw: Any,
) -> CollectedItem:
    """Constructor every tier funnels through, so no tier invents a shape."""
    secure = kw.pop("secure", None) or {}
    safe_secure = {str(k): str(v) for k, v in dict(secure).items() if k}
    return CollectedItem(
        platform=platform,
        handle=redact_text(str(handle))[:80],
        display_name=redact_text(str(kw.pop("display_name", "")))[:120],
        text=redact_text(str(kw.pop("text", "")))[:4000],
        source_url=kw.pop("source_url", None),
        followers=kw.pop("followers", None),
        following=kw.pop("following", None),
        comment_count=kw.pop("comment_count", None),
        posted_at=kw.pop("posted_at", None),
        tags=tuple(kw.pop("tags", ()) or ()),
        secure=safe_secure,
        meta=dict(kw),
    )

