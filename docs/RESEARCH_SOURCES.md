# KALKI OS — Proven public lead-discovery sources & dorking (research 2026-12-26)

Method: read `/opt/kalki/discovery/ENGINE_STATUS.md`, `/opt/kalki/discovery/queries.py`,
`sourcemap.py`, `/opt/searxng/settings.yml`; then bounded live public GETs **from the VPS
(162.19.81.122, datacenter IP, 6 GB / 2 vCPU)** on 2026-12-26 — ~150 requests, pacing ≥2.2 s,
no logins, no cookies, no accounts, no POSTs. SearXNG at `127.0.0.1:8888`.
Result URLs below are public handles/pages only. Raw probe output: `/tmp/probe_out.txt`,
`/tmp/probe2_out.txt`, `/tmp/probe3_out.txt` on the VPS.

> Warning on counts: the aggregate `categories=web` lane is heavily polluted by the
> `bing` engine (parser returns unrelated pages — crypto, banks, XNXX…). Raw counts
> (40–120/query) are **not** yields. All yields below are per-engine, relevance-checked.

---

## 1. SearXNG tuning — beating ENGINE_STATUS.md (2026-12-23)

### What changed / was missed

| Engine | 2026-12-23 status | **2026-12-26 re-test (isolated `engines=<name>`, q=`vastu consultant Indore`)** | Verdict |
|---|---|---|---|
| **yandex** | *not mentioned; not in `remove:`, not in custom `engines:` — i.e. silently on as a default engine* | **15 results, on-topic** (AstroSage vaastu/Indore…). `site:linkedin.com/in/` dorks: **6, all on-topic LinkedIn profiles** (see §5). Fast 0.3–0.7 s. Direct `yandex.com/search` HTML contains captcha markers — the SearXNG engine path works where direct HTML does not. | **PROMOTE: pin explicitly, weight 2–3, timeout 6 s. Best `site:` engine found.** |
| seznam | "rate-limited but real" | 10 on-topic plain; `site:linkedin.com/in/ "vastu consultant" Indore` → **10** (Rameshwar Prasad, Kruti Prakash Vasudev…). Occasionally `too many requests` in aggregate bursts. | Keep, weight 2. Bodies `site:instagram/justdial` → 0. |
| mwmbl | "most relevant; ignores `site:`; flaky" | Confirmed precisely: `site:linkedin…` → **0**; plain `vastu consultant Indore` → **15 on-topic**; `astrologer Indore` → 0 one run (flaky); `dental clinic Indore` → 41 but **off-geo** (Georgia/USA/Brisbane). | Keep **plain queries only**; never route `site:` dorks to it; relevance-guard city. |
| naver | "only aggregate" | Isolated plain: **12–16** on-topic (real-estate, vastu). `site:linkedin…` → **0**. | Keep, plain only. |
| google cse | "rate limited, 20 aggregate" | Isolated → **0**; aggregate `unresponsive_engines: google cse "Suspended: too many requests"`. SearXNG `google_cse` needs an operator Programmable Search API key + `cx` in settings — **none configured on this VPS**. | Dead until a key/cx is configured (Google CSE free quota is small; paid beyond). Do not budget for it. |
| bing | "parser returns unrelated" | Isolated → 10 results, **first hit `google.fr`** (junk). In aggregate it inflates every count with zero-relevant results. Direct `bing.com/search` HTML from VPS = 200, 10 `b_algo` blocks (SearXNG parser is the broken part, not Bing/geo). | **Exclude `bing` from lead-dork aggregate** (`engines=` param); keep only behind strict relevance guard, or drop. Direct Bing HTML scraping = ToS risk, not recommended; legit path is Bing News RSS (§2) or a paid API key. |
| 360search | "works; operator-ignorant" | 6, India-relevant (`chetnavastu.com — Vastu Consultant in Indore & MP`), but slow (3.1–3.8 s). | Keep low weight, plain only. |
| quark | "flaky" | 10 but **off-geo** (London/Hyderabad/Dubai/Delhi vastu). | Fallback only; drop weight to 0–1 for IN city dorks. |
| brave / mojeek / duckduckgo / google / qwant / ecosia / startpage / yahoo / presearch / marginalia | removed (429/CAPTCHA/403/dead parser) | SearXNG isolated → **0 for all** (still removed/absent). Direct-from-VPS reality check: Brave HTML **429**; Ecosia **403**; Mojeek HTML 200 but 18 s + captcha markers; **DDG `html.duckduckgo.com` intermittent** — plain query 200 with results once, `site:` queries 202 (anomaly challenge) in the same session. | Stay removed in SearXNG. Direct DDG HTML is *not* a reliable lane (202s come and go) and scraping it is ToS-grey — do not build on it. |

