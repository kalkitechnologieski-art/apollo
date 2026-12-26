# KALKI public signal-capture architecture

A hard-coded, mapped, **keyless** public signal-capture architecture. It
needs **no platform accounts and no proxies by default**: every enabled lane
fetches a public document a logged-out browser could fetch, from the VPS
itself. The public-data-only rules in `discovery/README.md` are
non-negotiable and unchanged (no logins, cookies, sessions, CSRF tricks, or
credentials anywhere in `discovery/`).

## Architecture flow

```
                         ┌─────────────────────────────────────────────┐
 queries.py (dorks) ────▶│ run.py  (existing SearXNG lane)             │
                         │  self-hosted SearXNG @127.0.0.1:8888 only   │
                         │  SERP metadata only — result URLs never     │
                         │  fetched. Budget 40, pacing ≥2s.            │
                         └──────────────┬──────────────────────────────┘
                                        │ out/discovery-*.jsonl
 sourcemap.py (THE MAP)                 │
   cadence/budget/pacing/               ▼
   template/parser per source   ┌─────────────────────────────────────────────┐
        │                       │ lanes.py (keyless fetchers, stdlib urllib)  │
        └──────────────────────▶│  google_news_rss · reddit_rss               │
                                │  telegram_preview · ats_boards              │
                                │  (youtube_rss: parser ready, lane OFF)      │
                                │  no cookies · retry-once · size caps        │
                                └──────────────┬──────────────────────────────┘
                                               │ out/lanes-*.jsonl  (same record shape)
                                               ▼
                                ┌─────────────────────────────────────────────┐
                                │ ingest.py                                   │
                                │  canonicalise + dedupe (normalize.py)       │
                                │  city → district centroid (geocode.py /     │
                                │  geodata/pins.sqlite3, else NULL lat/lng)   │
                                │  upsert osint_entities + osint_signals      │
                                │  kalki_t_<org8> (deterministic uuid5 ids,   │
                                │  natural-key existence checks → idempotent) │
                                └──────────────┬──────────────────────────────┘
                                               ▼
                     tenant DB ──▶ worker enrichment (tier0→…) ──▶ api map/feed
```

Hourly host cron (`kalki-discovery`, flock-guarded, logged to
`/var/log/kalki-discovery.log`) runs the chain in order — SearXNG run, then
lanes, then ingest — with `;` between stages so one stage's emptiness never
blocks ingestion of another stage's output:

```
7 * * * * flock -n /tmp/kalki-discovery.lock bash -c "cd /opt/kalki/discovery && python3 run.py --niche all --source all --max-queries 20 --budget 40; python3 lanes.py --niche all --source all --budget 27; python3 ingest.py --org8 m30ke1f5 --since 48h" >> /var/log/kalki-discovery.log 2>&1  # kalki-discovery
```

`lanes.py` additionally honours each source's `cadence_s` via
`out/lanes-state.json` (ATS boards: 6h, not hourly); `--force` overrides for
smoke tests.

**DB path from the host.** MariaDB publishes no host port and the host has no
MariaDB driver, so `ingest.py --db-mode auto` (the unit-tested DBAPI store:
mariadb/pymysql if present + `KALKI_MARIADB_HOST` set, tenant user
`kt_<org8>` with the HMAC-derived password from `worker/db.py:88`) falls back
to a docker transport: `docker exec kalki-mariadb mariadb` with the root
password expanded inside the container from its own environment. Credentials
never appear on the host argv, in files, or in logs; ingest stdout is counts
only (`inserted=<n> skipped=<n>`).

## Source-map table (discovery/sourcemap.py)

