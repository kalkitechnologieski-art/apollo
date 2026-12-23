"""Normalisation of raw SearXNG results into lead records.

* canonical URLs (lowercase host, no ``www.``, no tracking params, no fragment,
  default ports and trailing slashes removed, youtube short links expanded),
* platform classification,
* dedupe by canonical URL (within a query and across the whole run),
* noise-domain dropping,
* snippet cleanup.

Public-data only: this module only *reads* result metadata returned by the
self-hosted SearXNG.  It never fetches the result URLs -- no direct LinkedIn
(or any other site) requests happen anywhere in this package.
"""

from __future__ import annotations

import html
import re
import urllib.parse
from typing import Iterable

#: Query params that only carry tracking/share information.
TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid",
        "ref", "ref_src", "ref_url", "s", "si", "trk", "lipi", "share",
    }
)

#: Domains that never produce leads (encyclopedic / content farms / schema).
DEFAULT_NOISE: frozenset[str] = frozenset(
    {
        "wikipedia.org", "wikimedia.org", "fandom.com", "britannica.com",
        "w3.org", "schema.org", "pinterest.com", "pinterest.co.uk",
        "answers.microsoft.com", "support.google.com",
    }
)

_DEFAULT_PORTS = {"http": 80, "https": 443}
_TAG = re.compile(r"<[^>]+>")


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _bare_host(host: str) -> str:
    host = host.rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    for prefix in ("m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def canonicalize_url(url: str) -> str:
    """Return a canonical form of ``url`` or ``""`` if it is not a web URL."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    host = _bare_host((parts.hostname or "").lower())
    if not host:
        return ""
    # youtube short links -> watch URL
    if host == "youtu.be":
        video_id = parts.path.strip("/")
        if video_id:
            return f"https://youtube.com/watch?v={video_id}"
        return ""
    netloc = host
    port = parts.port if parts.port not in (None, _DEFAULT_PORTS.get(scheme)) else None
    if port:
        netloc = f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    kept = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
    ]
    kept.sort()
    query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def classify_platform(url_or_host: str) -> str:
    """Map a URL (or bare host) to a platform bucket."""
    if "://" in url_or_host:
        host = _host(url_or_host)
        path = urllib.parse.urlsplit(url_or_host).path
    else:
        host = _bare_host(url_or_host.lower())
        path = ""
    host = _bare_host(host)
    if host.endswith("linkedin.com"):
        return "linkedin"
    if host.endswith("instagram.com"):
        return "instagram"
    if host.endswith("facebook.com") or host.endswith("fb.com") or host == "fb.me":
        return "facebook"
    if host.endswith("x.com") or host.endswith("twitter.com"):
        return "x"
    if host.endswith("reddit.com"):
        return "reddit"
    if host.endswith("quora.com"):
        return "quora"
    if host in ("t.me", "telegram.me") or host.endswith("telegram.org"):
        return "telegram"
    if host.endswith("youtube.com") or host == "youtu.be":
        return "youtube"
    if (
        host == "g.page"
        or host.endswith("business.site")
        or (host.endswith("google.com") and path.startswith(("/maps", "/business", "/local")))
        or (host == "maps.google.com")
    ):
        return "gbp"
    return "other"


def is_noise(url: str, noise_domains: Iterable[str] = DEFAULT_NOISE) -> bool:
    host = _bare_host(_host(url))
    return any(host == d or host.endswith("." + d) for d in noise_domains)


def clean_text(text: str | None, limit: int = 300) -> str:
    if not text:
        return ""
    text = html.unescape(_TAG.sub(" ", text))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def normalize_results(
    raw_results: Iterable[dict],
    seen: set[str] | None = None,
    *,
    max_per_query: int = 20,
    noise_domains: Iterable[str] = DEFAULT_NOISE,
) -> list[dict]:
    """Normalise, classify, noise-drop and de-duplicate raw results.

    ``seen`` holds canonical URLs already emitted during this run; it is
    updated in place so cross-query duplicates are dropped too.
    """
    seen = seen if seen is not None else set()
    out: list[dict] = []
    for raw in raw_results:
        if len(out) >= max_per_query:
            break
        url = (raw.get("url") or "").strip()
        canon = canonicalize_url(url)
        if not canon or canon in seen:
            continue
        if is_noise(canon, noise_domains):
            continue
        engines = raw.get("engines") or ([raw["engine"]] if raw.get("engine") else [])
        try:
            score = float(raw.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        seen.add(canon)
        out.append(
            {
                "url": url,
                "canonical_url": canon,
                "title": clean_text(raw.get("title"), 200),
                "snippet": clean_text(raw.get("content") or raw.get("snippet")),
                "platform": classify_platform(canon),
                "engines": sorted({str(e) for e in engines}),
                "score": round(score, 4),
            }
        )
    return out
