"""Hard-coded public source map for the Kalki discovery lanes.

This module is the *map*, not a fetcher: every source the hourly job may touch
is declared here exactly once, with its cadence, request budget, pacing floor,
endpoint template and parser name. ``lanes.py`` executes this map; adding a
source later is one entry here plus one parser in ``lanes.py`` (see
docs/PUBLIC_SIGNAL_ARCHITECTURE.md).

Rules baked into the map (from discovery/README.md, non-negotiable):

* **No platform accounts, no proxies, no cookies, no credentials.** Every
  enabled lane is a public document endpoint a browser could fetch logged-out:
  self-hosted SearXNG JSON, public RSS feeds, the public ``t.me/s/`` web
  preview, and public ATS JSON boards.
* **Direct Instagram / LinkedIn / Facebook fetching stays OUT.** Those are
  login-walled; collectors/sessions.py classifies their shells as
  ``auth_wall``. We surface them only as SearXNG SERP metadata (the existing
  ``searxng_dorks`` lane), never by fetching the platform ourselves.
* **Pacing >= 2s** between request starts on every source (enforced in
  lanes.py fetchers and client.py for SearXNG), with hard per-run budgets.
"""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass

try:  # discovery/ is the working dir for run.py/lanes.py; repo-root imports in tests
    from queries import NICHES
except ImportError:  # pragma: no cover - package-style import fallback
    from .queries import NICHES  # type: ignore

ALL_NICHES: tuple[str, ...] = tuple(NICHES)  # ("vastu", "astrology", "tech_saas") in definition order


@dataclass(frozen=True)
class SourceSpec:
    """One row of the hard-coded source map."""

    id: str
    kind: str  # parser/dispatch kind understood by lanes.py
    platforms: tuple[str, ...]
    niches: tuple[str, ...]
    cadence_s: int
    budget_cap: int  # max HTTP requests for this source per hourly run (retries included)
    pacing_s: float
    template: str
    parser: str
    enabled: bool = True
    notes: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "platforms": list(self.platforms),
            "niches": list(self.niches),
            "cadence_s": self.cadence_s,
            "budget_cap": self.budget_cap,
            "pacing_s": self.pacing_s,
            "template": self.template,
            "parser": self.parser,
            "enabled": self.enabled,
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# Seeds (small, documented, operator-extensible)
# ---------------------------------------------------------------------------

#: Google News RSS is queried per niche term x niche default city. The queries
#: are built from queries.py niche definitions so the two lanes can never drift
#: apart on what "vastu" / "astrologer" / "saas" mean.
GOOGLE_NEWS_TEMPLATE = "https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"

#: Reddit subreddits actually used: exactly the ``subreddits`` seeds in
#: queries.NICHES (vastu: indore, india; astrology: indore, IndianAstrology;
#: tech_saas: SaaS, developersIndia). Nothing else is fetched from Reddit.
REDDIT_SUBREDDITS: dict[str, tuple[str, ...]] = {
    niche: tuple(spec["subreddits"]) for niche, spec in NICHES.items()
}
REDDIT_TEMPLATE = "https://www.reddit.com/r/{subreddit}/hot.rss"

#: Telegram public-preview channels (https://t.me/s/<channel>) per niche.
#: Only channels verified on 2026-12-24 from the VPS to return real
#: ``tgme_widget_message`` blocks (not the generic Contact/View shell that
#: t.me/s/ serves for non-preview handles) are seeded:
#:   tech_saas: founders, yourstoryofficial, ProductManagement
#:   vastu:     indore (the primary niche city channel; topic relevance is a
#:              downstream gate decision, the lane records text faithfully)
#:   astrology: [] -- no India-astrology handle probed on 2026-12-24 returned
#:              widget messages (astrotalk/astrosage/jyotish/vastushastra etc.
#:              all returned Contact/View shells with 0 messages). Do not
#:              invent one: add a verified handle here and the lane runs it.
TELEGRAM_CHANNELS: dict[str, tuple[str, ...]] = {
    "vastu": ("indore",),
    "astrology": (),
    "tech_saas": ("founders", "yourstoryofficial", "ProductManagement"),
    "real_estate": (),
}
TELEGRAM_TEMPLATE = "https://t.me/s/{channel}"

