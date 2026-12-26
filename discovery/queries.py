"""Query template library for the Kalki discovery lane.

Design goals
------------
* **Strict quoting** -- every term that comes from a niche definition is wrapped
  in double quotes and embedded quotes are stripped, so a term can never change
  the structure of a dork.
* **Per source templates** -- ``site:`` / keyword dorks keep results focused on
  high-intent pages (profiles, posts, review pages, job ads, threads) instead
  of generic content.
* **Hard caps** -- a single source can never explode into hundreds of requests.

Public-data only: these are ordinary search-engine queries.  Nothing here
authenticates, bypasses a paywall/login wall or fetches a result page directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_QUERY_CHARS = 256
MAX_QUERIES_PER_SOURCE = 8

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_WS = re.compile(r"\s+")

#: Niche definitions.  ``roles`` are the intent-bearing terms, ``core`` is the
#: broad term used for community/reddit queries, ``cities`` seeds local dorks.
NICHES: dict[str, dict] = {
    "vastu": {
        "core": "vastu",
        "roles": ["vastu consultant", "vastu expert", "vastu shastra consultant"],
        "cities": ["Indore", "Bhopal"],
        "subreddits": ["indore", "india"],
    },
    "astrology": {
        "core": "astrologer",
        "roles": ["astrologer", "jyotish consultant", "kundali astrologer"],
        "cities": ["Indore", "Ujjain"],
        "subreddits": ["indore", "IndianAstrology"],
    },
    "tech_saas": {
        "core": "saas",
        "roles": ["saas founder", "software agency", "b2b saas"],
        "cities": ["Indore", "Bangalore"],
        "subreddits": ["SaaS", "developersIndia"],
    },
    "real_estate": {
        "core": "real estate",
        "roles": ["new residential projects", "residential projects booking",
                  "real estate developers projects"],
        "cities": ["Pune", "Mumbai", "Thane", "Nagpur"],
        "subreddits": ["pune", "realestateindia"],
    },
}

SOURCES: tuple[str, ...] = (
    "linkedin_profiles",
    "linkedin_posts",
    "instagram",
    "reviews",
    "hiring",
    "reddit",
)

#: Friendly CLI aliases -> concrete sources.
SOURCE_ALIASES: dict[str, tuple[str, ...]] = {
    "all": SOURCES,
    "linkedin": ("linkedin_profiles", "linkedin_posts"),
    **{s: (s,) for s in SOURCES},
}

#: Template placeholders: {role_q} {core_q} {city_q} {subreddit}.
#: Ordered by priority: when a source hits its cap the later ones are dropped.
TEMPLATES: dict[str, tuple[str, ...]] = {
    "linkedin_profiles": (
        "site:linkedin.com/in/ {role_q} {city_q}",
        'site:linkedin.com/in/ {role_q} ("founder" OR "director" OR "consultant")',
        'site:linkedin.com/in/ {role_q} ("Madhya Pradesh" OR "MP")',
    ),
    "linkedin_posts": (
        "site:linkedin.com/posts/ {role_q} {city_q}",
        'site:linkedin.com/posts/ {core_q} ("DM me" OR "contact me" OR "recommend")',
    ),
    "instagram": (
        "site:instagram.com {role_q} {city_q}",
        'site:instagram.com {core_q} {city_q} ("DM" OR "book" OR "consultation")',
    ),
    "reviews": (
        '{role_q} {city_q} ("google reviews" OR "customer reviews")',
        "{role_q} {city_q} site:justdial.com",
        "{role_q} {city_q} site:sulekha.com",
    ),
    "hiring": (
        '("hiring" OR "we are hiring" OR "job opening") {role_q} {city_q}',
        "site:linkedin.com/jobs/ {role_q} {city_q}",
        "site:naukri.com {role_q} {city_q}",
    ),
    "reddit": (
        "site:reddit.com {core_q} {city_q}",
        "site:reddit.com/r/{subreddit} {core_q}",
    ),
}


@dataclass(frozen=True)
class QuerySpec:
    """One planned search request."""

    q: str
    niche: str
    source: str
    city: str | None = None

    def as_dict(self) -> dict:
        return {"q": self.q, "niche": self.niche, "source": self.source, "city": self.city}


def quote_term(term: str) -> str:
    """Quote a term for a dork, neutralising anything that could break it."""
    cleaned = _WS.sub(" ", _CONTROL.sub(" ", term)).strip().replace('"', "")
    if not cleaned:
        raise ValueError("empty search term")
    return f'"{cleaned}"'


def _squeeze(text: str) -> str:
    return _WS.sub(" ", text).strip()


def format_template(
    template: str,
    *,
    role: str,
    core: str,
    city: str | None,
    subreddit: str | None,
) -> str:
    q = template.format(
        role_q=quote_term(role),
        core_q=quote_term(core),
        city_q=quote_term(city) if city else "",
        subreddit=subreddit or "",
    )
    q = _squeeze(q)
    if len(q) > MAX_QUERY_CHARS:
        raise ValueError(f"query too long ({len(q)} > {MAX_QUERY_CHARS}): {q[:60]}...")
    if q.count('"') % 2:
        raise ValueError(f"unbalanced quotes in query: {q}")
    return q


def resolve_niches(niche: str) -> tuple[str, ...]:
    if niche == "all":
        return tuple(NICHES)
    if niche not in NICHES:
        raise ValueError(f"unknown niche {niche!r}; choose from {sorted(NICHES)} or 'all'")
    return (niche,)


def resolve_sources(source: str) -> tuple[str, ...]:
    try:
        return SOURCE_ALIASES[source]
    except KeyError:
        raise ValueError(
            f"unknown source {source!r}; choose from {sorted(SOURCE_ALIASES)}"
        ) from None


def build_queries(
    niche: str,
    source: str,
    city: str | None = None,
    max_queries: int = MAX_QUERIES_PER_SOURCE,
) -> list[QuerySpec]:
    """Build de-duplicated query specs for one niche/source pair (capped)."""
    if niche not in NICHES:
        raise ValueError(f"unknown niche {niche!r}")
    if source not in TEMPLATES:
        raise ValueError(f"unknown source {source!r}")
    spec = NICHES[niche]
    city = city or spec["cities"][0]
    out: list[QuerySpec] = []
    seen: set[str] = set()
    for template in TEMPLATES[source]:
        for role in spec["roles"]:
            q = format_template(
                template,
                role=role,
                core=spec["core"],
                city=city,
                subreddit=spec["subreddits"][0],
            )
            if q in seen:
                continue
            seen.add(q)
            out.append(QuerySpec(q=q, niche=niche, source=source, city=city))
            if len(out) >= max_queries:
                return out
    # reddit template with the second subreddit, only if room is left
    if source == "reddit" and len(spec["subreddits"]) > 1 and len(out) < max_queries:
        q = format_template(
            "site:reddit.com/r/{subreddit} {core_q}",
            role=spec["roles"][0],
            core=spec["core"],
            city=city,
            subreddit=spec["subreddits"][1],
        )
        if q not in seen:
            out.append(QuerySpec(q=q, niche=niche, source=source, city=city))
    return out


def collect_queries(
    niches: tuple[str, ...],
    sources: tuple[str, ...],
    city: str | None = None,
    per_source: int = MAX_QUERIES_PER_SOURCE,
    total_cap: int | None = None,
) -> list[QuerySpec]:
    """Cross product of niches x sources, round-robin so every source gets a
    fair share before any source gets a second query."""
    buckets = [
        build_queries(n, s, city=city, max_queries=per_source)
        for n in niches
        for s in sources
    ]
    out: list[QuerySpec] = []
    seen: set[str] = set()
    index = 0
    while any(index < len(b) for b in buckets):
        for bucket in buckets:
            if index < len(bucket):
                spec = bucket[index]
                if spec.q not in seen:
                    seen.add(spec.q)
                    out.append(spec)
                    if total_cap is not None and len(out) >= total_cap:
                        return out
        index += 1
    return out
