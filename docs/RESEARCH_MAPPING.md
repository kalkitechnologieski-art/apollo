# KALKI OS — Research: Mapping / Geocoding / POI & Lead-Data Stacks for India

Date: 2026-12-26 · VPS: 6 GiB RAM (2.3 GiB used, 3.8 GiB available, **256 MiB swap 100% used**), 2 vCPU, 59 GB disk / 29 GB free (`vps-fl2c`, up 2d19h, load ~1.6) · Charter: public-data-only, no logins, tiny test budgets.
Method: web research + bounded live GETs from the VPS itself (so IP-reputation results are realistic). No platform code edited, no git run. Google-Maps scrapers were **not** executed (see §2).

---

## Ranked summary

| # | Option | Cost (money + RAM/disk on this VPS) | Accuracy / coverage (India) | ToS / legal risk | Verdict |
|---|--------|--------------------------------------|------------------------------|------------------|---------|
| 1 | **MapLibre GL JS (already in web: `maplibre-gl ^5.14.0`) + OpenFreeMap basemap** | $0, no key; 0 server RAM (tiles CDN-side) | OSM planet vector tiles; live Delhi z12 tile 164 KB, style 43 KB (verified) | Low — OSM ODbL attribution; OpenFreeMap donation-funded, no SLA, offline ≤3,000 tiles/50 MB per download | **Adopt now** as basemap |
| 2 | **Cleaned `pins.sqlite3` (existing) as PIN→point fallback** | $0; file 2.7 MB, ~0 RAM | 19,300 PINs ≈ full Indian PIN set (~19.3k PINs / ~155k post offices); metro points sane, but 5.9% of pins are >100 km wrong (§1.4) | Low (India Post / OGD-derived; verify licence on re-publication) | **Keep, clean first** — median centroids, drop outliers |
| 3 | **GeoNames IN postal + cities dumps** (cross-check/fill for pins) | $0 CC-BY 4.0; zips 1.7 MB + 15.8 MB tested, sqlite <100 MB | 155,570 place-rows / 19,238 distinct PINs; accuracy field mostly 3–4 (estimated/approximate), no precise (6) India rows in sample | Low — CC-BY 4.0, credit GeoNames | **Adopt** as second PIN table + city gazetteer |
| 4 | **Public Nominatim (nominatim.openstreetmap.org)** for address strings only | $0; 0 VPS RAM | Good city/address results (Jaipur test exact); policy max ~1 req/s, no bulk/autocomplete | Medium if abused — bulk geocoding blocked; cache + UA mandatory | **Use capped** (≤1 qps, disk cache), never bulk pipeline |
| 5 | **Overture Maps Places (GeoParquet on S3, DuckDB bbox query)** | $0 no key; query remotely, store only India slice (<1 GB est.) | Global places w/ categories, phones, websites, socials; monthly releases (2026-11-18 seen live) | Low — Overture licence (ODbL/CDLA mix), attribution | **Adopt** as bulk POI source (best value on this VPS) |
| 6 | **Greenhouse / Lever / Ashby public job-board JSON** | $0 no key; <50 MB RAM polling | Verified live (§3): full boards as JSON; filter `location` for India cities | Low — public board endpoints designed for this | **Adopt** — best hiring signal available keyless |
| 7 | **OSM POI via Geofabrik India PBF (offline extract), NOT Overpass bulk** | $0; PBF 1.73 GB tested (transient), processed slice small | India SMB coverage patchy — good in metros, sparse rural/small-town; phones/hours often missing | Low — ODbL; Overpass public instance is **not** for commercial/bulk (see §1.3) | **Adopt offline**; Overpass only for tiny capped spot-checks |
| 8 | **Foursquare OS Places** | $0 but **registration now required** (token/HF-gated since Oct 2025); planet = 100M rows, query by bbox only | 100M+ POIs, 200+ countries, Apache-2.0, with NOTICE attribution | Low legally; friction is the gate | **Optional second POI source** after free signup; not no-login on VPS |
| 9 | **Hunter.io free** (email finder API) | $0: 50 credits/mo incl. API, no card; paid Starter ~$34–49/mo | Global business emails; India SMB hit-rate unproven | Low (official API) | **Trial only** for top-decile manual enrichment |
| 10 | **Apollo.io free** | $0: 900 credits/yr/seat (75/mo), API on free w/ work-email limits; paid from $49/seat/mo annual | Broad company/contact DB; credits burn per revealed contact (mobile +8) | Low (official API) | **Trial only**, same cap as Hunter |
| 11 | **MapLibre clustered GeoJSON → PMTiles (later) / deck.gl (analytics only)** | $0; PMTiles = static files, ~0 server RAM | 10k pins trivial as clustered GeoJSON; PMTiles scales to 100k+; deck.gl GPU scatter = millions | Low — OSS | **Phase 1 GeoJSON+cluster, Phase 2 PMTiles** (§5) |
| 12 | **Self-hosted Nominatim for all-India** | $0 licence but **does not fit**: PBF 1.73 GB → DB ~17–30 GB (10× rule), import wants multi-GB cache; country import comfortable at 16–32 GB RAM per guides | Excellent if it ran (full OSM addresses) | Low (ODbL) | **Reject on this VPS** — needs separate 16 GB+ host; swap already 100% |
| 13 | **data.gov.in PIN directory API as lat/lng source** | $0 w/ free API key registration | Core directory has **no lat/lng** (office/district/state fields); lat/lng variants exist w/ known errors (points outside India) | Low–Med — OGD terms; key required (§1.2) | **Don't rebuild** — kalki pins already ≈ this data, cleaned better locally |
| 14 | **Lusha free / RocketReach free** | Lusha $0: 40 credits/mo incl. API; RocketReach free = ~3–5 one-off lookups only, then ~$69+/mo | Lusha usable tiny trial; RocketReach free is effectively a demo wall | Low (official) | Lusha optional trial; **RocketReach free tier is not a tier** — skip |
| 15 | **gosom / omkarcloud Google Maps scrapers** | gosom MIT $0 (Docker image 474 MB, headless-browser RAM); omkarcloud = commercial funnel (200 searches/mo free claim) | Best SMB data (phones, ratings, reviews) **if it runs** — but Maps ToS-prohibited; datacenter-IP consent/CAPTCHA risk grows with volume | **High** — ToS violation, IP bans, no SLA; violates public-data-only charter | **No for production on this VPS.** At most a tiny manual validation sample off-VPS |
| 16 | **Indeed / Naukri / Glassdoor / Trustpilot keyless JSON** | — | Nothing open: Indeed publisher API retired 2021; Glassdoor API closed, merged into Indeed; all four returned **403 from this VPS** (live, §3) | High if scraped (WAF/Akamai blocks) | **Drop assumption** — do not plan collectors on these |
| 17 | **BharatMaps / Survey of India tiles** | $0 listed, but TLS broken from VPS (`curl 60` self-signed chain, live) and **no clear open tile licence**; 2021 geospatial guidelines still restrict re-use/resale of finer-than-threshold licensed data | Authoritative Indian base maps | **Med–High** — hotlinking/mirroring tiles for a lead product is legally unclear | **Do not use** — OSM/OpenFreeMap is safer and works |
| 18 | **OpenPOI (openpois.org)** | $0 ODbL | **US-only** data (OSM ~8.7M + Overture ~13.1M US POIs, conflated w/ calibrated confidence) | Low | **Not applicable to India** — copy its conflation/confidence method only |