| source | kind | platforms | niches | cadence | budget/run | pacing | template | parser |
|---|---|---|---|---|---|---|---|---|
| `searxng_dorks` | searxng_dorks | linkedin/instagram/facebook/x/reddit/quora/telegram/youtube/gbp/other (SERP) | vastu, astrology, tech_saas | 3600s | 40 | ≥2.0s | `{SEARXNG_URL}/search?q={q}&format=json&categories=web` | `normalize.normalize_results` |
| `google_news_rss` | google_news_rss | article URL class (mostly `other`) | all | 3600s | 12 | 3.0s | `https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en` | `lanes.parse_rss_feed` |
| `reddit_rss` | reddit_rss | reddit | all | 3600s | 6 | 3.0s | `https://www.reddit.com/r/{subreddit}/hot.rss` | `lanes.parse_rss_feed` |
| `telegram_preview` | telegram_preview | telegram | all (seeds per niche, below) | 3600s | 4 | 3.0s | `https://t.me/s/{channel}` | `lanes.parse_telegram_preview` |
| `ats_boards` | ats_boards | other (hiring) | tech_saas | 21600s (6h) | 5 | 2.0s | Greenhouse `boards-api.greenhouse.io/v1/boards/{slug}/jobs` · Lever `api.lever.co/v0/postings/{slug}` · Ashby `api.ashbyhq.com/posting-api/job-board/{slug}` | `lanes.parse_ats_json` |
| `youtube_rss` | youtube_rss | youtube | all | 3600s | **0 (disabled)** | 2.0s | `https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}` | `lanes.parse_youtube_rss` |

Every source has an explicit cadence, budget cap, pacing floor (≥2s),
template and parser — enforced by `sourcemap.validate_sourcemap()` and
`discovery/tests/test_sourcemap.py`.

### Seeds actually used

- **Google News queries**: per niche, the first terms from `queries.NICHES`
  (`"{role} {city}"`, ≤4/niche → 12/run = budget). Caveat: Google News RSS
  item links are opaque `news.google.com/rss/articles/<token>` URLs, many
  longer than `osint_signals.source_url`'s hard 500-char CHECK. Ingest
  skips those records (counted in `skipped=`) rather than truncating them
  into broken evidence links; the full record stays in the lane JSONL.
- **Reddit subreddits**: exactly `queries.NICHES[niche]["subreddits"]` —
  vastu: `indore`, `india`; astrology: `indore`, `IndianAstrology`;
  tech_saas: `SaaS`, `developersIndia` (6/run).
- **Telegram preview channels** (`https://t.me/s/<channel>`, parsed
  `tgme_widget_message` texts + `data-post` permalinks): verified live
  2026-12-24 to return real widget messages —
  tech_saas: `founders`, `yourstoryofficial`, `ProductManagement`;
  vastu: `indore` (primary niche city channel; relevance is a downstream
  gate decision, the lane records faithfully);
  astrology: **empty** — every India-astrology handle probed
  (`astrotalk`, `astrosage`, `jyotish`, …) returned a Contact/View shell
  with zero widget messages. Add a verified handle to
  `sourcemap.TELEGRAM_CHANNELS` and the lane runs it; never invent one.
- **ATS boards** (probed HTTP 200, 2026-12-24): Greenhouse `stripe`,
  `coinbase`; Lever `palantir`; Ashby `Linear`, `Notion` — hiring signals,
  records/board capped by `--limit-per-request`, `signal_type='hiring'`,
  `signal_kind='ats_<kind>'`.
- **YouTube**: no operator-verified `channel_id` seeds exist yet, so the
  lane is disabled (`budget_cap=0`, `YOUTUBE_CHANNEL_IDS` empty) rather than
  guessing `UC…` ids. The Atom parser is implemented and fixture-tested;
  adding verified ids enables it with no other change.

### Excluded on purpose: auth-walled platforms

Direct fetching of **LinkedIn / Instagram / Facebook is OUT** (see
`sourcemap.AUTH_WALLED_EXCLUDED`). Their logged-out shells are login walls —
`collectors/sessions.py` classifies exactly those responses `auth_wall` —
so a direct lane would harvest shells, not leads, and would put account/IP
reputation at stake for no data. They appear only as SearXNG SERP metadata
(the pre-existing `searxng_dorks` lane), which is the honest public surface.