#: Public ATS job-board JSON endpoints. Seeds are small and were probed live
#: on 2026-12-24 (HTTP 200 + job rows). Hiring is a tech_saas signal here;
#: the same boards are not dressed up as vastu/astrology leads.
ATS_TEMPLATES: dict[str, str] = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "lever": "https://api.lever.co/v0/postings/{slug}",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
ATS_BOARDS: tuple[dict, ...] = (
    {"kind": "greenhouse", "slug": "stripe", "niche": "tech_saas", "company": "Stripe"},
    {"kind": "greenhouse", "slug": "coinbase", "niche": "tech_saas", "company": "Coinbase"},
    {"kind": "lever", "slug": "palantir", "niche": "tech_saas", "company": "Palantir"},
    {"kind": "ashby", "slug": "Linear", "niche": "tech_saas", "company": "Linear"},
    {"kind": "ashby", "slug": "Notion", "niche": "tech_saas", "company": "Notion"},
)

#: YouTube RSS needs a channel_id per channel. No operator-verified channel-id
#: seeds are documented yet, so the lane is DISABLED (budget_cap=0) rather
#: than guessing IDs -- a wrong UC... id silently harvests a stranger's feed.
# Operator-verified 2026-12-26: channel ids taken from Yandex SERP channel
# URLs for niche queries, then each RSS feed fetched live (15 entries each).
# tech_saas/real_estate stay empty until a channel is verified the same way.
YOUTUBE_CHANNEL_IDS: dict[str, tuple[str, ...]] = {
    "vastu": ("UCjgVUVIqGlJpG21tWSIwWJA", "UCgzANmgMLMeJwtG7lIiKQWw"),
    "astrology": ("UCx6odiSMspqoRE_AyCfoluA", "UCOrm0XMUnkU8KQQGZ_-DKZA", "UCBR3uhSnVqwL3dU-8_4y7QQ"),
    "tech_saas": (),
    "real_estate": (),
}
YOUTUBE_TEMPLATE = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
MAHARERA_TEMPLATE = "https://www.maharera.maharashtra.gov.in/projects-search-result?page={page}"
HN_ALGOLIA_TEMPLATE = "https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=25&query={q}"

#: Direct fetching of these platforms is deliberately out of scope: their
#: public web shells are login-walled (collectors/sessions.py classifies such
#: responses ``auth_wall``). They remain reachable only as SearXNG SERP
#: metadata via searxng_dorks, and via logged-in tier2 bursts later (unchanged).
AUTH_WALLED_EXCLUDED: tuple[dict, ...] = (
    {"platform": "linkedin", "status": "auth_wall",
     "note": "No direct fetch: linkedin.com serves login shells to logged-out clients. SERP metadata only (searxng_dorks)."},
    {"platform": "instagram", "status": "auth_wall",
     "note": "No direct fetch: instagram.com is login-gated. SERP metadata only (searxng_dorks)."},
    {"platform": "facebook", "status": "auth_wall",
     "note": "No direct fetch: facebook.com is login-gated. SERP metadata only (searxng_dorks)."},
)


# ---------------------------------------------------------------------------
# The map
# ---------------------------------------------------------------------------