---

## 1. Geocoding

### 1.1 Self-hosted Nominatim — realistic India numbers (tested + documented)
- Geofabrik `india-latest.osm.pbf`: **1,726,060,890 bytes** (HEAD from VPS, 2026-12-25 build, redirects to dated file). ~1.6–1.7 GB range confirmed by multiple indexes.
- Nominatim docs: minimum 2 GB RAM to install at all; **full-planet needs 128 GB RAM / ~800 GB+ disk** (v5.x docs) — not our case. The useful rule from hosted guides: DB ≈ **10× PBF size** → India ≈ **17 GB before indexes/WAL**, plausibly **20–30 GB** settled. Disk here: 29 GB free *total* — the import alone would nearly fill the VPS before the app's own data.
- Import is the killer, not serving: osm2pgsql + PostgreSQL in parallel, cache-hungry, hours on 2 vCPU, and this box already has **swap 255/256 MiB used** and load ~1.6 from production. Country-scale guides put comfortable import at **16–32 GB RAM**; a 6 GB shared prod VPS is below the comfort floor even if the bare import squeaked through.
- Verdict stands: **no India Nominatim on this VPS.** If address geocoding ever becomes core, buy/rent a separate 16 GB host or use a hosted geocoder. City/state extracts (e.g. one metro PBF slice) *would* fit, but that's not the product need.

