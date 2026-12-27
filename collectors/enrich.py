"""Public-data lead enrichment: five resumable hops, no logins, no sending.

The chain walks ``enrichment_jobs`` hops 1-5 (004's CHECK bounds the column to
1..5 and ``enrichment_stage`` to 0..4), which map onto the public hop numbers
as DB hop = public hop + 1:

  DB hop 1 (public Hop 0)  uid_from_url        local, no network
  DB hop 2 (public Hop 1)  public_profile      one public GET via the Tier0
                                              HTTP transport; an auth wall is an
                                              honest BLOCKED partial, never a
                                              fabricated profile
  DB hop 3 (public Hop 2)  identity_pivots     SearXNG dork queries (pacing +
                                              budget in :class:`SearxPublicSearcher`),
                                              scored with
                                              :mod:`collectors.identity_confidence`
  DB hop 4 (public Hop 3)  email_candidates    ONLY addresses literally present
                                              in fetched public text/metadata or
                                              dork snippets; junk/role patterns
                                              rejected; nothing is ever invented
  DB hop 5 (public Hop 4)  business_contacts  phone/website/hours/address/PIN
                                              from public business pages when
                      the entity is a business; Indian mobiles validated
                      (10-digit, [6-9] start) before they can be stored;
                      GSTIN/CIN shape-checked, PIN geo-resolved locally

Public data only: no account, no cookie, no session tier, no subprocess tool
execution, and no sending of any kind (Tap Law). The previous subprocess
arsenal (handle-sweep / contact reverse-lookup tools) is gone from this
chain: a breach-style reverse lookup cannot be done on public evidence, and
an invented handle sweep is exactly how fabricated profiles are born. The
legacy dataclass shapes (``EnrichCursor``, ``HopOutcome``, ``EnrichResult``,
``Enricher.run``) are preserved because ``worker.jobs`` and rows already in
``enrichment_jobs`` speak them; legacy hop *names* in a stored cursor are
tolerated on resume (see ``LEGACY_HOP_NAMES``).

Resumability is real now, not aspirational: ``EnrichCursor.to_json`` persists
``produced`` findings (it previously dropped them, so a resumed job lost
everything hops 1-3 had found), ``resume_floor`` lets the DB ``hop`` column
raise the cursor when ``cursor_json`` lags a kill, and a MEMORY outcome
leaves the cursor *on* the hop it died on.
"""

from __future__ import annotations

import html as _html
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from collectors import validate
from collectors.base import (
    TIER0,
    TIER1,
    CollectContext,
    CostRecord,
    Outcome,
)
from collectors.http import FetchError
from collectors.identity_confidence import (
    IdentitySignals,
    compute_identity_confidence,
    compute_lead_priority,
)
from collectors.provenance import SourceTier, compute_confidence

HOP_COUNT: int = 5
#: A hop's whole-life budget in ms. A wedged fetch must not hold the job slot
#: open while the org's tick budget drains on a single row.
HOP_BUDGET_MS: int = 45_000

#: Public hop number (task numbering, 0-based) -> DB hop index (1-based).
PUBLIC_TO_DB_HOP: Mapping[int, int] = {0: 1, 1: 2, 2: 3, 3: 4, 4: 5}

#: Hop names written by the pre-public chain. A cursor persisted by that code
#: still resumes: ``hops_done`` entries with these names count toward stage,
#: and the DB ``hop`` column says where execution actually stopped.
LEGACY_HOP_NAMES: Mapping[int, str] = {
    1: "identity_from_handle",
    2: "contact_reverse",
    3: "open_web_crossmatch",
    4: "india_registries",
    5: "geography_normalisation",
}


# --------------------------------------------------------------------------- #
# hop specs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class HopSpec:
    index: int  # DB hop: 1..5 (public hop = index - 1)
    name: str
    tool_ids: tuple[str, ...] = ()
    min_tier: int = TIER0
    source_tier: SourceTier = SourceTier.CROSS_MATCH
    produces: tuple[str, ...] = ()
    consent_required: bool = False
    enabled: bool = True


#: Kept for callers that still pass org consent flags. No hop in the public
#: chain consumes contact *reverse*-lookup, so no hop is off by default any
#: more; the name is retained so old settings dicts keep parsing.
DEFAULT_OFF_HOPS: frozenset[str] = frozenset({"contact_reverse"})

HOPS: tuple[HopSpec, ...] = (
    HopSpec(1, "uid_from_url", (), TIER0, SourceTier.PLATFORM_PRIMARY,
            ("platform", "handle", "uid", "canonical_url")),
    HopSpec(2, "public_profile", (), TIER0, SourceTier.PLATFORM_PRIMARY,
            ("display_name", "bio", "profile_text", "profile_urls", "website")),
    HopSpec(3, "identity_pivots", (), TIER0, SourceTier.CROSS_MATCH,
            ("pivot_hits", "matched_profiles")),
    HopSpec(4, "email_candidates", (), TIER0, SourceTier.CROSS_MATCH,
            ("email_candidates", "email")),
    HopSpec(5, "business_contacts", (), TIER0, SourceTier.CROSS_MATCH,
            ("phone_e164", "website", "domain", "city", "state", "pin_code",
             "address", "opening_hours", "gstin", "cin", "lat", "lng")),
)

HOP_BY_NAME: Mapping[str, HopSpec] = {h.name: h for h in HOPS}

#: provenance ``field_name`` per DB hop (worker writes one row per observed hop)
HOP_FIELD_NAME: Mapping[int, str] = {
    1: "handle", 2: "profile", 3: "identity", 4: "email", 5: "contact",
}


def _jsonable(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return str(value)[:200]
    if isinstance(value, Mapping):
        return {str(k)[:64]: _jsonable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, (set, frozenset)):
        return [_jsonable(v, depth + 1) for v in sorted(value, key=str)[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)[:200]


# --------------------------------------------------------------------------- #
# cursor
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class EnrichCursor:
    """Where a job is in the chain, what each hop cost, and what it produced.

    ``produced`` is persisted (it was not, historically): without it a job
    killed on hop 4 resumed knowing *where* it was but nothing it had found,
    and the email hop had no profile text to scan.
    """

    hop: int = 1
    hops_done: tuple[str, ...] = ()
    costs: dict[str, CostRecord] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    produced: dict[str, Any] = field(default_factory=dict)

    @property
    def stage(self) -> int:
        return max(0, min(4, len(self.hops_done)))

    @property
    def complete(self) -> bool:
        return self.hop > HOP_COUNT

    def total_cost(self) -> CostRecord:
        acc = CostRecord()
        for record in self.costs.values():
            acc = acc.plus(record)
        return acc

    def resume_floor(self, hop: int) -> "EnrichCursor":
        """Raise the cursor to at least DB ``hop`` (the ``enrichment_jobs.hop``
        column), padding ``hops_done`` so ``stage`` stays truthful.

        A worker killed between finishing a hop and writing ``cursor_json``
        leaves the column ahead of the JSON; trusting the JSON alone would
        restart the job at hop 1 and re-pay every upstream fetch.
        """
        try:
            target = int(hop)
        except (TypeError, ValueError):
            return self
        target = max(1, min(HOP_COUNT, target))
        if self.hop >= target:
            return self
        done = list(self.hops_done)
        for index in range(len(done) + 1, target):
            spec = next((h for h in HOPS if h.index == index), None)
            done.append(spec.name if spec else LEGACY_HOP_NAMES.get(index, f"hop{index}"))
        self.hops_done = tuple(done)
        self.hop = target
        return self

    def to_json(self) -> str:
        return json.dumps(
            {
                "hop": self.hop,
                "hops_done": list(self.hops_done),
                "costs": {k: asdict(v) for k, v in self.costs.items()},
                "skipped": self.skipped,
                "produced": _jsonable(self.produced),
            },
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: Any) -> "EnrichCursor":
        if not raw:
            return cls()
        if isinstance(raw, cls):
            return raw
        data: Any = raw
        if isinstance(raw, (str, bytes)):
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                return cls()
        if not isinstance(data, Mapping):
            return cls()
        costs = {
            name: CostRecord(**{k: int(v) for k, v in (c or {}).items() if k in CostRecord.__slots__})
            for name, c in (data.get("costs") or {}).items()
            if isinstance(c, Mapping)
        }
        produced = data.get("produced") or {}
        try:
            hop = int(data.get("hop", 1))
        except (TypeError, ValueError):
            hop = 1
        return cls(
            hop=max(1, min(HOP_COUNT + 1, hop)),
            hops_done=tuple(str(x) for x in (data.get("hops_done") or ())),
            costs=costs,
            skipped={str(k): str(v) for k, v in (data.get("skipped") or {}).items()}
            if isinstance(data.get("skipped"), Mapping) else {},
            produced=dict(produced) if isinstance(produced, Mapping) else {},
        )


@dataclass(frozen=True, slots=True)
class HopOutcome:
    hop: int
    name: str
    outcome: Outcome
    reason: str = ""
    findings: Mapping[str, Any] = field(default_factory=dict)
    cost: CostRecord = CostRecord()
    source_tier: SourceTier = SourceTier.CROSS_MATCH
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class EnrichResult:
    entity_id: str
    cursor: EnrichCursor
    hops: tuple[HopOutcome, ...]
    outcome: Outcome
    reason: str = ""
    fields: Mapping[str, Any] = field(default_factory=dict)

    @property
    def stage(self) -> int:
        return self.cursor.stage

    def hop_cost_rows(self, job_id: str) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "job_id": job_id,
                "hop": h.hop,
                "hop_name": h.name,
                "status": h.outcome.value,
                "reason": h.reason[:200],
                "elapsed_ms": h.cost.elapsed_ms,
                "tool_calls": h.cost.tool_calls,
                "ram_peak_mb": h.cost.ram_peak_mb,
                "source_tier": h.source_tier.value,
            }
            for h in self.hops
        )


# --------------------------------------------------------------------------- #
# Hop 0 (DB hop 1): immutable UID from a canonical URL
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class UidResult:
    platform: str
    handle: str | None
    uid: str
    canonical_url: str
    kind: str = "profile"  # profile | post | channel | repo | url | invite