### Recommended engine routing (config change — NOT applied, research only)

1. **Pin `yandex` explicitly** in `/opt/searxng/settings.yml` `engines:` (name/engine/shortcut,
   `weight: 3`, `timeout: 6.0`) so it survives a SearXNG image update instead of floating
   as an unlisted default; keep it out of `use_default_settings.engines.remove`.
2. **Route by query shape** (the discovery client already sends one query per request):
   - `site:linkedin.com/in/`, `site:practo.com`, `site:youtube.com`, `site:instagram.com` → `engines=yandex,seznam`
   - plain niche+city (`vastu consultant Indore`) → `engines=yandex,mwmbl,naver,seznam,360search`
   - never `categories=general` (empty; known), always `categories=web&format=json`.
3. **Drop `bing` (and `google cse`) from the aggregate lead lane** — they contribute most
   of the junk records and `Suspended` noise. Keep the existing relevance guard regardless.
4. JSON quirks verified: `format=json` requires `formats:[html,json]` (already set);
   engine names with spaces must be URL-encoded (`engines=google%20cse`); check
   `unresponsive_engines` in every response — it is the only signal that google-cse/
   seznam were suspended mid-run; `engines=` values not in the instance return 200 with 0.
5. Pacing: Yandex/Seznam suspensions appeared in bursts; keep ≥2 s pacing, per-run budget,
   and `ban_time_on_fail` as-is. SearXNG itself costs ~0 on this 6 GB box (already running).

---

## 2. Keyless public APIs / RSS — live test results

| Source | Endpoint | Auth | Yield (2026-12-26 test) | Freshness | Rate limit (observed/documented) | Ban/ToS risk |
|---|---|---|---|---|---|---|
| **Google News RSS** | `news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en` | none | vastu Indore **5 items**; astrologer Indore **68**; real estate Indore **89**; coaching Indore **74**; dental clinic Indore **30**; saas founder Indore **12** | hours–days | none hit at ≤1 req/2 s; undocumented, keep pacing | **Low** — public RSS, same as existing lane |
| **Bing News RSS** | `bing.com/news/search?q={q}&format=rss` | none | vastu **1 item**, astrologer **2**, real-estate feed returned (9 KB, few items) — much thinner than Google News | hours | none hit | Low–Med (public RSS endpoint; keep volume tiny) |
| **Telegram `t.me/s` preview** | `t.me/s/{channel}` | none | `founders` **20 posts** (338 `tgme_widget_message` hits); `yourstoryofficial` **20**; `indore` **4**; `vastushastra` **0** (Contact/View shell — reconfirms sourcemap note) | hours | none hit at low volume | **Low** — official public web preview; the sanctioned no-login surface |
| **Hacker News Algolia** | `hn.algolia.com/api/v1/search?query=…&tags=story`, `search_by_date` | none | `saas founder` → 20 hits page; `vastu Indore` → 4 hits, mostly generic. **tech_saas only; near-zero IN vastu/astrology commercial yield** | minutes (search_by_date) | documented **10,000 req/hour/IP** — effectively unthrottled at our budgets | **Very low** — public API built for this |
| **Mastodon public API** | `mastodon.social/api/v2/search?q=…`, `/api/v1/timelines/tag/{tag}` | none (per-instance) | search `vastu` → accounts found but **0 statuses**; hashtag timeline `/tag/vastu` → 200, real posts. IN commercial-lead yield ≈ 0 today; useful only as a weak tech/founder signal | minutes | headers on every response: `X-RateLimit-Limit: 300 / 5 min` per IP/account (default instance config) | Low (public API; respect 300/5min, some instances now require auth for search) |
| **YouTube RSS** | `youtube.com/feeds/videos.xml?channel_id={UC…}` | none | Known channel (`UC_x5XG1OV2P6uZZ5FSM9Ttw`) → **200, 15 entries** (latest 15 videos only). | hours | none hit | Low to fetch; **bottleneck is discovery of `UC…` IDs** — `@handle` pages are 800 KB+ JS shells (no `UC` id / no `ytInitialData` in first 800 KB), and built-in search needs a key | 
| YouTube Innertube | `youtubei/v1/search` (POST, embedded web key) | "none" (undocumented key in web client) | Not tested — **POST-only, undocumented, breaks without notice** (per web research 2025-26); would also break the GET-only rule | — | — | **Med–High** — unauthenticated internal API; do not build a lane on it. Legit path if ever needed: YouTube Data API v3 with operator key |
| **Reddit JSON** | `www.reddit.com/r/{sub}/hot.json`, `old.reddit.com/…/search.json` | was: none | **403 Blocked** on www *and* old.reddit for both listing and search (2026-12-26, browser UA, first request of session) | — | — | **Dead, don't retry.** Web corroboration: Reddit announced shutdown of unauthenticated `.json` (May 2026, 403s within days); OAuth app approval closed Nov 2025. |
| **Reddit RSS** | `www.reddit.com/r/{sub}/hot.rss`, `.rss`, `search.rss`, `top.rss`; `old.reddit.com/…/hot.rss` | none | **Broken from this IP today:** www `hot.rss`/`.rss` → **404** empty Atom error feed; `search.rss`/`top.rss` → **429**; `old.reddit.com/hot.rss` → 200 but **342 KB HTML "Welcome to Reddit" shell, 0 entries** (not RSS at all) | — | 429s within a handful of requests | **High futility risk.** Existing `reddit_rss` lane (`www.reddit.com/r/{subreddit}/hot.rss` in sourcemap.py) is at risk — verify its recent output before trusting it; expect empty/error feeds. Reddit content is still reachable as **SERP metadata** via Yandex dorks (though `site:reddit.com "vastu" Indore` → 0 today). |
| ATS boards (existing) | Greenhouse/Lever/Ashby public JSON | none | already proven in existing lanes (sourcemap.py) | hours–days | keep 6 h cadence | Low |