### 1.2 GeoNames IN + data.gov.in PIN directory (both downloaded/tested)
- GeoNames postal `IN.zip`: **1,742,805 bytes**, `IN.txt` = **155,570 rows, 19,238 distinct PINs**, 12 cols; accuracy field distribution: `1` (estimated) 15,665 rows, `3` 84,252, `4` (approximate) 55,653 — **no precise-grade rows**. Licence CC-BY 4.0 (readme fetched live). GeoNames itself warns India lat/lng accuracy "not yet comparable to other countries"; coords are place-name-derived, sometimes averaged from neighbouring codes.
- GeoNames cities `IN.zip` (gazetteer dump): **15,755,547 bytes** — trivially fits, good city/district fallback table.
- data.gov.in "All India Pincode Directory (Through WebService)": catalog page 200 (1.15 MB HTML); description lists Circle/Region/Division/Office/Pincode/Office Type/District/State — **no coordinates in the core directory**. Lat/lng PIN datasets circulating from OGD-derived sources are known to contain points outside India's borders (noted in dataset descriptions). The OGD datastore API needs a (free) API key — a no-key request returned the SPA HTML, not JSON. **KALKI's existing pins table already embodies this data at PIN level (see §1.4), so rebuilding it from data.gov.in adds a registration dependency for no gain.**

### 1.3 OpenStreetMap Overpass etiquette (live-tested)
- One query from VPS: shops in a 0.01° Connaught Place bbox → `{"nodes":"128","total":"128"}` in <1s. Without a proper `User-Agent` the same class of request got **406 Not Acceptable** — UA + `Accept: application/json` is mandatory etiquette, not optional.
- Policy (wiki/docs): public instance guideline ≈ **≤10,000 queries/day and ≤1 GB/day**, no parallel hammering; **"commercial use should use self-hosted or paid Overpass servers"** and usage in commercial apps is against the policy in pretty much all cases. A lead platform is exactly the bulk/commercial case → **Overpass = tiny research spot-checks only**. Bulk POI = Geofabrik PBF processed offline, or Overture Parquet (§2).

### 1.4 Audit of existing `geodata/pins.sqlite3` — how bad is it, really?
Live read-only audit (2026-12-26):