_RESERVED: Mapping[str, frozenset[str]] = {
    "x": frozenset({"home", "explore", "search", "settings", "notifications", "messages",
                    "compose", "i", "login", "signup", "about", "help", "bookmarks", "lists"}),
    "instagram": frozenset({"accounts", "explore", "direct", "reel", "reels", "p", "stories"}),
    "facebook": frozenset({"login", "signup", "groups", "watch", "marketplace", "gaming"}),
    "linkedin": frozenset({"feed", "in", "company", "jobs", "learning", "school"}),
    "github": frozenset({"login", "signup", "orgs", "topics", "trending", "settings", "search"}),
    "youtube": frozenset({"watch", "results", "feed", "shorts", "playlist"}),
    "tiktok": frozenset({"foryou", "discover", "login", "signup"}),
    "reddit": frozenset({"search", "settings", "login", "signup", "gallery"}),
    "threads": frozenset({"search", "login"}),
}

_HOST_PLATFORM: tuple[tuple[str, str], ...] = (
    ("instagram.com", "instagram"),
    ("x.com", "x"),
    ("twitter.com", "x"),
    ("facebook.com", "facebook"),
    ("fb.com", "facebook"),
    ("linkedin.com", "linkedin"),
    ("youtube.com", "youtube"),
    ("youtu.be", "youtube"),
    ("tiktok.com", "tiktok"),
    ("reddit.com", "reddit"),
    ("telegram.org", "telegram"),
    ("t.me", "telegram"),
    ("telegram.me", "telegram"),
    ("github.com", "github"),
    ("discord.com", "discord"),
    ("discordapp.com", "discord"),
    ("threads.net", "threads"),
    ("wa.me", "whatsapp"),
)

_PLATFORM_HOSTS: Mapping[str, str] = {
    "instagram": "instagram.com", "x": "x.com", "facebook": "facebook.com",
    "linkedin": "linkedin.com", "youtube": "youtube.com", "tiktok": "tiktok.com",
    "reddit": "reddit.com", "telegram": "t.me", "github": "github.com",
    "discord": "discord.com", "threads": "threads.net", "whatsapp": "wa.me",
    "web": "", "gmb": "",
}

_HANDLE_SAFE = re.compile(r"^[^\s/'\"<>\\]{1,100}$")


def _clean_handle(segment: str) -> str | None:
    text = urllib.parse.unquote(segment or "").strip().lstrip("@")
    if not text or text.lower() in ("", ".", "..") or not _HANDLE_SAFE.match(text):
        return None
    return text[:100]