## 3. Web archives

| Source | Endpoint | Auth | Yield (test) | Freshness | Limits | VPS cost / verdict |
|---|---|---|---|---|---|---|
| **Wayback availability API** | `archive.org/wayback/available?url={url}` | none | **200**, returned closest snapshot for `linkedin.com/in/example` | archive-depth | tolerant at low rate | Trivial. **Use for exact-URL dead-profile checks only.** |
| Wayback CDX API | `web.archive.org/cdx/search/cdx?url=…&output=json` | none (some domains/prefix queries now require auth) | Exact-host query (`chetnavastu.com`) → 200 `[]`. **Prefix/wildcard queries failing:** `linkedin.com/in/*vastu*`, `instagram.com/*` → **503 "Temporarily Offline"**; `justdial.com/Indore` prefix → **403** | archive-depth | Documented ~60 req/min; 503/429 common under load; prefix/host CDX is the part that is down | **Feasible only for exact URLs, narrow, cached.** Not a discovery engine — a verification tool for resurrecting dead profile URLs found via SERP. |
| **Common Crawl index** | `index.commoncrawl.org/CC-MAIN-2026-51-index?url=…&output=json`; `collinfo.json` | none | `collinfo.json` **200** (latest crawl `CC-MAIN-2026-51`, Dec 2026). Actual index queries: **504 Gateway Time-out for everything** — `linkedin.com/in/*vastu*`, `justdial.com/*vastu*`, exact `chetnavastu.com/*`, even `example.com` | monthly crawls | Index server publicly overloaded (504s/"do not overload"); IP blocks after abuse | **Not feasible as a live lane on this VPS.** The viable CC path is the monthly columnar index / WAT-WET bulk files processed offline in batches (several GB–TB — exceeds a 6 GB VPS comfort zone except via Athena/columnar filtering, which needs AWS). Treat CC as an occasional offline enrichment, never hourly discovery. |

## 4. Platform public surfaces — reality check 2026-12-26 (logged-out GET from VPS)

