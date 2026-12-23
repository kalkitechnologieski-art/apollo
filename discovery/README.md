# Kalki discovery lane

Zero-browser, public-data-only lead discovery built on the self-hosted
**SearXNG** instance (`http://127.0.0.1:8888`). It turns plain search queries
into a 24/7 JSONL stream of high-intent leads across platforms - without ever
touching the platforms' servers directly.

```
queries.py   query template library per niche x source (strict quoting, caps)
client.py    SearXNG JSON client: timeout, retry+backoff, >=2s pacing, budget
normalize.py canonical URLs, platform classification, noise drop, dedupe
run.py       CLI -> out/*.jsonl + summary table
tests/       pure unit tests (no network)
```

## Public-data-only rules (non-negotiable)

* **Only SearXNG is contacted.** One HTTP endpoint: the self-hosted
  metasearch instance. The lane never fetches a result URL - no direct
  LinkedIn/Instagram/Google requests, ever. `client.py` has no other transport.
* **Auth walls respected.** No logins, cookies, sessions or CSRF tricks; no
  credentials of any kind are read or stored (`--base-url` is the only endpoint
  setting, and there is no auth support in the client).
* **Robots-conscious.** We do not crawl sites at all; we keep only the SERP
  metadata (title, snippet, URL) that search engines already publish, and we
  pace requests (>= 2s) to the one server we do use.
* **No private data.** Public profile/business pages and posts only; nothing
  behind a login, nothing scraped from private groups or DMs.
* Leads are pointers for a human to review - the JSONL contains no personal
  data beyond what the public SERP already shows.

## Quick start

```bash
cd /opt/kalki/discovery
python3 run.py --niche vastu --source linkedin --limit 20 --dry-run   # plan only
python3 run.py --niche vastu --source instagram --budget 12           # live
python3 run.py --niche all --source all --max-queries 20 --budget 40  # 24/7 job
python3 -m unittest discover -s tests -v                              # tests
```

`SEARXNG_URL` overrides the SearXNG base URL (default `http://127.0.0.1:8888`).
The lane uses the `web` category by default: on this instance `general`
returns empty responses while `web` works (see `ENGINE_STATUS.md`).

## CLI reference

| flag | default | meaning |
|---|---|---|
| `--niche` | `vastu` | `vastu`, `astrology`, `tech_saas`, `all` |
| `--source` | `linkedin` | `linkedin` (profiles+posts), `linkedin_profiles`, `linkedin_posts`, `instagram`, `reviews`, `hiring`, `reddit`, `all` |
| `--city` | niche default | override the city used in local dorks |
| `--limit` | 20 | max kept records per query |
| `--per-source` | 2 | queries generated per niche/source pair |
| `--max-queries` | 24 | hard cap on planned queries per run |
| `--budget` | 40 | hard cap on HTTP requests per run (retries included) |
| `--min-interval` | 2.0 | seconds between request starts (pacing) |
| `--timeout` | 30 | per-request timeout in seconds |
| `--max-retries` | 2 | retries on transient failures (backoff 2s, 4s, ...) |
| `--engines` | - | restrict to comma-separated SearXNG engine names |
| `--categories` | `web` | SearXNG category set |
| `--out` | `./out` | JSONL output directory (gitignored) |
| `--keep-files` | 50 | JSONL files retained in `out/` |
| `--dry-run` | off | print planned queries, send nothing |
| `--json` | off | machine-readable summary |

Exit codes: `0` success (even partial), `2` usage error, `3` no records and all
queries failed.

## Output

One JSON object per line, e.g.:

```json
{"url": "https://www.linkedin.com/in/...", "canonical_url": "https://linkedin.com/in/...",
 "title": "...", "snippet": "...", "platform": "linkedin", "engines": ["bing"],
 "score": 2.5, "niche": "vastu", "source": "linkedin_profiles", "city": "Indore",
 "query": "site:linkedin.com/in/ \"vastu consultant\" \"Indore\"", "fetched_at": "..."}
```

`platform` is one of `linkedin`, `instagram`, `facebook`, `x`, `reddit`,
`quora`, `telegram`, `youtube`, `gbp`, `other`. Records are deduped by
canonical URL across the whole run.

## Scheduling 24/7

systemd timer (recommended):

```bash
sudo cp deploy/kalki-discovery.service deploy/kalki-discovery.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kalki-discovery.timer
systemctl list-timers | grep discovery
journalctl -u kalki-discovery -n 50
```

or cron (`deploy/crontab.example`):

```
15 0,6,12,18 * * * cd /opt/kalki/discovery && /usr/bin/python3 run.py --niche all --source all --max-queries 20 --budget 40 >> out/cron.log 2>&1
```

Budget math: `--budget 40` x 4 runs/day = **<= 160 requests/day**, paced at
>= 2s - roughly 2-4 minutes of wall time per run (24 queries x (2s pacing +
~3-10s SearXNG response)). JSONL output is pruned to the newest 50 files.

## Ops notes

* SearXNG health is the only external dependency: `curl -s
  'http://127.0.0.1:8888/search?q=test&format=json'`.
* Engine availability shifts with rate limits - check `ENGINE_STATUS.md` when
  runs come back empty; the summary prints unresponsive engines per run.
* The instance is shared with the lead-engine pipeline - keep the pacing and
  budget defaults unless you have a reason not to.