SOURCES: tuple[SourceSpec, ...] = (
    SourceSpec(
        id="searxng_dorks",
        kind="searxng_dorks",
        platforms=("linkedin", "instagram", "facebook", "x", "reddit", "quora",
                   "telegram", "youtube", "gbp", "other"),
        niches=ALL_NICHES,
        cadence_s=3600,
        budget_cap=40,  # mirrors run.py --budget default; self-hosted instance only
        pacing_s=2.0,
        template="{SEARXNG_URL}/search?q={q}&format=json&categories=web",
        parser="normalize.normalize_results",
        notes="Existing queries.py dorks via self-hosted SearXNG (127.0.0.1:8888). "
              "Result URLs are never fetched; only SERP metadata is kept.",
    ),
    SourceSpec(
        id="google_news_rss",
        kind="google_news_rss",
        platforms=("other",),
        niches=ALL_NICHES,
        cadence_s=3600,
        budget_cap=12,
        pacing_s=3.0,
        template=GOOGLE_NEWS_TEMPLATE,
        parser="lanes.parse_rss_feed",
        notes="Public RSS, no key. Queries per niche term x default city from queries.NICHES. "
              "Article platform is classified from the item URL by normalize.classify_platform.",
    ),
    SourceSpec(
        id="reddit_rss",
        kind="reddit_rss",
        platforms=("reddit",),
        niches=ALL_NICHES,
        cadence_s=3600,
        budget_cap=6,
        pacing_s=3.0,
        template=REDDIT_TEMPLATE,
        parser="lanes.parse_rss_feed",
        notes="Public Atom/RSS of a subreddit hot listing. Subreddits are exactly "
              "queries.NICHES[niche]['subreddits'] (see REDDIT_SUBREDDITS). No JSON API, no OAuth. "
              "Re-verified 2026-12-26 from the VPS: www RSS 404, old.reddit login-redirect "
              "(403 shell), search.rss 429 -- lane kept honest-empty until a public surface "
              "works from this IP; reddit signals currently arrive via the harvester crons.",
    ),
    SourceSpec(
        id="telegram_preview",
        kind="telegram_preview",
        platforms=("telegram",),
        niches=ALL_NICHES,
        cadence_s=3600,
        budget_cap=4,
        pacing_s=3.0,
        template=TELEGRAM_TEMPLATE,
        parser="lanes.parse_telegram_preview",
        notes="Public web preview only (t.me/s/<channel>): parses tgme_widget_message "
              "texts + data-post permalinks. No login, no Telethon, no MTProto. "
              "Astrology seed list is intentionally empty until a handle is verified (see TELEGRAM_CHANNELS).",
    ),
    SourceSpec(
        id="ats_boards",
        kind="ats_boards",
        platforms=("other",),
        niches=("tech_saas",),
        cadence_s=21600,
        budget_cap=5,
        pacing_s=2.0,
        template="greenhouse|lever|ashby public job-board JSON (see ATS_TEMPLATES)",
        parser="lanes.parse_ats_json",
        notes="Public ATS JSON (Greenhouse/Lever/Ashby), seeded slugs in ATS_BOARDS. "
              "Hiring signals; job records per board are capped by --limit-per-request. "
              "6h cadence: boards change slowly, hourly refetch would be waste.",
    ),
    SourceSpec(
        id="youtube_rss",
        kind="youtube_rss",
        platforms=("youtube",),
        niches=ALL_NICHES,
        cadence_s=3600,
        budget_cap=5,
        pacing_s=2.0,
        template=YOUTUBE_TEMPLATE,
        parser="lanes.parse_youtube_rss",
        notes="Public per-channel RSS (feeds/videos.xml?channel_id=UC...). Seeds in "
              "YOUTUBE_CHANNEL_IDS were operator-verified live 2026-12-26 (Yandex SERP "
              "channel URLs, then RSS entry counts). Never invent channel IDs; "
              "add a niche only after the same verification.",
    ),
    SourceSpec(
        id="maharera_listing",
        kind="maharera_listing",
        platforms=("other",),
        niches=("real_estate",),
        cadence_s=86400,
        budget_cap=2,
        pacing_s=2.0,
        template=MAHARERA_TEMPLATE,
        parser="lanes.parse_maharera_listing",
        notes="MahaRERA public register listing (SSR cards): regno/project/promoter "
              "company/district/pincode + Maps coords, detail link-out only. "
              "Promoter contact PII is never extracted. Listing changes slowly; "
              "daily cadence, pages 1-2 per run.",
    ),
    SourceSpec(
        id="hn_algolia",
        kind="hn_algolia",
        platforms=("other",),
        niches=("tech_saas",),
        cadence_s=21600,
        budget_cap=3,
        pacing_s=2.0,
        template=HN_ALGOLIA_TEMPLATE,
        parser="lanes.parse_hn_algolia",
        notes="Hacker News Algolia search_by_date (documented 10k req/h/IP, no key). "
              "One query per tech_saas niche role; story title/URL/text only. "
              "6h cadence matches the ATS hiring lane rhythm.",
    ),
)

SOURCE_BY_ID: dict[str, SourceSpec] = {s.id: s for s in SOURCES}