def _host_of(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    return host


def _platform_for_host(host: str) -> str:
    bare = host
    for prefix in ("www.", "m.", "mobile."):
        if bare.startswith(prefix):
            bare = bare[len(prefix):]
            break
    for domain, platform in _HOST_PLATFORM:
        if bare == domain or bare.endswith("." + domain):
            return platform
    return "web"


def canonical_url(url: Any, *, platform_hint: str = "") -> str:
    """Canonical public URL: https, bare host, no fragment/tracking clutter.

    Query is kept only where the query *is* the identity (YouTube ``v=``,
    Facebook ``profile.php?id=``); everything else is dropped so two sightings
    of one profile canonicalise to one string.
    """
    text = str(url or "").strip()
    if not text or len(text) > 2048 or any(ord(c) < 33 for c in text):
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    if not host or parts.scheme.lower() not in ("http", "https"):
        return ""
    if host.startswith("www."):
        host = host[4:]
    platform = _platform_for_host(host) if not platform_hint or platform_hint == "web" else platform_hint
    path = parts.path or "/"
    query = ""
    if platform == "youtube" and "v=" in parts.query:
        vid = urllib.parse.parse_qs(parts.query).get("v", [""])[0]
        if _HANDLE_SAFE.match(vid or ""):
            path, query = "/watch", f"v={vid}"
    elif platform == "facebook" and parts.path.endswith("profile.php"):
        fid = urllib.parse.parse_qs(parts.query).get("id", [""])[0]
        if fid.isdigit():
            query = f"id={fid}"
    if len(path) > 1:
        path = path.rstrip("/")
    return f"https://{host}{path}" + (f"?{query}" if query else "")


def extract_uid(url: Any, *, platform_hint: str = "") -> UidResult | None:
    """Immutable-ish UID from a canonical URL. Pure; never touches the network.

    Returns ``None`` when the URL carries no usable identity (a bare host or
    a platform root page) rather than guessing one.
    """
    canon = canonical_url(url, platform_hint=platform_hint)
    if not canon:
        return None
    parts = urllib.parse.urlsplit(canon)
    host = _host_of(canon)
    platform = platform_hint if platform_hint and platform_hint != "web" else _platform_for_host(host)
    segs = [s for s in parts.path.split("/") if s]
    query = urllib.parse.parse_qs(parts.query)

    def profile(handle: str | None, uid: str, kind: str = "profile") -> UidResult | None:
        if not uid:
            return None
        return UidResult(platform, handle, uid[:256], canon, kind)

    if platform == "instagram" and segs:
        if segs[0] in ("p", "reel", "reels") and len(segs) > 1:
            return profile(None, f"instagram:post:{segs[1]}", "post")
        handle = _clean_handle(segs[0])
        if handle and handle.lower() not in _RESERVED["instagram"]:
            return profile(handle, f"instagram:{handle.lower()}")
    if platform == "x" and segs:
        handle = _clean_handle(segs[0])
        if handle and handle.lower() not in _RESERVED["x"]:
            return profile(handle, f"x:{handle.lower()}")
    if platform == "facebook":
        if segs and segs[0] == "profile.php":
            fid = query.get("id", [""])[0]
            return profile(None, f"facebook:id:{fid}", "profile") if fid.isdigit() else None
        handle = _clean_handle(segs[0]) if segs else None
        if handle and handle.lower() not in _RESERVED["facebook"]:
            return profile(handle, f"facebook:{handle.lower()}")
    if platform == "linkedin" and len(segs) >= 2:
        handle = _clean_handle(segs[1])
        if handle:
            kind = "company" if segs[0] == "company" else "profile"
            return profile(handle, f"linkedin:{segs[0]}:{handle.lower()}", kind)
    if platform == "youtube":
        if segs and segs[0] == "watch":
            vid = query.get("v", [""])[0]
            return profile(None, f"youtube:video:{vid}", "post") if vid else None
        if segs and segs[0] == "channel" and len(segs) > 1:
            return profile(None, f"youtube:channel:{segs[1]}", "channel")
        if segs and segs[0].startswith("@"):
            handle = _clean_handle(segs[0])
            if handle:
                return profile(handle, f"youtube:{handle.lower()}")
        if segs and segs[0] in ("c", "user") and len(segs) > 1:
            handle = _clean_handle(segs[1])
            if handle:
                return profile(handle, f"youtube:{handle.lower()}")
        if host == "youtu.be" and segs:
            return profile(None, f"youtube:video:{segs[0]}", "post")
    if platform == "tiktok" and segs:
        if segs[0].startswith("@"):
            handle = _clean_handle(segs[0])
            if handle and len(segs) > 2 and segs[1] == "video":
                return profile(handle, f"tiktok:video:{segs[2]}", "post")
            if handle:
                return profile(handle, f"tiktok:{handle.lower()}")
    if platform == "reddit":
        if len(segs) >= 2 and segs[0] in ("user", "u"):
            handle = _clean_handle(segs[1])
            if handle and handle.lower() not in _RESERVED["reddit"]:
                return profile(handle, f"reddit:{handle.lower()}")
        post_at = next((i for i, s in enumerate(segs) if s == "comments"), None)
        if post_at is not None and len(segs) > post_at + 1 and _HANDLE_SAFE.match(segs[post_at + 1]):
            return profile(None, f"reddit:post:{segs[post_at + 1]}", "post")
    if platform == "telegram" and segs:
        head = segs[0]
        handle = _clean_handle(segs[1] if head == "s" and len(segs) > 1 else head)
        if head.startswith("+"):
            return profile(None, "telegram:invite:" + head[1:][:64], "invite")
        if handle and head != "s":
            return profile(handle, f"telegram:{handle.lower()}")
        if handle:
            return profile(handle, f"telegram:{handle.lower()}")
    if platform == "github" and segs:
        owner = _clean_handle(segs[0])
        if owner and owner.lower() not in _RESERVED["github"]:
            if len(segs) > 1:
                repo = _clean_handle(segs[1])
                if repo:
                    return profile(owner, f"github:{owner.lower()}/{repo.lower()}", "repo")
            return profile(owner, f"github:{owner.lower()}")
    if platform == "discord" and len(segs) >= 2 and segs[0] == "users" and segs[1].isdigit():
        return profile(None, f"discord:{segs[1]}", "profile")
    if platform == "threads" and segs:
        handle = _clean_handle(segs[0])
        if handle and handle.lower() not in _RESERVED["threads"]:
            return profile(handle, f"threads:{handle.lower()}")
    if platform == "whatsapp" and segs and segs[0].isdigit():
        return profile(None, f"whatsapp:{segs[0]}", "profile")
    # Generic web: the canonical URL itself is the identity. A bare host with
    # no path carries no identity worth pivoting on, and a reserved platform
    # path (x.com/home, instagram.com/explore) is a root page, not a profile:
    # platform URLs that matched nothing above return None, never a guess.
    # The host decides "generic", not the caller's hint: a DB row stamped
    # platform=other still gets its web URL identity.
    if segs and _platform_for_host(_host_of(canon)) == "web":
        return UidResult("web", None, canon, canon, "url")
    return None


def entity_uid(entity: Mapping[str, Any]) -> UidResult | None:
    """Hop 0 input resolution: explicit handle/platform first, then any URL."""
    platform = ""
    try:
        platform = validate.platform(entity.get("platform") or entity.get("source_platform") or "")
    except validate.UnsafeInput:
        platform = str(entity.get("platform") or "").strip().lower()[:32]
    handle = _clean_handle(str(entity.get("handle") or "").lstrip("@"))
    if handle and platform and platform != "web":
        host = _PLATFORM_HOSTS.get(platform, "")
        canon = f"https://{host}/@{handle}" if platform in ("tiktok", "youtube") and not handle.startswith("@") \
            else f"https://{host}/{handle}" if host else ""
        if canon:
            found = extract_uid(canon, platform_hint=platform)
            if found is not None:
                return found
        return UidResult(platform, handle, f"{platform}:{handle.lower()}", canon or "", "profile")
    for key in ("source_url", "canonical_url", "profile_url", "url", "website"):
        value = entity.get(key)
        if value:
            found = extract_uid(value, platform_hint=platform)
            if found is not None:
                return found
    for candidate in entity.get("source_urls") or ():
        found = extract_uid(candidate, platform_hint=platform)
        if found is not None:
            return found
    if handle:
        return UidResult(platform or "web", handle, f"{platform or 'web'}:{handle.lower()}", "", "profile")
    return None


# --------------------------------------------------------------------------- #
# public fetching (Tier0 transport seam) + auth-wall honesty
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class FetchedPage:
    url: str
    final_url: str
    status: int
    text: str
    headers: Mapping[str, str] = field(default_factory=dict)


class FetchRefused(RuntimeError):
    """Transport refused before any packet (SSRF guard, cap, no fetcher)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


_AUTH_WALL_MARKERS: tuple[str, ...] = (
    "log in to continue", "login to continue", "sign up to continue",
    "sign in to continue", "you must log in", "you need to log in",
    "log in to see", "create an account to continue",
    "log in or sign up", "join to view", "sign in to view",
)

_LOGIN_PATHS: tuple[str, ...] = ("/login", "/accounts/login", "/signin", "/sign-in", "/auth/")


def detect_auth_wall(status: int, final_url: str, text: str) -> str:
    """Return a machine token when a 200 page is really a login wall, else "".

    A login page served with HTTP 200 is the single easiest way to fabricate
    a profile (the page *has* a title and text — about logging in). Returning
    a token here is what lets hop 2 record an honest partial instead.
    """
    if status in (401, 403, 407, 451, 511):
        return f"blocked_status:{status}"
    path = urllib.parse.urlsplit(final_url or "").path.lower()
    if any(path == p or path.startswith(p) for p in _LOGIN_PATHS) or "/login?" in (final_url or "").lower():
        return "auth_wall:login_redirect"
    head = (text or "")[:65536].lower()
    if 'type="password"' in head or "type='password'" in head:
        if "login" in head or "sign in" in head or "log in" in head:
            return "auth_wall:login_form"
    for marker in _AUTH_WALL_MARKERS:
        if marker in head:
            return "auth_wall:login_text"
    return ""


def _is_private_literal_host(host: str) -> bool:
    text = (host or "").strip().lower()
    if text in ("localhost",) or text.endswith(".localhost") or text.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_unspecified or addr.is_multicast)


def _public_url(url: Any) -> str:
    """Validate a fetch target as *public*: http(s), no userinfo, no private host."""
    try:
        clean = validate.http_url(str(url or "").strip())
    except validate.UnsafeInput as exc:
        raise FetchRefused(f"unsafe_url:{exc.field}") from exc
    host = (urllib.parse.urlsplit(clean).hostname or "").lower()
    if not host or _is_private_literal_host(host):
        raise FetchRefused("private_host_refused")
    return clean


def _coerce_fetched(url: str, out: Any) -> FetchedPage:
    if isinstance(out, FetchedPage):
        return out
    if isinstance(out, str):
        return FetchedPage(url, url, 200, out)
    if isinstance(out, (tuple, list)):
        status = int(out[0]) if out else 200
        body = out[1] if len(out) > 1 else ""
        final = str(out[2]) if len(out) > 2 and out[2] else url
        return FetchedPage(url, final, status, body if isinstance(body, str) else str(body))
    if isinstance(out, Mapping):
        body = out.get("text") or out.get("body") or ""
        return FetchedPage(url, str(out.get("final_url") or out.get("url") or url),
                           int(out.get("status") or 200),
                           body if isinstance(body, str) else str(body),
                           dict(out.get("headers") or {}))
    status = int(getattr(out, "status", 200) or 200)
    body = getattr(out, "text", "") or ""
    final = str(getattr(out, "url", "") or getattr(out, "final_url", "") or url)
    headers = dict(getattr(out, "headers", {}) or {})
    return FetchedPage(url, final, status, body if isinstance(body, str) else str(body), headers)


def fetch_public_page(ctx: CollectContext, url: Any, *, platform: str) -> FetchedPage:
    """One public GET through the injected seam. Raises FetchRefused/FetchError.

    Seam order: an explicit ``enrich_fetch`` setting (tests, smoke harness),
    then ``ctx.http`` — i.e. the Tier0 budgeted transport with its cap checked
    before the socket opens. There is deliberately no third path.
    """
    target = _public_url(url)
    fn = ctx.settings.get("enrich_fetch") or ctx.settings.get("enrich_fetcher")
    if callable(fn):
        try:
            return _coerce_fetched(target, fn(target))
        except FetchRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - a fetcher seam must not crash a hop
            raise FetchRefused(f"fetcher_error:{type(exc).__name__}") from exc
    http = ctx.http
    if http is None:
        raise FetchRefused("runtime_unavailable")
    try:
        response = http.fetch(target, org8=ctx.org8, platform=platform)
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FetchRefused(f"transport_error:{type(exc).__name__}") from exc
    return _coerce_fetched(target, response)


def _meta_tags(markup: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tag in re.findall(r"<meta\b[^>]*>", markup or "", re.IGNORECASE):
        attrs = dict((m.group(1).lower(), _html.unescape(m.group(2)))
                     for m in re.finditer(r"([\w:-]+)\s*=\s*[\"']([^\"']*)[\"']", tag))
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and attrs.get("content"):
            out[key] = attrs["content"]
    return out


def _hrefs(markup: str) -> list[str]:
    found = re.findall(r"""href\s*=\s*["']([^"']+)["']""", markup or "", re.IGNORECASE)
    return [_html.unescape(h).strip() for h in found if h.strip()]


def _external_hrefs(url: str, markup: str, *, cap: int = 10) -> list[str]:
    source_host = _host_of(url)
    out: list[str] = []
    seen: set[str] = set()
    for href in _hrefs(markup):
        if not href.startswith(("http://", "https://")):
            continue
        canon = canonical_url(href)
        if not canon or _host_of(canon) == source_host or canon in seen:
            continue
        seen.add(canon)
        out.append(canon)
        if len(out) >= cap:
            break
    return out


def _mailtos(markup: str, *, cap: int = 5) -> list[str]:
    out: list[str] = []
    for raw in re.findall(r"""href\s*=\s*["']mailto:([^"'?]+)["']""", markup or "", re.IGNORECASE):
        addr = urllib.parse.unquote(raw).strip()
        try:
            out.append(validate.email(addr))
        except validate.UnsafeInput:
            continue
        if len(out) >= cap:
            break
    return out


_PIN_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")


def _clean_display_name(raw: str, handle: str | None) -> str:
    text = validate.free_text(_html.unescape(raw or ""), max_len=160)
    suffixes = (" • Instagram", " | Instagram", " • Facebook", " | Facebook",
                " • X", " | X", " • Twitter", " • LinkedIn", " | LinkedIn",
                " • TikTok", " | TikTok", " • YouTube", " - YouTube")
    # Apply every cut, not just the first: "Name (@handle) • Instagram" needs
    # both the platform suffix and the parenthesised handle removed.
    changed = True
    while changed:
        changed = False
        for suffix in suffixes:
            idx = text.lower().find(suffix.lower())
            if idx > 0:
                text = text[:idx].strip()
                changed = True
        stripped = re.sub(r"\s*\(@[^)]*\)\s*(?:[•|]\s*.*)?$", "", text).strip()
        if stripped != text:
            text = stripped
            changed = True
    if handle and text.lower() == handle.lower():
        return ""
    return text[:120]


# --------------------------------------------------------------------------- #
# SearXNG pivots: same JSON calls as discovery/client.py, implemented here
# (discovery/ is owned elsewhere and its client is not importable-clean), plus
# an honest HTML fallback because some instances disable format=json.
# --------------------------------------------------------------------------- #


class SearxBudgetExhausted(RuntimeError):
    pass


class SearxUnavailable(RuntimeError):
    pass


def _searx_json_transport(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "kalki-enrich/1.0 (public-data OSINT; polite)",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - gated base URL
            return resp.read(1_000_000)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SearxUnavailable(f"searxng_unreachable:{type(exc).__name__}") from exc


class SearxPublicSearcher:
    """Paced, budget-capped SearXNG search. JSON first, HTML results as fallback.

    The fallback is labelled (``last_format``) rather than silent: an instance
    with ``format=json`` disabled still serves public HTML results, and
    parsing those is reading public data, not fabricating JSON.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 10.0,
        min_interval_s: float = 2.0,
        max_requests: int = 6,
        transport: Callable[[str, float], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.timeout_s = max(1.0, float(timeout_s))
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.max_requests = max(0, int(max_requests))
        self._transport = transport or _searx_json_transport
        self._clock = clock
        self._sleep = sleep
        self._last_start: float | None = None
        self.requests_made = 0
        self.last_format = ""

    @classmethod
    def from_env(cls, **kw: Any) -> "SearxPublicSearcher | None":
        base = (os.environ.get("SEARXNG_BASE_URL") or os.environ.get("KALKI_SEARXNG_URL")
                or os.environ.get("SEARXNG_URL") or "")
        if not base.strip():
            return None
        return cls(base.strip(), **kw)

    @property
    def budget_left(self) -> int:
        return self.max_requests - self.requests_made

    def _pace(self) -> None:
        now = self._clock()
        if self._last_start is not None and self.min_interval_s > 0:
            delay = self._last_start + self.min_interval_s - now
            if delay > 0:
                self._sleep(delay)
                now = self._clock()
        self._last_start = now

    def search(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        if self.requests_made >= self.max_requests:
            raise SearxBudgetExhausted("searxng_budget_exhausted")
        # The instance default set is google-cse-only (suspended from this
        # IP); the verified-working engines must be named explicitly
        # (see discovery/ENGINE_STATUS.md).
        params = {"q": query, "format": "json",
                  "engines": "yandex,seznam,mwmbl,naver,360search"}
        url = f"{self.base_url}/search?{urllib.parse.urlencode(params)}"
        self.requests_made += 1
        self._pace()
        raw = self._transport(url, self.timeout_s)
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        stripped = text.strip()
        if stripped.startswith("{"):
            try:
                data = json.loads(stripped)
            except ValueError:
                data = None
            if isinstance(data, Mapping) and isinstance(data.get("results"), list):
                self.last_format = "json"
                return parse_searx_results(data["results"], limit=limit)
        hits = parse_searx_html(text, limit=limit)
        self.last_format = "html" if hits else "html_empty"
        return hits


def _strip_tags(fragment: str) -> str:
    return validate.free_text(_html.unescape(re.sub(r"<[^>]+>", " ", fragment or "")), max_len=600)


def parse_searx_results(results: Sequence[Any], *, limit: int = 10) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, Mapping):
            continue
        url = str(item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        out.append({
            "url": url[:2048],
            "title": validate.free_text(str(item.get("title") or ""), max_len=300),
            "content": validate.free_text(str(item.get("content") or item.get("snippet") or ""), max_len=1000),
        })
        if len(out) >= limit:
            break
    return out


def parse_searx_html(markup: str, *, limit: int = 10) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for article in re.findall(r"<article\b[^>]*>(.*?)</article>", markup or "", re.S | re.I):
        href = re.search(r"""href\s*=\s*["'](https?://[^"']+)["'][^>]*class\s*=\s*["'][^"']*url_header""", article, re.I)
        if href is None:
            href = re.search(r"""class\s*=\s*["'][^"']*url_header["'][^>]*href\s*=\s*["'](https?://[^"']+)["']""", article, re.I)
        if href is None:
            continue
        title = re.search(r"<h3[^>]*>(.*?)</h3>", article, re.S | re.I)
        content = re.search(r"""<p[^>]*class\s*=\s*["'][^"']*content["'][^>]*>(.*?)</p>""", article, re.S | re.I)
        out.append({
            "url": _html.unescape(href.group(1))[:2048],
            "title": _strip_tags(title.group(1)) if title else "",
            "content": _strip_tags(content.group(1)) if content else "",
        })
        if len(out) >= limit:
            break
    return out


def _name_tokens(name: str) -> list[str]:
    return [t for t in re.findall(r"[a-z]{3,}", (name or "").lower())]


def score_pivot_hit(entity_info: Mapping[str, Any], hit: Mapping[str, Any]) -> dict[str, Any]:
    """Score one dork hit against the entity with identity_confidence."""
    url = str(hit.get("url") or "")
    title = str(hit.get("title") or "")
    content = str(hit.get("content") or hit.get("snippet") or "")
    haystack = f"{title} {content} {url}".lower()
    hit_uid = extract_uid(url)
    handle = str(entity_info.get("handle") or "")
    display = str(entity_info.get("display_name") or entity_info.get("name") or "")
    city = str(entity_info.get("city") or entity_info.get("district") or "")
    pin = str(entity_info.get("pin_code") or "")
    hit_handle = (hit_uid.handle if hit_uid else None) or ""
    if not hit_handle:
        found = re.search(r"@([A-Za-z0-9_.]{2,60})", f"{url} {content}")
        hit_handle = found.group(1) if found else ""
    e_platform = str(entity_info.get("platform") or "")
    e_uid = str(entity_info.get("uid") or "")
    hit_platform = hit_uid.platform if hit_uid else ""
    hit_uid_value = hit_uid.uid if hit_uid else ""

    name_match = bool(display) and all(tok in haystack for tok in _name_tokens(display))
    signals = IdentitySignals(
        permanent_uid_match=bool(e_uid and hit_uid_value and e_uid == hit_uid_value),
        conflicting_permanent_uid=bool(
            e_platform and hit_platform == e_platform and e_uid and hit_uid_value
            and e_uid != hit_uid_value and hit_handle and handle
            and hit_handle.lower() == handle.lower()
        ),
        handle_exact_match=bool(handle and hit_handle and hit_handle.lower() == handle.lower()),
        full_name_match=name_match,
        city_or_pin_match=bool((city and city.lower() in haystack) or (pin and pin in haystack)),
        bio_link_crossref=bool(
            (entity_info.get("canonical_url") and str(entity_info["canonical_url"]) in f"{url} {content}")
            or (handle and f"@{handle.lower()}" in content.lower())
        ),
        domain_match=bool(
            entity_info.get("domain") and _host_of(url).removeprefix("www.")
            == str(entity_info["domain"]).lower().removeprefix("www.")
        ),
    )
    result = compute_identity_confidence(signals)
    return {
        "url": url[:2048],
        "title": validate.free_text(title, max_len=300),
        "content": validate.free_text(content, max_len=600),
        "platform": hit_platform or _platform_for_host(_host_of(url)),
        "handle": hit_handle[:100],
        "score": result.score,
        "decision": result.decision,
        "hard_rejected": result.hard_rejected,
        "reasons": list(result.reasons),
    }


# --------------------------------------------------------------------------- #
# Hop 3 (DB hop 4): email candidates from public text only
# --------------------------------------------------------------------------- #

#: Role-account locals are not a person and not <i>this</i> lead's mailbox;
#: the task's junk/role rejection is implemented as an exact/prefix rule.
ROLE_LOCALS: frozenset[str] = frozenset({
    "info", "sales", "support", "contact", "hello", "admin", "webmaster",
    "postmaster", "abuse", "noreply", "no-reply", "donotreply", "do-not-reply",
    "marketing", "careers", "hr", "jobs", "billing", "service", "services",
    "team", "office", "enquiries", "enquiry", "inquiries", "inquiry",
    "feedback", "security", "privacy", "help", "helpdesk", "accounts",
    "orders", "hello-team", "connect", "reachout", "reach-us",
})
_JUNK_LOCALS: frozenset[str] = frozenset({
    "user", "users", "name", "email", "you", "example", "sample", "demo",
    "fake", "test", "testing", "abc", "xyz", "username", "yourname",
    "your-email", "email-address", "mail", "address", "me",
})
_JUNK_TLDS: frozenset[str] = frozenset({
    "png", "jpg", "jpeg", "gif", "svg", "webp", "ico", "css", "js", "html",
    "htm", "pdf", "zip", "mp4", "mp3", "woff", "woff2", "ttf",
})
_JUNK_DOMAINS: frozenset[str] = frozenset({
    "example.com", "example.org", "example.net", "domain.com",
    "yourdomain.com", "company.com", "test.com", "localhost",
    "yoursite.com", "website.com", "mysite.com", "sentry.io",
    "w3.org", "schema.org",
})
_PLATFORM_MAIL_DOMAINS: frozenset[str] = frozenset({
    "instagram.com", "facebook.com", "x.com", "twitter.com", "linkedin.com",
    "youtube.com", "tiktok.com", "reddit.com", "github.com", "google.com",
})

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")
_EMAIL_DEOBF_RE = re.compile(
    r"([A-Za-z0-9._%+\-]+)\s*(?:\[at\]|\(at\)|\{at\})\s*"
    r"([A-Za-z0-9.\-]+?)(?:\s*(?:\[dot\]|\(dot\)|\{dot\}|\.)\s*([A-Za-z]{2,24}))?\b",
    re.IGNORECASE,
)


def reject_email_reason(address: str) -> str:
    """"" = acceptable public candidate; otherwise the junk/role rule that fired."""
    try:
        clean = validate.email(address)
    except validate.UnsafeInput:
        return "invalid_shape"
    local, _, domain = clean.partition("@")
    tld = domain.rsplit(".", 1)[-1]
    if tld in _JUNK_TLDS:
        return "junk_tld"
    if local.isdigit():
        return "junk_local_numeric"
    base = re.split(r"[._\-+]", local)[0]
    if local in ROLE_LOCALS or base in ROLE_LOCALS:
        return "role_local"
    if local in _JUNK_LOCALS or base in _JUNK_LOCALS or local.startswith(("test", "example", "sample", "demo", "fake")):
        return "junk_local"
    if domain in _JUNK_DOMAINS or domain in _PLATFORM_MAIL_DOMAINS:
        return "junk_domain"
    if domain.endswith((".example", ".test", ".invalid", ".local", ".localhost")) or domain.endswith(".example.com"):
        return "junk_domain"
    if ".." in clean or local.startswith(".") or local.endswith("."):
        return "invalid_shape"
    # Asset filenames swept up as addresses (``logo@2x.png``) die on the TLD
    # rule above; sequential-digit locals are placeholder serials, not people.
    if re.fullmatch(r"(.)\1{4,}", local.replace(".", "")):
        return "junk_local_repeated"
    return ""


def extract_email_candidates(
    texts: Sequence[tuple[Any, ...]],
    *,
    extra_addresses: Sequence[tuple[str, str, str]] = (),
    entity_info: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Candidates from (source_url, text, tier, kind) tuples + explicit addresses.

    ``kind`` is ``page`` (fetched), ``snippet`` (dork text) or ``mailto``
    (explicit contact href). Every candidate carries its source URL and a
    confidence built from the provenance tier base plus visible boosts.
    Nothing here constructs an address that was not in the input text.
    """
    info: Mapping[str, Any] = entity_info or {}
    handle = str(info.get("handle") or "").lower()
    name_tokens = set(_name_tokens(str(info.get("display_name") or info.get("name") or "")))
    domain = str(info.get("domain") or "").lower().removeprefix("www.")
    if not domain and info.get("website"):
        domain = _host_of(str(info["website"])).removeprefix("www.")

    found: dict[str, dict[str, Any]] = {}

    def consider(addr: str, source_url: str, tier_name: str, kind: str) -> None:
        clean = addr.strip().lower()
        if reject_email_reason(clean):
            return
        try:
            tier = SourceTier(tier_name)
        except ValueError:
            tier = SourceTier.CROSS_MATCH
        conf = compute_confidence(tier)
        boosts: list[str] = []
        if kind == "snippet":
            conf -= 10
            boosts.append("snippet_only:-10")
        if kind == "mailto":
            conf += 5
            boosts.append("explicit_mailto:+5")
        local = clean.split("@", 1)[0]
        local_tokens = set(re.findall(r"[a-z]{3,}", local))
        if handle and handle.replace(".", "").replace("_", "") in local.replace(".", "").replace("_", ""):
            conf += 10
            boosts.append("handle_in_local:+10")
        elif name_tokens and len(name_tokens & local_tokens) >= max(1, len(name_tokens) - 1):
            conf += 10
            boosts.append("name_in_local:+10")
        cand_domain = clean.split("@", 1)[1]
        if domain and cand_domain == domain:
            conf += 10
            boosts.append("domain_match:+10")
        conf = max(5, min(95, conf))
        entry = found.get(clean)
        if entry is None:
            found[clean] = {
                "email": clean,
                "source_url": (source_url or "")[:500] or None,
                "confidence": conf,
                "source_tier": tier.value,
                "boosts": boosts,
                "sources": [source_url[:500]] if source_url else [],
            }
        else:
            if conf > int(entry["confidence"]):
                entry["confidence"] = conf
                entry["source_url"] = (source_url or "")[:500] or entry["source_url"]
                entry["source_tier"] = tier.value
                entry["boosts"] = boosts
            if source_url and source_url[:500] not in entry["sources"]:
                entry["sources"].append(source_url[:500])

    for item in texts:
        if not item:
            continue
        source_url = str(item[0] or "")
        text = str(item[1] or "")[:20000] if len(item) > 1 else ""
        tier_name = str(item[2]) if len(item) > 2 and item[2] else "cross_match"
        kind = str(item[3]) if len(item) > 3 and item[3] else "page"
        for match in _EMAIL_RE.finditer(text):
            consider(match.group(0), source_url, tier_name, kind)
        for match in _EMAIL_DEOBF_RE.finditer(text):
            local, middle, tld = match.group(1), match.group(2), match.group(3)
            if tld and "." not in middle:
                addr = f"{local}@{middle}.{tld}"
            elif "." in middle:
                addr = f"{local}@{middle}"
            else:
                continue
            consider(addr, source_url, tier_name, kind)
    for addr, source_url, tier_name in extra_addresses:
        consider(addr, source_url, tier_name, "mailto")
    return sorted(found.values(), key=lambda c: (-int(c["confidence"]), c["email"]))[:5]


# --------------------------------------------------------------------------- #
# Hop 4 (DB hop 5) helpers: Indian mobiles, JSON-LD business metadata
# --------------------------------------------------------------------------- #

_MOBILE_RE = re.compile(
    r"(?<![\dA-Za-z])(?:\+91[\s\-]?|91[\s\-]?|0)?([6-9]\d{4})[\s\-]?(\d{5})(?![\dA-Za-z])"
)


def validate_indian_mobile(value: Any) -> str | None:
    """E.164 ``+91…`` for a real Indian mobile, else ``None``. Never guesses."""
    if not isinstance(value, str):
        return None
    e164 = extract_indian_mobiles(value)
    return e164[0] if e164 else None


def extract_indian_mobiles(text: str) -> list[str]:
    """Indian mobiles in public text: 10-digit national part starting 6-9.

    Rejects (by construction, plus explicit placeholder rules): numbers
    starting 0-5 (landline/STD fragments and short codes), repeated-digit
    placeholders (``9999999999``), sequential placeholders, PINs (6 digits
    never match the 10-digit core), and numbers glued to GSTIN/letters.
    """
    out: list[str] = []
    seen: set[str] = set()
    for match in _MOBILE_RE.finditer(text or ""):
        national = match.group(1) + match.group(2)
        if len(national) != 10 or not re.fullmatch(r"[6-9]\d{9}", national):
            continue
        if len(set(national)) == 1 or national in ("1234567890", "0123456789"):
            continue
        if re.fullmatch(r"(\d)\1{9}", national) or re.fullmatch(r"(.)\1+", national):
            continue
        e164 = "+91" + national
        try:
            canonical = validate.phone_e164(e164)
        except validate.UnsafeInput:
            continue
        if canonical not in seen:
            seen.add(canonical)
            out.append(canonical)
    return out


def parse_jsonld_business(markup: str) -> dict[str, Any]:
    """LocalBusiness/Organization JSON-LD from a public page. {} when absent."""
    result: dict[str, Any] = {}
    blocks = re.findall(
        r"""<script[^>]+type\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script>""",
        markup or "", re.S | re.I,
    )
    for block in blocks:
        try:
            data = json.loads(block.strip())
        except (ValueError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, Mapping):
                continue
            graph = item.get("@graph") if isinstance(item.get("@graph"), list) else [item]
            for entry in graph:
                if not isinstance(entry, Mapping):
                    continue
                typ = str(entry.get("@type") or "")
                if "Business" not in typ and "Organization" not in typ and "LocalBusiness" not in typ:
                    if result:
                        continue
                    # A bare object with contact keys still counts as evidence.
                    if not any(k in entry for k in ("telephone", "address", "openingHours", "email")):
                        continue
                address = entry.get("address")
                if isinstance(address, Mapping):
                    parts = [str(address.get(k) or "") for k in
                             ("streetAddress", "addressLocality", "addressRegion", "postalCode")]
                    joined = ", ".join(p for p in parts if p)
                    if joined:
                        result.setdefault("address", validate.free_text(joined, max_len=400))
                    if address.get("addressLocality"):
                        result.setdefault("city", validate.free_text(str(address["addressLocality"]), max_len=120))
                    if address.get("addressRegion"):
                        result.setdefault("state", validate.free_text(str(address["addressRegion"]), max_len=120))
                    pin = str(address.get("postalCode") or "")
                    if re.fullmatch(r"[1-9]\d{5}", pin.strip()):
                        result.setdefault("pin_code", pin.strip())
                elif isinstance(address, str) and address.strip():
                    result.setdefault("address", validate.free_text(address, max_len=400))
                hours = entry.get("openingHours") or entry.get("openingHoursSpecification")
                if isinstance(hours, str) and hours.strip():
                    result.setdefault("opening_hours", [validate.free_text(hours, max_len=200)])
                elif isinstance(hours, list) and hours:
                    vals = [validate.free_text(str(h), max_len=200) for h in hours if str(h).strip()]
                    if vals:
                        result.setdefault("opening_hours", vals[:10])
                if entry.get("telephone"):
                    result.setdefault("telephone_raw", str(entry["telephone"])[:40])
                if entry.get("email"):
                    result.setdefault("email_raw", str(entry["email"])[:120])
                if entry.get("url"):
                    result.setdefault("url_raw", str(entry["url"])[:500])
                if entry.get("name"):
                    result.setdefault("business_name", validate.free_text(str(entry["name"]), max_len=200))
        if result:
            break
    return result


_HOURS_RE = re.compile(
    r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*(?:\s*[-–]\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*)?"
    r"\s*[:\-–]?\s*\d{1,2}(?::\d{2})?\s*(?:am|pm|AM|PM)?\s*(?:[-–]\s*\d{1,2}(?::\d{2})?\s*(?:am|pm|AM|PM)?)?",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# the chain
# --------------------------------------------------------------------------- #


class Searcher(Protocol):
    def search(self, query: str, *, limit: int = 10) -> Any: ...


@dataclass(slots=True)
class Enricher:
    """Public hops only. Never throws on bad input; every refusal is a result."""

    hops: tuple[HopSpec, ...] = HOPS
    hop_budget_ms: int = HOP_BUDGET_MS
    total_budget_ms: int | None = None
    max_search_queries: int = 2
    max_search_results: int = 10
    max_business_fetches: int = 2
    #: Legacy org-consent flags (e.g. {"contact_reverse": True}). Retained for
    #: caller compatibility; the public chain performs no reverse lookup, so
    #: no hop consumes this any more.
    consent: Mapping[str, bool] = field(default_factory=dict)
    searcher: Any = None
    clock: Any = time.monotonic
    trace: list[dict[str, Any]] = field(default_factory=list)

    # -- entry -------------------------------------------------------------- #

    def run(
        self,
        entity: Mapping[str, Any],
        ctx: CollectContext,
        cursor: EnrichCursor | None = None,
        *,
        hard_kill: bool = False,
        max_tier: int = TIER1,
    ) -> EnrichResult:
        state = cursor or EnrichCursor()
        try:
            entity_id = validate.uuid4(entity.get("id", ""), "entity_id")
        except validate.UnsafeInput:
            entity_id = str(entity.get("id") or "")
        if hard_kill:
            self.trace.append({"entity": entity_id, "event": "skipped_rival"})
            return EnrichResult(
                entity_id=entity_id, cursor=state, hops=(), outcome=Outcome.DENIED,
                reason="rival_hard_kill:no_enrichment",
                fields={"enrichment_stage": state.stage, "hard_kill": True},
            )
        chain_started = self.clock()
        total_budget = self.total_budget_ms or (self.hop_budget_ms * HOP_COUNT)
        results: list[HopOutcome] = []
        while state.hop <= HOP_COUNT:
            if results and (self.clock() - chain_started) * 1000 > total_budget:
                state.skipped[f"hop{state.hop}"] = "chain_budget_exhausted"
                break
            spec = self._spec(state.hop)
            if spec is None:
                state.skipped[str(state.hop)] = "unknown_hop"
                state.hop += 1
                continue
            if not self._permitted(spec):
                state.skipped[spec.name] = "consent_absent"
                state.hops_done = state.hops_done + (spec.name,)
                results.append(HopOutcome(spec.index, spec.name, Outcome.DENIED, "consent_absent",
                                          source_tier=spec.source_tier))
                state.hop += 1
                continue
            if spec.min_tier > max_tier:
                results.append(HopOutcome(spec.index, spec.name, Outcome.DENIED,
                                          f"needs_tier{spec.min_tier}", source_tier=spec.source_tier))
                state.skipped[spec.name] = f"needs_tier{spec.min_tier}"
                break
            outcome = self._execute(spec, entity, ctx, state)
            results.append(outcome)
            state.costs[spec.name] = outcome.cost
            if outcome.findings:
                self._merge_produced(state, outcome.findings)
            if outcome.outcome is Outcome.MEMORY:
                state.skipped[spec.name] = "memory"
                return EnrichResult(
                    entity_id=entity_id, cursor=state, hops=tuple(results), outcome=Outcome.MEMORY,
                    reason=f"hop{spec.index}_scoped_kill",
                    fields=dict(state.produced) | {"enrichment_stage": state.stage,
                                                   "degrade_to": max(TIER0, spec.min_tier - 1)},
                )
            # OK / EMPTY / BLOCKED / UNAVAILABLE / FAILED / UNSAFE all advance:
            # a walled profile must not starve the pivot and email hops, which
            # read different public evidence. Only MEMORY parks the cursor.
            state.hops_done = state.hops_done + (spec.name,)
            state.hop = spec.index + 1
        complete = state.hop > HOP_COUNT
        fields = dict(state.produced)
        fields["enrichment_stage"] = state.stage
        lead = self._lead_priority(entity, state, results)
        fields.update(lead.to_dict())
        return EnrichResult(
            entity_id=entity_id, cursor=state, hops=tuple(results),
            outcome=Outcome.OK if complete else Outcome.FAILED,
            reason="" if complete else "chain_incomplete",
            fields=fields,
        )

    @staticmethod
    def _merge_produced(state: EnrichCursor, findings: Mapping[str, Any]) -> None:
        for key, value in findings.items():
            existing = state.produced.get(key)
            if isinstance(existing, list) and isinstance(value, (list, tuple)):
                merged = list(existing)
                seen = {json.dumps(v, sort_keys=True, default=str) for v in merged}
                for item in value:
                    marker = json.dumps(item, sort_keys=True, default=str)
                    if marker not in seen:
                        seen.add(marker)
                        merged.append(item)
                state.produced[key] = merged
            else:
                state.produced[key] = value

    def _lead_priority(self, entity: Mapping[str, Any], state: EnrichCursor,
                       results: Sequence[HopOutcome]) -> Any:
        produced = state.produced
        has_email = bool(produced.get("email")) or bool(
            entity.get("email") and not reject_email_reason(str(entity.get("email"))))
        phone = produced.get("phone_e164") or entity.get("phone_e164") or entity.get("phone")
        has_phone = bool(phone and (validate_indian_mobile(str(phone)) or str(phone).startswith("+")))
        has_website = bool(produced.get("website") or entity.get("website") or entity.get("domain"))
        sources: set[str] = set()
        for key in ("source_url", "canonical_url"):
            if produced.get(key):
                sources.add(str(produced[key])[:500])
        for cand in produced.get("email_candidates") or ():
            if isinstance(cand, Mapping) and cand.get("source_url"):
                sources.add(str(cand["source_url"])[:500])
        for hit in produced.get("pivot_hits") or ():
            if isinstance(hit, Mapping) and hit.get("url"):
                sources.add(str(hit["url"])[:500])
        provenance_count = len(sources) + len([h for h in results if h.findings])
        age = entity.get("age_days")
        try:
            age_days = int(age) if age is not None else None
        except (TypeError, ValueError):
            age_days = None
        return compute_lead_priority(
            has_email=has_email, has_phone=has_phone, has_website=has_website,
            provenance_count=provenance_count, age_days=age_days,
        )

    # -- one hop ------------------------------------------------------------ #

    def _execute(self, spec: HopSpec, entity: Mapping[str, Any], ctx: CollectContext,
                 state: EnrichCursor) -> HopOutcome:
        started = self.clock()
        handlers = {
            "uid_from_url": self._hop_uid,
            "public_profile": self._hop_profile,
            "identity_pivots": self._hop_pivots,
            "email_candidates": self._hop_emails,
            "business_contacts": self._hop_business,
        }
        handler = handlers.get(spec.name)
        if handler is None:  # a custom hop table without a public handler
            cost = CostRecord(elapsed_ms=self._ms(started))
            return HopOutcome(spec.index, spec.name, Outcome.UNAVAILABLE, "unknown_hop_handler",
                              {}, cost, spec.source_tier)
        try:
            findings, reason, outcome, source_url = handler(entity, ctx, state, started)
        except validate.UnsafeInput as exc:
            ctx.note("enrich_hop_refused", hop=spec.name, field=exc.field)
            return HopOutcome(spec.index, spec.name, Outcome.UNSAFE, f"unsafe_input:{exc.field}", {},
                              CostRecord(elapsed_ms=self._ms(started)), spec.source_tier)
        except Exception as exc:  # noqa: BLE001 - a hop failure is a result, not a crash
            ctx.note("enrich_hop_error", hop=spec.name, kind=type(exc).__name__)
            return HopOutcome(spec.index, spec.name, Outcome.FAILED,
                              f"hop_error:{type(exc).__name__}", {},
                              CostRecord(elapsed_ms=self._ms(started)), spec.source_tier)
        requests = 1 if spec.name in ("public_profile", "business_contacts") else 0
        cost = CostRecord(elapsed_ms=self._ms(started), requests=requests)
        return HopOutcome(spec.index, spec.name, outcome, reason, findings, cost,
                          spec.source_tier, source_url)

    def _expired(self, started: float) -> bool:
        return (self.clock() - started) * 1000 > self.hop_budget_ms

    # -- Hop 0: UID ---------------------------------------------------------- #

    def _hop_uid(self, entity: Mapping[str, Any], ctx: CollectContext, state: EnrichCursor,
                 started: float) -> tuple[dict[str, Any], str, Outcome, str | None]:
        found = entity_uid(entity)
        if found is None:
            # Produced state from an earlier run may already hold the identity.
            if state.produced.get("uid"):
                return {}, "", Outcome.EMPTY, None
            return {}, "no_source_url", Outcome.EMPTY, None
        findings: dict[str, Any] = {
            "platform": found.platform,
            "uid": found.uid,
            "canonical_url": found.canonical_url,
            "source_url": found.canonical_url,
            "uid_kind": found.kind,
        }
        if found.handle:
            findings["handle"] = found.handle
        return findings, "", Outcome.OK, found.canonical_url or None

    # -- Hop 1: public profile ---------------------------------------------- #

    def _info(self, entity: Mapping[str, Any], state: EnrichCursor) -> dict[str, Any]:
        info = dict(state.produced)
        for key in ("platform", "handle", "uid", "canonical_url", "display_name", "name",
                    "city", "district", "pin_code", "website", "domain", "company",
                    "business_name", "source_url"):
            if not info.get(key) and entity.get(key):
                info[key] = entity[key]
        if not info.get("display_name") and entity.get("name"):
            info["display_name"] = entity["name"]
        return info

    def _hop_profile(self, entity: Mapping[str, Any], ctx: CollectContext, state: EnrichCursor,
                     started: float) -> tuple[dict[str, Any], str, Outcome, str | None]:
        info = self._info(entity, state)
        platform = str(info.get("platform") or "web")
        candidates = [info.get("canonical_url"), entity.get("source_url"),
                      entity.get("profile_url"), entity.get("url")]
        target = next((str(c) for c in candidates if c and canonical_url(str(c))), "")
        if not target:
            return {}, "no_public_url", Outcome.EMPTY, None
        target = canonical_url(target) or target
        base: dict[str, Any] = {"platform": platform, "source_url": target}
        if info.get("handle"):
            base["handle"] = info["handle"]
        try:
            page = fetch_public_page(ctx, target, platform=platform)
        except FetchError as exc:
            reason = exc.reason or "fetch_failed"
            outcome = Outcome.THROTTLED if reason.startswith("throttled") else Outcome.BLOCKED
            return {**base, "partial": True, "blocked_reason": reason}, reason, outcome, target
        except FetchRefused as exc:
            outcome = Outcome.BLOCKED if "private" in exc.reason or "unsafe" in exc.reason \
                else Outcome.UNAVAILABLE
            return {**base, "partial": True, "blocked_reason": exc.reason}, exc.reason, outcome, target
        if page.status >= 400:
            reason = f"blocked_status:{page.status}"
            return {**base, "partial": True, "blocked_reason": reason}, reason, Outcome.BLOCKED, page.final_url
        wall = detect_auth_wall(page.status, page.final_url, page.text)
        if wall:
            return {**base, "source_url": page.final_url or target, "partial": True,
                    "blocked_reason": wall}, wall, Outcome.BLOCKED, page.final_url or target
        findings = self._parse_profile_page(page, info)
        if not findings.get("profile_text"):
            return {**base, "source_url": page.final_url or target}, "no_profile_text", \
                Outcome.EMPTY, page.final_url or target
        return findings, "", Outcome.OK, findings.get("source_url")

    def _parse_profile_page(self, page: FetchedPage, info: Mapping[str, Any]) -> dict[str, Any]:
        raw = page.text or ""
        final = page.final_url or page.url
        platform = str(info.get("platform") or "web")
        handle = info.get("handle")
        findings: dict[str, Any] = {
            "platform": platform,
            "source_url": final,
            "canonical_url": canonical_url(final) or final,
        }
        if handle:
            findings["handle"] = handle
        text = raw.strip()
        body = ""
        title = ""
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, Mapping):
                chunks: list[str] = []
                for value in data.values():
                    if isinstance(value, str) and value.strip():
                        chunks.append(value.strip()[:2000])
                    elif isinstance(value, list):
                        chunks.extend(str(v)[:500] for v in value if isinstance(v, str))
                body = validate.free_text(" ".join(chunks), max_len=8000)
                title = validate.free_text(str(data.get("name") or data.get("title") or ""), max_len=200)
        if not body:
            try:
                from collectors.tier0 import extract_article  # noqa: PLC0415 - lazy, no cycle
                title, body = extract_article(raw)
            except Exception:  # noqa: BLE001 - fall back to meta + stripped text
                body = validate.free_text(re.sub(r"<[^>]+>", " ", raw), max_len=8000)
        metas = _meta_tags(raw)
        display = _clean_display_name(
            metas.get("og:title") or title or "", str(handle) if handle else "")
        if display:
            findings["display_name"] = display
        description = metas.get("og:description") or metas.get("description") or ""
        if body:
            findings["profile_text"] = body[:4000]
            findings["bio"] = body[:1000]
        elif description:
            findings["profile_text"] = validate.free_text(description, max_len=4000)
            findings["bio"] = findings["profile_text"][:1000]
        if description and description not in body:
            findings.setdefault("bio", validate.free_text(description, max_len=1000))
        external = _external_hrefs(final, raw)
        if external:
            findings["profile_urls"] = external
            if not info.get("website"):
                findings["website"] = external[0]
        mailtos = _mailtos(raw)
        if mailtos:
            findings["mailtos"] = mailtos
        pin = _PIN_RE.search(body or title or description)
        if pin:
            try:
                findings["pin_code"] = validate.pin_code(pin.group(0))
            except validate.UnsafeInput:
                pass
        socid = _socid_extract(raw, final)
        if socid:
            scalars = {k: v for k, v in socid.items()
                       if isinstance(v, (str, int, float)) and str(v).strip()}
            if scalars:
                findings["socid"] = {k: validate.free_text(str(v), max_len=200)
                                     for k, v in list(scalars.items())[:20]}
            display_socid = socid.get("fullname") or socid.get("name") or socid.get("display_name")
            if display_socid and not findings.get("display_name"):
                cleaned = _clean_display_name(str(display_socid), str(handle) if handle else "")
                if cleaned:
                    findings["display_name"] = cleaned
            bio_socid = socid.get("about") or socid.get("bio") or socid.get("description")
            if bio_socid and not findings.get("bio"):
                findings["bio"] = validate.free_text(str(bio_socid), max_len=1000)
            uid_socid = socid.get("uid") or socid.get("id")
            if uid_socid:
                findings["external_uid"] = validate.free_text(str(uid_socid), max_len=100)
            links_socid = (socid.get("links") or socid.get("urls")
                           or socid.get("website_url") or socid.get("website"))
            if isinstance(links_socid, str):
                links_socid = [links_socid]
            if isinstance(links_socid, (list, tuple)):
                merged_links = list(findings.get("profile_urls") or [])
                for link in links_socid:
                    canon_link = canonical_url(str(link))
                    if canon_link and canon_link not in merged_links:
                        merged_links.append(canon_link)
                if merged_links:
                    findings["profile_urls"] = merged_links[:10]
        return findings

    # -- Hop 2: identity pivots ---------------------------------------------- #

    def _resolve_searcher(self, ctx: CollectContext) -> Any:
        if self.searcher is not None:
            return self.searcher
        injected = ctx.settings.get("searxng_searcher")
        if injected is not None:
            return injected
        base = ctx.settings.get("searxng_base_url") or ctx.settings.get("searxng_url")
        if base:
            return SearxPublicSearcher(str(base))
        return SearxPublicSearcher.from_env()

    @staticmethod
    def _coerce_hits(raw: Any, limit: int) -> list[dict[str, Any]]:
        if isinstance(raw, Mapping):
            return parse_searx_results(list(raw.get("results") or []), limit=limit)
        if isinstance(raw, (list, tuple)):
            return parse_searx_results(list(raw), limit=limit)
        return []

    def _hop_pivots(self, entity: Mapping[str, Any], ctx: CollectContext, state: EnrichCursor,
                    started: float) -> tuple[dict[str, Any], str, Outcome, str | None]:
        searcher = self._resolve_searcher(ctx)
        if searcher is None:
            return {}, "searxng_not_configured", Outcome.UNAVAILABLE, None
        info = self._info(entity, state)
        handle = str(info.get("handle") or "")
        display = str(info.get("display_name") or info.get("name") or "")
        city = str(info.get("city") or info.get("district") or "")
        queries: list[str] = []
        if handle:
            queries.append(f'"{handle}"')
        if display and city:
            queries.append(f'"{display}" {city}')
        elif display:
            queries.append(f'"{display}"')
        elif handle:
            queries.append(f"@{handle}")
        deduped = list(dict.fromkeys(q for q in queries if q.strip()))
        if not deduped:
            return {}, "no_pivot_key", Outcome.EMPTY, None
        scored: dict[str, dict[str, Any]] = {}
        errors = 0
        budget_hit = False
        fmt = ""
        for query in deduped[: max(0, self.max_search_queries)]:
            if self._expired(started):
                break
            try:
                try:
                    raw = searcher.search(query, limit=self.max_search_results)
                except TypeError:
                    raw = searcher.search(query)  # a plain callable seam
            except SearxBudgetExhausted:
                budget_hit = True
                break
            except Exception as exc:  # noqa: BLE001 - one bad query must not kill the hop
                errors += 1
                ctx.note("enrich_pivot_failed", kind=type(exc).__name__)
                continue
            fmt = str(getattr(searcher, "last_format", "") or fmt)
            for hit in self._coerce_hits(raw, self.max_search_results):
                url = str(hit.get("url") or "")
                key = canonical_url(url) or url
                if key and key not in scored:
                    scored[key] = score_pivot_hit(info, hit)
        if not scored and errors and not budget_hit:
            return {}, "search_failed", Outcome.UNAVAILABLE, None
        ordered = sorted(scored.values(), key=lambda h: (-int(h["score"]), h["url"]))[:10]
        matched = [h["url"] for h in ordered if h["decision"] in ("merge", "review")]
        findings: dict[str, Any] = {"pivot_hits": ordered, "matched_profiles": matched}
        if fmt:
            findings["search_format"] = fmt
        if budget_hit:
            findings["search_budget_exhausted"] = True
        if matched:
            return findings, "", Outcome.OK, matched[0]
        reason = "budget_exhausted" if budget_hit and not ordered else \
            "no_confident_pivot" if ordered else "no_pivot_hits"
        return findings, reason, Outcome.EMPTY, None

    # -- Hop 3: email candidates ---------------------------------------------- #

    def _hop_emails(self, entity: Mapping[str, Any], ctx: CollectContext, state: EnrichCursor,
                   started: float) -> tuple[dict[str, Any], str, Outcome, str | None]:
        info = self._info(entity, state)
        texts: list[tuple[Any, ...]] = []
        profile_text = state.produced.get("profile_text")
        if profile_text:
            texts.append((state.produced.get("source_url") or info.get("source_url") or "",
                          str(profile_text), "platform_primary", "page"))
        if state.produced.get("bio"):
            texts.append((state.produced.get("source_url") or "", str(state.produced["bio"]),
                          "platform_primary", "page"))
        for hit in state.produced.get("pivot_hits") or ():
            if isinstance(hit, Mapping):
                texts.append((hit.get("url") or "", f"{hit.get('title', '')} {hit.get('content', '')}",
                              "cross_match", "snippet"))
        for key in ("bio", "text", "headline", "description"):
            if entity.get(key):
                texts.append((entity.get("source_url") or info.get("source_url") or "",
                              str(entity[key]), "cross_match", "page"))
        extra = [(str(a), str(state.produced.get("source_url") or info.get("source_url") or ""),
                  "platform_primary") for a in (state.produced.get("mailtos") or ())]
        candidates = extract_email_candidates(texts, extra_addresses=extra, entity_info=info)
        if not candidates:
            return {}, "no_public_email", Outcome.EMPTY, None
        findings: dict[str, Any] = {
            "email_candidates": candidates,
            "email": candidates[0]["email"],
            "source_url": candidates[0].get("source_url"),
        }
        return findings, "", Outcome.OK, candidates[0].get("source_url")

    # -- Hop 4: business contacts --------------------------------------------- #

    def _hop_business(self, entity: Mapping[str, Any], ctx: CollectContext, state: EnrichCursor,
                      started: float) -> tuple[dict[str, Any], str, Outcome, str | None]:
        info = self._info(entity, state)
        platform = str(info.get("platform") or "")
        is_business = bool(
            entity.get("is_business") or info.get("company") or info.get("business_name")
            or platform in ("gmb",) or entity.get("gstin") or entity.get("cin")
            or info.get("website") or entity.get("website")
            or (platform == "web" and (info.get("canonical_url") or entity.get("source_url")))
        )
        findings: dict[str, Any] = {}
        # Registry keys already held: shape-validate, never invent.
        for key, check in (("gstin", validate_gstin),):
            raw_gstin = str(entity.get(key) or info.get(key) or "")
            if raw_gstin:
                try:
                    findings[key] = check(raw_gstin)
                    checksum_ok = gstin_checksum_ok(findings[key])
                    findings["gstin_checksum"] = "valid" if checksum_ok else "invalid"
                    ctx.note("gstin_checksum_valid" if checksum_ok else "gstin_checksum_invalid")
                except validate.UnsafeInput:
                    ctx.note("registry_gstin_refused")
        cin = str(entity.get("cin") or "")
        if cin and MCA_RE.match(cin.upper()):
            findings["cin"] = cin.upper()
        if not is_business:
            if findings:
                return findings, "", Outcome.OK, findings.get("source_url")
            return {}, "not_business_entity", Outcome.EMPTY, None
        targets: list[str] = []
        for cand in (entity.get("website"), info.get("website"), entity.get("domain"),
                     info.get("canonical_url") if platform in ("web", "gmb") else None,
                     entity.get("source_url") if platform in ("web", "gmb") else None):
            if cand:
                text = str(cand).strip()
                if "://" not in text:
                    text = "https://" + text.split("/")[0]
                canon = canonical_url(text)
                if canon and canon not in targets:
                    targets.append(canon)
        fetched_any = False
        for target in targets[: max(0, self.max_business_fetches)]:
            if self._expired(started):
                break
            try:
                page = fetch_public_page(ctx, target, platform=platform or "web")
            except (FetchError, FetchRefused) as exc:
                ctx.note("enrich_business_fetch_failed", kind=type(exc).__name__)
                continue
            if page.status >= 400 or detect_auth_wall(page.status, page.final_url, page.text):
                continue
            fetched_any = True
            findings.setdefault("source_url", page.final_url or target)
            self._merge_business_page(findings, page, info)
            # Contact/about-page following (bounded, same Tier0 seam): the
            # homepage rarely carries the inbox; site_enricher owns link choice.
            try:
                from collectors.site_enricher import _find_contact_links  # noqa: PLC0415
            except Exception:  # noqa: BLE001 - enrichment must never hard-fail here
                _find_contact_links = None  # type: ignore[assignment]
            if _find_contact_links is not None:
                for link in _find_contact_links(page.final_url or target, page.text or "", limit=2):
                    if self._expired(started):
                        break
                    try:
                        cpage = fetch_public_page(ctx, link, platform=platform or "web")
                    except (FetchError, FetchRefused):
                        continue
                    if cpage.status >= 400 or detect_auth_wall(cpage.status, cpage.final_url, cpage.text):
                        continue
                    fetched_any = True
                    self._merge_business_page(findings, cpage, info)
        # Geo from a validated PIN (local index only; no network).
        pin = findings.get("pin_code") or info.get("pin_code")
        index = ctx.settings.get("pin_index")
        if index is not None and pin:
            try:
                record = index.resolve(pin)
                if record is not None:
                    for key, value in dict(record.as_entity_columns()).items():
                        findings.setdefault(key, value)
            except Exception as exc:  # noqa: BLE001 - geocoder is best-effort
                ctx.note("enrich_geo_failed", kind=type(exc).__name__)
        if not findings.get("phone_e164") and not self._expired(started):
            self._gmaps_fill(findings, entity, info, ctx)
        contact_keys = [k for k in ("phone_e164", "website", "domain", "address", "pin_code",
                                    "opening_hours", "gstin", "cin", "lat", "lng") if findings.get(k)]
        if not contact_keys:
            reason = "no_business_contact_page" if not fetched_any else "no_public_business_contacts"
            return findings, reason, Outcome.EMPTY, findings.get("source_url")
        return findings, "", Outcome.OK, findings.get("source_url")

    def _gmaps_fill(self, findings: dict[str, Any], entity: Mapping[str, Any],
                    info: Mapping[str, Any], ctx: CollectContext) -> None:
        """Maps fast-mode fill for website-less businesses (one CDP render max)."""
        try:
            from collectors import gmaps_fast  # noqa: PLC0415 - lazy optional browser path
        except Exception:  # noqa: BLE001 - enrichment must never hard-fail here
            return
        name = str(entity.get("company") or info.get("company")
                   or entity.get("display_name") or info.get("display_name")
                   or entity.get("name") or "").strip()
        city = str(entity.get("city") or info.get("city") or "").strip()
        query = " ".join(part for part in (name.replace("_", " "), city) if part).strip()
        if len(query) < 3 or not name:
            return
        try:
            pick = gmaps_fast.pick_best(gmaps_fast.search_businesses(query), name)
        except Exception:  # noqa: BLE001 - browser path is best-effort only
            return
        if not pick:
            return
        if pick.get("phone_e164") and not findings.get("phone_e164"):
            findings["phone_e164"] = pick["phone_e164"]
            findings["phone"] = pick["phone_e164"]
        if pick.get("name") and not findings.get("business_name"):
            findings["business_name"] = pick["name"]
        if pick.get("address") and not findings.get("address"):
            findings["address"] = pick["address"]
        if pick.get("opening_hours") and not findings.get("opening_hours"):
            findings["opening_hours"] = pick["opening_hours"]
        findings["gmaps_match"] = str(pick.get("name") or "")
        ctx.note("gmaps_fast_filled")

    def _merge_business_page(self, findings: dict[str, Any], page: FetchedPage,
                             info: Mapping[str, Any]) -> None:
        raw = page.text or ""
        jsonld = parse_jsonld_business(raw)
        for key in ("address", "city", "state", "pin_code", "opening_hours", "business_name"):
            if jsonld.get(key) and not findings.get(key):
                findings[key] = jsonld[key]
        phones: list[str] = []
        if jsonld.get("telephone_raw"):
            found = validate_indian_mobile(str(jsonld["telephone_raw"]))
            if found:
                phones.append(found)
        phones.extend(p for p in extract_indian_mobiles(raw) if p not in phones)
        if phones and not findings.get("phone_e164"):
            findings["phone_e164"] = phones[0]
            findings["phone"] = phones[0]
        if not findings.get("pin_code"):
            match = _PIN_RE.search(raw)
            if match:
                try:
                    findings["pin_code"] = validate.pin_code(match.group(0))
                except validate.UnsafeInput:
                    pass
        if not findings.get("opening_hours"):
            hours = [validate.free_text(m.group(0), max_len=200)
                     for m in list(_HOURS_RE.finditer(raw))[:5]]
            hours = [h for h in hours if re.search(r"\d", h)]
            if hours:
                findings["opening_hours"] = hours
        host = _host_of(page.final_url or page.url).removeprefix("www.")
        if host:
            findings.setdefault("website", f"https://{host}")
            findings.setdefault("domain", host)
        if not findings.get("gstin"):
            for candidate in _GSTIN_SEARCH_RE.findall(raw.upper()):
                try:
                    findings["gstin"] = validate_gstin(candidate)
                    findings["gstin_checksum"] = (
                        "valid" if gstin_checksum_ok(findings["gstin"]) else "invalid")
                    break
                except validate.UnsafeInput:
                    continue
        if not findings.get("cin"):
            match = _MCA_SEARCH_RE.search(raw.upper())
            if match:
                findings["cin"] = match.group(0)
        if jsonld.get("url_raw") and not findings.get("website"):
            canon = canonical_url(str(jsonld["url_raw"]))
            if canon:
                findings["website"] = canon
                findings["domain"] = _host_of(canon).removeprefix("www.")
        cf_extra: list[tuple[str, str, str]] = []
        try:
            from collectors.site_enricher import decode_cf_email  # noqa: PLC0415
            for cf_hex in re.findall(r'(?:data-cfemail="|/cdn-cgi/l/email-protection#)([0-9a-fA-F]{6,})', raw):
                decoded_cf = decode_cf_email(cf_hex)
                if decoded_cf:
                    cf_extra.append((decoded_cf, page.final_url or page.url or "", "cross_match"))
        except Exception:  # noqa: BLE001 - CF decode is additive only
            cf_extra = []
        cands = extract_email_candidates(
            [((page.final_url or page.url), raw, "cross_match", "page")],
            extra_addresses=cf_extra, entity_info=info)
        if cands:
            existing = list(findings.get("email_candidates") or [])
            seen = {str(c.get("email")) for c in existing if isinstance(c, Mapping)}
            for cand in cands:
                if cand["email"] not in seen:
                    existing.append(cand)
            findings["email_candidates"] = sorted(existing, key=lambda c: -int(c["confidence"]))[:5]
            findings.setdefault("email", findings["email_candidates"][0]["email"])

    # -- misc --------------------------------------------------------------- #

    def _spec(self, index: int) -> HopSpec | None:
        for spec in self.hops:
            if spec.index == int(index):
                return spec
        return None

    def _permitted(self, spec: HopSpec) -> bool:
        return bool(spec.enabled)

    def _ms(self, started: float) -> int:
        return max(0, int((self.clock() - started) * 1000))


# --------------------------------------------------------------------------- #
# India registry formats (preserved verbatim in behaviour)
# --------------------------------------------------------------------------- #

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
PAN_SHAPE_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
GSTIN_STATE_CODES = frozenset(
    f"{n:02d}" for n in (
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21,
        22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37,
    )
)
MCA_RE = re.compile(r"^[UO][0-9]{5}[A-Z]{2}[0-9]{4}(?:[A-Z]{3}|[A-Z][0-9]{2})[0-9]{6}$")

#: Unanchored variants for finding registry keys inside fetched page text.
_GSTIN_SEARCH_RE = re.compile(r"(?<![A-Z0-9])[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z](?![A-Z0-9])")
_MCA_SEARCH_RE = re.compile(r"(?<![A-Z0-9])[UO][0-9]{5}[A-Z]{2}[0-9]{4}(?:[A-Z]{3}|[A-Z][0-9]{2})[0-9]{6}(?![A-Z0-9])")


def _socid_extract(raw: str, final_url: str) -> dict[str, Any]:
    """Guarded socid-extractor pass over already-fetched HTML (never fetches).

    Returns {} when the package is absent or no scheme extracts anything ?
    additive only; the generic meta/article parse stays authoritative.
    """
    try:
        from socid_extractor import extract as _socid_impl  # noqa: PLC0415 - lazy optional dep
    except Exception:  # noqa: BLE001 - optional dependency, degrade silently
        return {}
    try:
        out = _socid_impl(raw, request_url=final_url)
    except Exception:  # noqa: BLE001 - parser must never break enrichment
        return {}
    return out if isinstance(out, dict) else {}


_GSTIN_CHECK_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_checksum_ok(value: Any) -> bool:
    """Mod-36 check-digit score for a shape-valid GSTIN (never a rejection).

    Standard GSTIN algorithm: over the first 14 characters right-to-left,
    code(point) * alternating factor (2,1,...), sum of (product//36 +
    product%36); check char = (36 - total%36) % 36 mapped through 0-9A-Z.
    Shape validation stays in validate_gstin; this only scores confidence.
    """
    text = re.sub(r"[\s-]+", "", str(value or "")).upper()
    if len(text) != 15:
        return False
    total = 0
    factor = 2
    for ch in reversed(text[:14]):
        idx = _GSTIN_CHECK_CHARS.find(ch)
        if idx < 0:
            return False
        prod = idx * factor
        total += prod // 36 + prod % 36
        factor = 1 if factor == 2 else 2
    return _GSTIN_CHECK_CHARS[(36 - (total % 36)) % 36] == text[14]


def validate_gstin(value: Any) -> str:
    """Structural GSTIN validation (state code + embedded PAN shape).

    The 15th-character checksum is deliberately not enforced locally: the
    published variants disagree, and a validator that rejects real
    businesses fails as data quality. See git history of the pre-public
    chain for the long form; the behaviour is unchanged.
    """
    if not isinstance(value, str):
        raise validate.UnsafeInput("gstin", "must be text")
    text = re.sub(r"[\s-]+", "", value).upper()
    if len(text) != 15 or not GSTIN_RE.match(text):
        raise validate.UnsafeInput("gstin", "not a 15-character GSTIN shape")
    if text[:2] not in GSTIN_STATE_CODES:
        raise validate.UnsafeInput("gstin", "state code is not on the register")
    if not PAN_SHAPE_RE.match(text[2:12]):
        raise validate.UnsafeInput("gstin", "embedded PAN is malformed")
    if text[12] == "O" or text[12] == "I":
        raise validate.UnsafeInput("gstin", "serial block contains an ambiguous glyph")
    return text


def mask_identifier(value: Any) -> str:
    """For logs and job rows: enough to correlate, not enough to reconstruct."""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return text[:2] + "*" * (len(text) - 4) + text[-2:]


#: The waterfall as a table, for the canary probe and the ops screen.
TIER_TABLE: tuple[dict[str, Any], ...] = (
    {"tier": 0, "label": "direct", "share": "~70%", "browser": False, "login": False, "default": "on"},
    {"tier": 1, "label": "rendered", "share": "~20%", "browser": True, "login": False, "default": "on"},
    {"tier": 2, "label": "attested", "share": "~10%", "browser": True, "login": True, "default": "off"},
    {"tier": 3, "label": "crawled", "share": "surge", "browser": True, "login": False, "default": "conditional"},
)