## Why the keyless lanes are ban-proof

- **No accounts exist to ban.** No credentials, cookies (the fetcher opener
  is built without a cookie processor; a test asserts no `Cookie`/
  `Authorization` header is ever sent), sessions or login flows. A 429 from
  Google/Reddit costs nothing but that run's records — retry-once, then the
  lane moves on; pacing (≥2–3s) and per-source budgets keep us far under any
  sane public-endpoint etiquette.
- **No proxies needed** because there is no per-account rate identity to
  protect and no geo-blocked content being sought: public RSS, public
  preview pages and public ATS JSON are served to the datacenter IP as-is
  (occasional 429s — e.g. Reddit RSS from this IP — degrade to honest
  zero-record runs with the fetched URL + status logged, never fabricated rows).
- **SearXNG is self-hosted** (127.0.0.1:8888, container `searxng`), so the
  SERP lane's only external dependency is the search engines SearXNG itself
  talks to — unchanged from the existing lane.
- **Idempotent ingest**: deterministic entity/signal ids (uuid5 of org +
  canonical URL) plus natural-key existence checks mean a re-run, a cron
  overlap, or a backfill can never double-insert.

## Map-gate honesty (read before expecting dots)

`GET /api/v1/map/signals` enforces the Contactable-Only Map Gate
(`api/app/services/contactable_map_gate.py`): rows need NULL-free lat/lng
**and** a contactable entity (valid email or WhatsApp-ready phone), else
they are `HANDLE_ONLY` and never blink. Discovery/lane records carry a city
(→ district-centroid coords from `geodata/pins.sqlite3` via
`collectors/geocode.py`'s file/schema, else NULL lat/lng with city text
kept) but **no verified contact** — ingest deliberately does not invent or
scrape-esque extract emails/phones. Such rows therefore appear in
`osint_entities`/`osint_signals` and the `/api/v1/signals/feed`, and reach
the map only after the existing worker enrichment attaches a real contact.
That is the gate working as designed, not missing data.

## What still needs accounts later (unchanged)

Tier2 logged-in browser bursts (`collectors/tier2.py`, sessions in
`collectors/sessions.py`, gated by the worker's opt-ins) remain the only
account-bearing path, exactly as before this architecture. Enrichment of
handle-only entities (contact discovery) is worker business, also unchanged.
Nothing here bypasses a login wall to feed those tiers.

## How to extend (add a source = one map entry + one parser)

1. Add a `SourceSpec` row to `sourcemap.SOURCES` (cadence, budget, pacing
   ≥2s, template, parser name) and its seeds next to the other seed dicts.
   If the lane needs a new dispatch kind, add it to `build_plan` in
   `lanes.py` and the parser name to `LANE_PARSERS`.
2. Implement the parser as a pure function in `lanes.py`:
   `body -> [raw records]` in the normalize input shape
   (`url/title/content[/snippet]` + optional `published_at`), like the RSS /
   Telegram / ATS parsers. Wire it in `parse_body`.
3. The fetcher, pacing, retry-once, size cap, canonical dedupe, JSONL
   shape, ingest (deterministic ids, geocoding) and cron all apply
   unchanged — ingest needs no new code if the record carries
   `source=<new lane id>` (it lands in `osint_signals.signal_kind`).
4. Add fixture tests next to `discovery/tests/test_lanes.py` +
   completeness assertions; run
   `python3 -m pytest discovery/tests collectors/tests -q`.

## Ops

```bash
cd /opt/kalki/discovery
python3 lanes.py --niche all --source all --budget 27 --dry-run   # plan only
python3 lanes.py --niche tech_saas --source ats_boards --budget 1 --limit-per-request 5 --force
python3 ingest.py --org8 m30ke1f5 --dry-run --since 48h           # counts, no DB touch
python3 ingest.py --org8 m30ke1f5 --since 48h                     # inserted=<n> skipped=<n>
python3 -m pytest tests -q                                        # lane tests (no network)
```