#: Parser names lanes.py implements for the keyless kinds (extension point).
LANE_PARSERS: frozenset[str] = frozenset(
    {"lanes.parse_rss_feed", "lanes.parse_telegram_preview",
     "lanes.parse_ats_json", "lanes.parse_youtube_rss", "lanes.parse_maharera_listing", "lanes.parse_hn_algolia"}
)


def get_source(source_id: str) -> SourceSpec:
    try:
        return SOURCE_BY_ID[source_id]
    except KeyError:
        raise ValueError(f"unknown source {source_id!r}; choose from {sorted(SOURCE_BY_ID)}") from None


def sources_for_niche(niche: str) -> tuple[SourceSpec, ...]:
    if niche not in NICHES:
        raise ValueError(f"unknown niche {niche!r}; choose from {sorted(NICHES)}")
    return tuple(s for s in SOURCES if niche in s.niches)


def validate_sourcemap() -> list[str]:
    """Return structural problems with the map (empty == sound)."""
    problems: list[str] = []
    seen: set[str] = set()
    for s in SOURCES:
        if s.id in seen:
            problems.append(f"duplicate source id {s.id!r}")
        seen.add(s.id)
        if s.cadence_s <= 0:
            problems.append(f"{s.id}: cadence_s must be > 0")
        if s.pacing_s < 2.0:
            problems.append(f"{s.id}: pacing_s {s.pacing_s} below 2.0s floor")
        if s.budget_cap < 0:
            problems.append(f"{s.id}: budget_cap negative")
        if s.enabled and s.budget_cap <= 0:
            problems.append(f"{s.id}: enabled but budget_cap=0")
        if not s.template:
            problems.append(f"{s.id}: empty template")
        if not s.parser:
            problems.append(f"{s.id}: empty parser")
        if s.enabled and s.kind != "searxng_dorks" and s.parser not in LANE_PARSERS:
            problems.append(f"{s.id}: parser {s.parser!r} not implemented in lanes.py")
        for niche in s.niches:
            if niche not in NICHES:
                problems.append(f"{s.id}: unknown niche {niche!r}")
        if not s.platforms:
            problems.append(f"{s.id}: no platforms")
    # Seeded channels/boards must line up with the map's budgets and niches.
    total_tg = sum(len(v) for v in TELEGRAM_CHANNELS.values())
    if total_tg > SOURCE_BY_ID["telegram_preview"].budget_cap:
        problems.append("telegram seeds exceed telegram_preview budget_cap")
    if len(ATS_BOARDS) > SOURCE_BY_ID["ats_boards"].budget_cap:
        problems.append("ATS seeds exceed ats_boards budget_cap")
    return problems


# ---------------------------------------------------------------------------
# URL builders (pure; no network here)
# ---------------------------------------------------------------------------

def google_news_queries(niche: str, city: str | None = None) -> list[str]:
    """Per-niche Google News query strings (term + city), capped and ordered."""
    if niche not in NICHES:
        raise ValueError(f"unknown niche {niche!r}")
    spec = NICHES[niche]
    city = city or spec["cities"][0]
    queries: list[str] = []
    seen: set[str] = set()
    for role in spec["roles"]:
        for c in dict.fromkeys([city, *spec["cities"]]):
            q = f"{role} {c}"
            if q not in seen:
                seen.add(q)
                queries.append(q)
            if len(queries) >= 4:
                return queries
    core_q = f"{spec['core']} {city}"
    if core_q not in seen:
        queries.append(core_q)
    return queries[:4]


def google_news_url(query: str) -> str:
    return GOOGLE_NEWS_TEMPLATE.format(q=urllib.parse.quote_plus(query))


def reddit_rss_url(subreddit: str) -> str:
    return REDDIT_TEMPLATE.format(subreddit=urllib.parse.quote(subreddit, safe=""))


def telegram_preview_url(channel: str) -> str:
    return TELEGRAM_TEMPLATE.format(channel=urllib.parse.quote(channel.lstrip("@"), safe=""))


def ats_url(kind: str, slug: str) -> str:
    try:
        template = ATS_TEMPLATES[kind]
    except KeyError:
        raise ValueError(f"unknown ATS kind {kind!r}; choose from {sorted(ATS_TEMPLATES)}") from None
    return template.format(slug=urllib.parse.quote(slug, safe=""))