| Metric | Value |
|---|---|
| Rows / distinct PINs | **19,300 / 19,300** (no dup PINs; ≈100% of India's ~19.3k PIN codes — the "155k" figure is *post offices*, not PINs) |
| Districts+states / states | 730 district-state pairs, 727 rows in `district_centroids`, 36 states/UTs |
| Null / out-of-India-bbox coords | 0 (lat 7.45–36.66, lng 68.66–96.47) |
| Pins >100 km from their district **median** | **1,134 (5.9%)**; >300 km: **469 (2.4%)** |
| Worst offender | `641606` Tiruppur labelled (33.749, 84.388) — **2,637 km** from district median (10.94, 77.30); GeoNames puts it at (10.889, 77.217) |
| Mean-centroid vs median-centroid skew (districts ≥10 pins) | median **7.6 km**, p90 46 km, max **414 km** (Chhotaudepur); **356/551 districts skewed >5 km, 115 >20 km** |
| Stored `district_centroids` vs recomputed mean | median diff **6.0 km**, max **577 km** — table is also stale/inconsistent vs current pins |
| vs GeoNames PIN-median (19,117 overlapping PINs) | median disagreement 18.9 km, >10 km: 12,625, >100 km: 1,312 — most <100 km gaps are legitimate (post-office point vs place-list median across a wide PIN area); the >100 km tail is where one source is simply wrong |
| Metro spot-checks | 110001, 400001, 600001, 302001, 411001 all within ~1–3 km of GeoNames — urban pins are sane |

**Conclusion:** coverage is complete at PIN level and urban accuracy is fine, but ~6% of pins carry wildly wrong coordinates (bad joins in the source lat/lng), and because centroids are computed **means**, those outliers poison district points (Chhotaudepur's centroid sits ~414 km from its median pin cluster). Any distance-based ranking or "nearby leads" feature built on current centroids will be visibly wrong for ~65% of districts by >5 km. Fix is cheap and offline (§6): state-bbox + >100 km-from-district-median rejection, then **median** (or trimmed-mean) centroids. GeoNames (CC-BY) is the cross-check for rejecting/repairing the worst pins — e.g. 641606 is unambiguous.

### 1.5 Tiles: OpenFreeMap (live-verified) vs BharatMap/Survey of India
- OpenFreeMap: style `https://tiles.openfreemap.org/styles/liberty` → 200, 43,311 bytes; versioned planet tile (Delhi z12/2926/1707) → **200, 164,047 bytes, ~0.06 s**. No key/registration/limits stated; donation-funded (no SLA — plan a fallback style URL). Gotcha found live: the un-versioned path `/planet/{z}/{x}/{y}.pbf` returns a **0-byte "empty tile wildcard"** — always load via the style/TileJSON URL (`.../planet` TileJSON points at `/planet/20261220_080001_pt/...`), never hardcode tile paths. Offline use capped at 3,000 tiles / 50 MB per download in their ToS.
- BharatMaps (`bharatmaps.gov.in`): from the VPS, TLS fails verification (`curl (60) self-signed certificate in certificate chain`, also with `-k` the chain is broken) — operationally unreliable as a tile dependency. Survey of India site itself loads (200) but publishes no open tile licence; post-2021 geospatial liberalisation still prohibits re-use/resale of licensed finer-than-threshold data. **Verdict: no BharatMap/SoI tiles in a commercial lead product.** OSM via OpenFreeMap is legally clean (ODbL attribution) and works today.

## 2. POI / business data

- **Google Maps scrapers.** gosom/google-maps-scraper: MIT, ~8.6k stars, actively maintained (pushes Dec 2026, Docker image 474 MB). omkarcloud/google-maps-scraper: ~4.0k stars but a commercial funnel ("200 searches/month free" drive to paid cloud). Both extract exactly the SMB fields we want (phone, website, rating, reviews). The blockers are not code quality: **(a)** scraping Google Maps violates Google Maps Platform ToS; **(b)** datacenter-IP viability — a single Maps search page GET from this VPS returned 200 (203 KB shell), but that proves nothing about the protobuf/consent/CAPTCHA endpoints at volume, and the same VPS IP got 403s from Indeed/Naukri/Glassdoor/Trustpilot (§3), i.e. this IP class is already reputation-flagged; **(c)** headless-browser RAM on a 6 GB box with swap full. **Not run** (would exceed tiny-budget/no-login bounds and the public-data charter). If ever used: tiny manual validation sample from a non-datacenter connection, off-VPS, never as the pipeline.
- **OSM POI completeness (Indian SMBs):** real but patchy. Metros have dense shop/amenity tagging (128 shops in one CP block, live Overpass count); small-town/rural kirana, services, home businesses are largely absent, and phone/website/hours fields are sparse even where a POI exists. Treat OSM as a **seed + confidence signal**, not a lead list.
- **Overture Maps Places (recommended bulk source):** free GeoParquet on public S3, no key, monthly releases; query a bbox with DuckDB (`read_parquet('s3://overturemaps-us-west-2/release/<rel>/theme=places/type=place/*')`) and store only the India/city slice. Fields include categories, phones, websites, social profiles — better lead shape than raw OSM tags, at zero server RAM if filtered remotely. Licence attribution required (ODbL/CDLA mix per theme).
- **Foursquare OS Places:** genuinely free (Apache-2.0 + NOTICE attribution, 100M+ POIs, 200+ countries) **but no longer anonymous**: since Oct 2025, future releases require the Places portal token / Iceberg catalog, Snowflake, or gated-HuggingFace approval (HF API live-checked: `"gated":"auto"`, last modified 2026-12-17). The paid Places API is a separate product (≈500 free Pro calls). Worth one free registration for an India bbox slice; do not download the planet file-set onto this VPS.
- **OpenPOI:** elegant conflation/confidence method, but snapshots are **US-only** (OSM ~8.7M + Overture ~13.1M US POIs). Copy the method (cross-source match = confidence), not the data.

## 3. Hiring / review signals, keyless — what actually answered from the VPS

Verified live shapes (no auth):
- **Greenhouse:** `GET boards-api.greenhouse.io/v1/boards/{token}/jobs?content=false` → Anthropic board **737 jobs / 531 KB**, Airbnb **198 / 153 KB**, ~0.2 s. Fields: `absolute_url`, `location.name`, `metadata`, `data_compliance`. Use `content=false` to keep payloads small.
- **Lever:** `GET api.lever.co/v0/postings/{slug}?mode=json` → Palantir board returns a bare JSON array (200). Dead slugs (databricks, veeam in our test) return `404 {"ok":false,"error":"Document not found"}` — companies migrate ATSs, so slug discovery/validation is part of the collector. EU boards are on `api.eu.lever.co`.
- **Ashby:** `GET api.ashbyhq.com/posting-api/job-board/{slug}` → Ramp **178 jobs**, Notion **174 jobs**, but full payloads are **~3 MB/board** (descriptions included) — request fields selectively / cache, poll per-board at most hourly. Cleanest schema of the three (`title`, `department`, `location`, `publishedAt`, `employmentType`, `workplaceType`).

All three are public-by-design board APIs ⇒ low ToS risk, and India relevance comes from filtering `location` strings (city names) — global firms hiring in Bengaluru/Pune/Hyderabad/Gurugram are the signal, which is exactly the SMB-adjacent prospecting use.

**Not open (live 403s from this VPS, Chrome UA, one request each):**
- Indeed (`in.indeed.com/jobs?…`) → **403**. Public Publisher API was retired in 2021; only partner/feed arrangements remain.
- Naukri (`naukri.com/…-jobs-in-jaipur`) → **403 Akamai "Access Denied"**.
- Glassdoor (`glassdoor.co.in/Job/…`) → **403 "Security | Glassdoor"** interstitial. API closed to new applicants; Glassdoor merged into Indeed (Recruit, 2025–26).
- Trustpilot company page → **403 AWS WAF "Verifying Connection"** interstitial. Their API is partner/business-tier (own-business reviews w/ OAuth; third-party pricing reporting puts API at Premium ~$799/mo/domain; cross-company data is application-gated "Data Solutions").

**Conclusion:** the planned Greenhouse/Lever/Ashby collectors are the *only* keyless hiring signals that exist in 2026. Google Reviews have no free official keyless API either (Places API is paid/keyed; page scraping = §2 risk). Budget zero effort on Indeed/Naukri/Glassdoor/Trustpilot JSON.

## 4. Lead-data platforms — free tiers, honestly

Checked against vendor pricing pages/docs (Dec 2026):

| Platform | Genuinely free? | API on free? | Paid reality | India-SMB verdict |
|---|---|---|---|---|
| **Apollo.io** | Yes: 900 credits/seat/yr (75/mo), no card | Yes on all plans; free needs verified work email for people/company search; enrichment burns credits (email 1, mobile ≈ +8) | Basic $49/seat/mo billed annually (30k credits/seat/yr pool) | Trial for manual top-lead enrichment only |
| **Hunter.io** | Yes: 50 credits/mo, no card, no time limit | Yes, incl. free (domain search/email finder/verifier; no charge when nothing found — helps miss-rate) | Starter ~$34–49/mo | **Best free trial candidate** — miss-friendly pricing |
| **Lusha** | Yes: 40 credits/mo, 1 seat | Yes, strictly rate-limited on free | Starter $37.45/mo billed annually (4,800 credits/yr) | Optional micro-trial; 40 credits evaporates instantly |
| **RocketReach** | **No meaningful free tier**: ~3–5 one-off lookups for a new account, then paywall | API key issued but lookups capped | Essentials ~$69/mo | Skip — free tier is a demo |

**Recommendation:** run Hunter (50/mo) + Apollo (75/mo) as *manual* enrichment for the highest-scored ~100 Indian SMB leads, measure verified-email hit-rate and connect/reply rate, and only discuss a paid seat if cost-per-conversation beats the free/organic baseline. Nobody's India-SMB mobile coverage justifies a paid seat sight-unseen, and Apollo/Lusha credit math (reveals, exports, waterfall all burn credits) makes "unlimited-ish" paid plans far less unlimited than marketing copy suggests. Flagged plainly: these are paid walls with free samples, not free data platforms.

## 5. Map rendering at scale (10k+ pins, mobile-first PWA)

Current web stack already ships `maplibre-gl ^5.14.0` (+ `geojson-vt`, `vt-pbf`, MLT) — good foundation, no new dependency needed for phase 1.

- **≤ ~50k points (our 10k–20k pin world):** MapLibre **GeoJSON source with built-in Supercluster clustering** (`cluster:true, clusterMaxZoom:14, clusterRadius:50`), circle/symbol layers only (no HTML markers — they die on mobile), coordinates rounded to 6 dp, strip unused properties, cap `maxZoom` ~14–16 for the points source, and serve **bbox-filtered** data per viewport instead of the whole dataset. MapLibre's own large-data guide endorses exactly this (cluster + shrink + chunk + vector-tile only when bigger). 19.3k pins ≈ 2–3 MB GeoJSON worst-case unfiltered — fine, and bbox filtering makes it <200 KB typical.
- **>50–100k points / always-loaded layers:** pre-tile to **PMTiles** (tippecanoe/manby offline on a cron, single static file served by the existing VPS/nginx — ~0 server RAM, HTTP-range reads). deck.gl is the wrong default for a mobile PWA (bundle + GPU assumptions); the OSINT-dashboard pattern is MapLibre for cartography + deck.gl only as an opt-in desktop analytics layer (scatter/hexbin/arc) where millions of points justify GPU buffers.
- Keep basemap tiles on OpenFreeMap (§1.5); never self-serve tiles from this 6 GB box.

## 6. Recommended mapping stack for this VPS (final)

1. **Basemap/render:** MapLibre GL JS 5.x (already installed) + OpenFreeMap `styles/liberty` via its style URL (never hardcoded versioned tile paths), OSM attribution on-map. Fallback style URL configured in case the donation-funded service is down. No tile server on the VPS.
2. **Geocoding (offline-first, capped online):**① clean `pins.sqlite3` now — drop pins >100 km from their district median (1,134 pins) and any outside their state bbox, recompute `district_centroids` as **medians** of survivors; ② load GeoNames IN postal (1.7 MB) + cities (15.8 MB) sqlite tables as cross-check/repair/fill; ③ public Nominatim only for unresolved address strings, ≤1 req/s, identifying UA, permanent disk cache. **No self-hosted Nominatim on this host** (needs a separate 16 GB+ machine if ever justified).
3. **POI/leads bulk:** monthly **Overture Places** GeoParquet via DuckDB remote bbox queries (city/district slices only), conflated with an offline-processed Geofabrik India PBF slice (transient 1.73 GB in /tmp batches); OSM Overpass public instance reserved for ≤ a few tiny elucidation queries/day with proper UA. Foursquare OS Places India slice as an optional second source after one free portal registration. **No Google Maps scraping on this VPS** (ToS + datacenter-IP + RAM); gosom only as an off-VPS manual validation sample if ever needed.
4. **Signals:** Greenhouse/Lever/Ashby public JSON collectors (verified shapes above; `content=false` where available, per-board caching, daily/hourly caps, India-location filter). **Drop** Indeed/Naukri/Glassdoor/Trustpilot/Google-Reviews keyless assumptions — all 403/blocked live.
5. **Enrichment:** Hunter free (50 credits/mo) + Apollo free (75/mo) for manual top-decile leads; measure hit-rate on ≥100 Indian SMBs before any paid seat. Lusha optional; RocketReach skip.
6. **Rendering scale path:** Phase 1 (now): bbox-filtered clustered GeoJSON in MapLibre. Phase 2 (>50k lead pins): nightly PMTiles build for the leads layer. deck.gl only as a desktop analytics toggle.
7. **Resource envelope:** everything above adds <500 MB disk and <200 MB resident RAM — compatible with a 6 GiB VPS whose swap is already saturated; the two rejected options (India Nominatim, self-served tiles/scrapers) are precisely the ones that would have taken the box down.

*Evidence note:* all sizes, status codes, counts and payloads above are from live tests run 2026-12-26 (VPS egress): Geofabrik HEAD 1,726,060,890 B; GeoNames zips 1,742,805 B / 15,755,547 B; OpenFreeMap style 43,311 B + tile 164,047 B; Overpass CP count 128 (406 without UA, 200 with); ATS payloads as §3; Indeed/Naukri/Glassdoor/Trustpilot 403; BharatMaps TLS `curl 60`; HF FSQ dataset `"gated":"auto"`. Nominatim India RAM/disk figures are estimates from the 10× rule + vendor docs, flagged as such — no import was attempted on this production box.