| Platform | Verdict | Evidence |
|---|---|---|
| **Instagram** | **LOGIN-WALLED** | `instagram.com/nasa/` and `/indoreofficial/` → 200, 487 KB app shell, `<title>Instagram</title>`, no `og:` data, login/captcha markers. Fake-post embed URL → same shell. Nothing usable without login. SERP metadata (Yandex `site:instagram.com`) is the only sanctioned surface — and it is thin (1 hit, §5). |
| **LinkedIn** | **PARTIAL / metadata-only LIVE, body LOGIN-WALLED** | `linkedin.com/in/satyanadella` → 200, 637 KB, `og:title` = "Satya Nadella - Chairman and CEO at Microsoft \| LinkedIn" (public-profile metadata leaks unauthenticated), but body is login/captcha-gated; `/pub/dir/` directory search → **HTTP 999** (LinkedIn's bot block). SERP dorks remain the discovery mechanism; a single profile fetch yields at most title-level metadata. |
| **X (Twitter)** | **JS SHELL — no usable logged-out data** | `x.com/narendramodi`, `x.com/search?…` → 200, ~15 KB, title "X", "enable javascript" only. No tweets in HTML. |
| Nitter mirrors | **DEAD for unauthenticated GETs** | `nitter.poast.org`, `nitter.meowing.monster` → DNS dead. `xcancel.com` → **451 "service is suspended"**. `nitter.tiekoetter.com`, `nitter.netbub.com` → 403 **Anubis proof-of-work gate** ("Gandalf - You shall not pass!"). `nitter.net` → 200 landing page, no profile data. (Web corroboration: X issued takedowns; remaining instances are PoW/browser-only.) |
| **Facebook** | **LOGIN-WALLED** | `facebook.com/narendramodi` → **400 Error** page; `mbasic.facebook.com/…` → 200 "Erreur / Connectez-vous…" login wall. SERP metadata only. |

**Bottom line:** the existing architecture decision (sourcemap.py: direct
Instagram/LinkedIn/Facebook fetch = out; SERP metadata only) is **correct and still
holds in Dec 2026**. The improvement is *which engine* produces that SERP metadata
(Yandex/Seznam, §1/§5) — aggregate lanes bury the good hits under Bing junk.

---

## 5. Dork recipe library (tested 2026-12-26 from the VPS)

`queries.py` today defines only `vastu`, `astrology`, `tech_saas`. Real-estate, coaching
and clinics below are **proposed extensions**, tested live with the same quoting discipline.
Copyable queries; counts = isolated-engine results; engine in brackets.

### vastu
1. `[yandex]` `site:linkedin.com/in/ "vastu consultant" Indore` → **6** — e.g.
   `in.linkedin.com/in/paras-jain-vastu-consultant-and-astrologer-180508189`,
   `in.linkedin.com/in/nimishaaberia` (Sampoorna Vaastu), `…/aakanksha-pawar-0a9b8b2b5`
2. `[seznam]` `site:linkedin.com/in/ "vastu consultant" Indore` → **10** — e.g.
   `in.linkedin.com/in/rameshwar-prasad-b2b7736`, `in.linkedin.com/in/krutika-vasudev`
3. `[yandex]` `vastu consultant Indore` (plain) → **15** — local consultant sites, directory pages
4. `[mwmbl]` `vastu consultant Indore` (plain ONLY — `site:` returns 0) → **15**
5. `[yandex]` `site:instagram.com "vastu" "Indore"` → **1** — e.g. `instagram.com/reel/CjewGZeD7Af/` (thin! Instagram SERP coverage is poor)

### astrology
1. `[yandex]` `site:linkedin.com/in/ "astrologer" "Indore"` → **6** — e.g.
   `in.linkedin.com/in/astrologer-gaurav-upadhyay-6403b315`, `…/grahadrishti`
2. `[seznam]` `site:linkedin.com/in/ "astrologer" "Indore"` → real LinkedIn hits in aggregate (e.g. `in.linkedin.com/in/bonni-basak`)
3. `[yandex]` `"astrologer" "Indore"` (plain) → **15** — e.g. `astrobabag.com/indore/`, `maharajkapil.com`
4. `[seznam]` `astrologer Indore` (plain) → **10** — e.g. `indorejyotish.in`, `astroyogi.com/astrologer/india/indore`

### real-estate *(proposed niche)*
1. `[yandex]` `site:linkedin.com/in/ "real estate" "Indore"` → **6** — e.g.
   `in.linkedin.com/in/dinesh-solanki-shrishyamrealestateconsultancy`, `…/manishvalvani`
2. `[yandex]` `"real estate consultant" "Indore"` (plain) → **15** — e.g. `networthrealtyconsultants.com`, `indoprops.com`
3. Google News RSS `real estate Indore` → **89 items** (market-news leads, not sellers)

### coaching *(proposed niche)*
1. `[seznam]` `site:linkedin.com/in/ "coaching" Indore` → **12** (mixed; e.g. `in.linkedin.com/in/coachsampath`)
2. `[yandex]` `site:linkedin.com/in/ "coaching institute" Indore` → **6** — e.g. `in.linkedin.com/in/sass-coaching-institute-4a4411138`
3. `[yandex]` `"coaching institute" "Indore"` (plain) → **15** — e.g. `mgci.co.in`, `ieltsindore.com`
4. `[yandex]` `site:youtube.com "coaching" "Indore"` → **6** — channel URL `youtube.com/channel/UCoh0SP0FJNUX9wXQ1DQbw3Q/about` (seed for YouTube RSS §2)
5. Google News RSS `coaching institute Indore` → **74 items**

### clinics *(proposed niche)*
1. `[yandex]` `site:linkedin.com/in/ "dental clinic" Indore` → **6** — e.g.
   `in.linkedin.com/in/dr-vihang-naphade-b8287315`, `…/dr-pragya-pandey-7a345b153`
2. `[yandex]` `site:practo.com "dental clinic" Indore` → **6** — e.g.
   `practo.com/indore/clinic/gurbani-s-dental-clinic-sapna-sangeeta`, `…/ayushman-dental-clinic-indore`
3. `[yandex]` `"dental clinic" "Indore"` (plain) → **15** — e.g. `dentalclinicindore.com`, `seraphicdental.com`, `virang.in`
4. Google News RSS `dental clinic Indore` → **30 items**

### tech_saas (existing niche)
1. `[seznam]` (aggregate) `site:linkedin.com/in/ "saas founder" "Indore"` → real hit `in.linkedin.com/in/nitinmaheshwarii` buried under Bing junk in aggregate — another reason to route per-engine
2. HN Algolia `search_by_date?query=saas founder&tags=story` → **20 hits/page**, fresh founder posts
3. Google News RSS `saas founder Indore` → **12 items** (e.g. Ascentt founder coverage)

### Negative results (do not waste budget)
- `site:justdial.com …` → **0** on yandex *and* seznam (both). JustDial-blocking or unindexed for these engines — the current `reviews` template's justdial/sulekha dorks yield ~0 via this instance.
- `site:reddit.com "vastu" Indore`, `site:quora.com "vastu consultant"` → **0** (yandex). Reddit/Quora SERP coverage from this instance is effectively dead.
- `site:instagram.com …` → 0–1 hits. Instagram is reachable only as near-empty SERP metadata.
- Aggregate `categories=web` without `engines=` → counts 40–120 but top-3 almost always Bing junk. **Always specify engines + relevance-guard.**

---

## 6. Ranked source table

| # | Source | Endpoint | Auth | Yield | Freshness | Ban/ToS risk | VPS cost |
|---|---|---|---|---|---|---|---|
| 1 | SearXNG **Yandex** dorks | `127.0.0.1:8888/search?q={dork}&format=json&engines=yandex` | none (self-hosted) | 6–15/query, on-topic `site:linkedin/practo/youtube` | index-fresh (days) | Low (own instance; engine ToS-grey at volume — keep ≥2 s pacing) | ~0 (already running) |
| 2 | SearXNG **Seznam** dorks | same, `engines=seznam` | none | 10–12/query plain+LinkedIn | days | Low; occasional `too many requests` suspensions | ~0 |
| 3 | **Google News RSS** | `news.google.com/rss/search?q=…&hl=en-IN&gl=IN&ceid=IN:en` | none | 5–89 items/query by niche | hours | Low | ~10–180 KB/req |
| 4 | **Telegram preview** | `t.me/s/{channel}` | none | 20 posts/page (seeded channels) | hours | Low (official public preview) | ~35–105 KB/req |
| 5 | SearXNG **MWMBL / Naver / 360search** (plain only) | `engines=mwmbl,naver,360search` | none | 6–16/query plain; 0 for `site:` | days | Low | ~0 |
| 6 | **HN Algolia** | `hn.algolia.com/api/v1/search_by_date?query=…` | none | 20/page, tech_saas only | minutes | Very low (10k req/h/IP documented) | ~50 KB/req |
| 7 | **YouTube RSS** | `feeds/videos.xml?channel_id={UC…}` | none | 15 latest videos/channel *if* UC id known | hours | Low | ~34 KB/req |
| 8 | **Bing News RSS** | `bing.com/news/search?q=…&format=rss` | none | 1–few items niche queries | hours | Low–Med | ~2–9 KB/req |
| 9 | Wayback availability (exact URL) | `archive.org/wayback/available?url=…` | none | 1 snapshot record/URL | archive | Low at low rate | ~0.2 KB/req |
| 10 | Mastodon public API / hashtag timelines | `mastodon.social/api/v2/search`, `/api/v1/timelines/tag/…` | none | low IN commercial yield today | minutes | Low (300 req/5 min/IP) | ~10–27 KB/req |
| 11 | Wayback CDX (exact URL only) | `web.archive.org/cdx/search/cdx?url=…` | none (prefix queries 403/503) | exact-URL history only | archive | Med (503 under load) | small |
| 12 | Common Crawl | index API / columnar bulk | none | collinfo live; **index queries 504 today** | monthly | Low ToS; high futility live | **High** for bulk — offline only |
| — | Reddit JSON / RSS | `*.json`, `*.rss` | was none | **403 / 404 / 429 / HTML shell (2026-12-26)** | — | **Dead — remove from live lane expectations** | — |
| — | Instagram / Facebook / X direct, Nitter | platform HTTPS | login | **login-walled / JS shell / PoW-gated / DNS-dead** | — | High (ToS + walls) | — SERP metadata only |

---

## Ranked top 8 sources (final)

1. **SearXNG Yandex engine — pinned & routed `site:` dorks** (`engines=yandex`): 6/6 on-topic LinkedIn/Practo/YouTube hits, 15/15 plain niche queries, 0.3–0.7 s. The single biggest upgrade over the Dec-23 status, which didn't list it.
2. **SearXNG Seznam engine** (`engines=seznam`): 10–12/query, the second `site:linkedin.com/in/` engine; watch for `too many requests` suspensions in `unresponsive_engines`.
3. **Google News RSS** (`hl=en-IN&gl=IN&ceid=IN:en`): keyless, fresh, 5–89 items/query across *all five* niches including the proposed real-estate/coaching/clinics.
4. **Telegram `t.me/s` public preview**: 20 posts/page from seeded channels, official no-login surface, hourly-safe at tiny budgets.
5. **SearXNG plain-query engines MWMBL + Naver + 360search**: 6–16/query on plain niche+city queries (MWMBL/naver return 0 for `site:` — routing is everything).
6. **Hacker News Algolia API** (`search_by_date`): fresh tech_saas/founder signal, documented 10,000 req/h/IP, near-zero cost — niche-restricted, ignore for vastu/astrology.
7. **YouTube RSS** (`feeds/videos.xml?channel_id=UC…`): works perfectly (15 latest/channel) once a UC id is seeded from Yandex `site:youtube.com` dorks (e.g. `UCoh0SP0FJNUX9wXQ1DQbw3Q`); ID discovery, not fetching, is the bottleneck. Skip Innertube (POST-only, undocumented).
8. **Bing News RSS**: legit keyless Bing news surface but thin (1–2 items on niche queries) — a supplement to Google News RSS, not a replacement. (Honourable mention: Wayback *availability* API for exact-URL resurrection checks.)

**Kill / demote:** Reddit JSON (403, platform-shut-down) and www.reddit RSS lane (404/429/HTML-shell today) — verify before trusting recent `reddit_rss` output; Bing & Google-CSE inside SearXNG aggregate (junk / unconfigured key); Instagram/Facebook/X direct fetch and all Nitter mirrors (login-walled / JS-shell / PoW / dead DNS); Common Crawl live index (504s — offline columnar only); `site:justdial.com`, `site:reddit.com`, `site:quora.com` dorks via this instance (0 hits).
