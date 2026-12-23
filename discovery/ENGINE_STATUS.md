# SearXNG engine status

Instance: `searxng/searxng:latest` at `127.0.0.1:8888`
Config: `/opt/searxng/settings.yml` (timestamped backups next to it)
Measured: 2026-12-23 from the VPS itself.

## Method
- JSON API: `GET /search?q=...&format=json`
- Engine-isolated probes: `&engines=<name>`, 3 runs per engine, distinct queries
- Aggregate probes: `&categories=web` (the `general` category is broken, see below)
- Relevance checked by eye: do result titles/URLs match the query terms?

## Status table

| engine | isolated probes (3x) | aggregate `web` | verdict | action |
|---|---|---|---|---|
| bing | 10 / 10 / timeout | 10 | parser returns unrelated pages | kept; lane relevance-guard drops junk |
| mwmbl | 15 on-topic, then timeouts | - | most relevant for dorks; ignores `site:`; flaky | kept |
| seznam | suspended / too many requests | 10 | rate-limited but real | kept |
| naver | 0 (silent) | 15 | only works in aggregate | kept |
| google cse | rate limited | 20 | works when not limited | kept |
| 360search | 6-7 results | - | works; operator-ignorant | kept |
| quark | 10 then crash | - | flaky | kept |
| brave | suspended | suspended | dead from this IP | removed |
| qwant | timeout / denied | denied | dead | removed |
| yahoo | timeout x3 | 11 once | unreliable | removed |
| yep | HTTP 404 api.yep.com | - | dead | removed |
| mojeek | 0 results | - | dead parser | removed |
| startpage | 0 results | - | dead parser | removed |
| duckduckgo | CAPTCHA | denied | walled | removed |
| google | 403 | denied | walled | removed |
| wikidata | - | - | not lead-relevant | removed |
| wikipedia | HTTP 400 | - | broken | left as-is |

## Key findings
1. `categories=general` returns empty responses; `categories=web` works. The lane always queries `categories=web`.
2. `disabled: true` does not exclude an engine on this build; `use_default_settings.engines.remove` does (verified after restart).
3. Variant engines share the base engine's network: removing `qwant` but not `qwant images/videos/news` crash-loops the worker with `KeyError: 'qwant'`. Remove together.
4. The VPS IP is the limiting factor: brave/google/qwant/duckduckgo answer 429/CAPTCHA/403 regardless of config.
5. `bing` returning unrelated pages is an engine-parser issue; the lane's relevance guard (`required_any`) drops those records.
6. The instance is shared with the lead-engine pipeline (~1 query / 6 min): keep pacing >= 2 s and a per-run budget.

## Config changes applied
- `search.timeout`: 6.0 -> 10.0; `bing` timeout 8.0
- dead/walled engines removed via `use_default_settings.engines.remove`
- `formats: [html, json]` kept (JSON API verified)
- backups: `settings.yml.bak-<epoch>`

## Re-test
```bash
curl -s 'http://127.0.0.1:8888/search?q=test&format=json' | head -c 200
curl -s 'http://127.0.0.1:8888/search?q=vastu+consultant&format=json&engines=mwmbl'
curl -s 'http://127.0.0.1:8888/search?q=vastu+consultant&format=json&categories=web'
docker logs --since 30m searxng 2>&1 | grep -E 'ERROR|WARNING' | tail -30
```

