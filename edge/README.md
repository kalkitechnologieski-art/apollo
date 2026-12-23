# kalki-edge

Cloudflare edge layer for kalki: the public front door, shortlinks, form-capture intake and the map snapshot cache. Lives in `/opt/kalki/edge/`; deployed to Cloudflare Workers Paid ($5/mo plan, zero overage target).

The worker is **only** invoked for `/api/edge/*` and `/go/*` (see `assets.run_worker_first`). Everything else is served by Workers Static Assets, which are free/unlimited.

```
browser ──► Cloudflare edge
              ├── /            → Static Assets (./out, SPA fallback)   [free/unlimited]
              ├── /go/:code    → worker → D1 shortlinks → 301
              ├── /api/edge/health  → worker (binding presence)
              └── /api/edge/capture → worker → Turnstile → Queue → consumer → VPS API
                                                        └── D1 capture_staging (outage buffer)
VPS (FastAPI) ──60s──► scripts/map-snapshot-push.mjs ──► KV map:snapshot:v1
```

## Layout

| Path | Purpose |
| --- | --- |
| `wrangler.jsonc` | Real account config (verified IDs). Placeholder template: `wrangler.example.jsonc`. |
| `worker/index.ts` | Fetch handler for `/api/edge/health`, `/api/edge/capture`, `/go/:code`. |
| `worker/bindings.d.ts` | Minimal binding types (no `@cloudflare/workers-types` install needed). |
| `queue/consumer.ts` | Queue consumer: stage in D1, forward batch to VPS, retry/backoff, dry-run. |
| `d1/schema.sql` | `shortlinks` + `capture_staging` with indexes. |
| `lib/*.mjs` | Pure logic shared by worker, scripts and tests (no deps). |
| `scripts/map-snapshot-push.mjs` | VPS → KV map snapshot push (dry-run by default). |
| `test/*.test.mjs` | `node --test` suite (Node built-ins only, no wrangler needed). |

## Verified Cloudflare resources (2026-12-23)

| Resource | Name | ID |
| --- | --- | --- |
| Account | kalki (Kalkitechnologies.ki@gmail.com) | `e12917ed742c11f1f00b4b05c2ebed20` |
| KV (MAP_CACHE) | `kalki-map-cache` | `e0143dd412614aafa115cbbd680b761e` |
| D1 (EDGE_DB) | `kalki-edge` | `7f631fe0-aff3-446e-9996-0f40ad91ce4b` |
| Queue (CAPTURE_Q) | `kalki-capture-queue` | `bb71739ef4484b2184300c496cce8d76` |
| R2 (ARCHIVE) | `kalki-r2-vault` | bucket name is the identifier |

Live-verified on 2026-12-23 through the Cloudflare dashboard:

- all four resources exist (KV, D1, Queue, R2) and the IDs above were read from the dashboard;
- `d1/schema.sql` was applied to the real `kalki-edge` database - `shortlinks`, `capture_staging` and the three indexes are present in `sqlite_master`;
- the worker's exact shortlink SQL ran against real D1 (insert → lookup → click counter → row removed).

## Deployment status

- **Deployed**: `https://kalki-edge.kalki-edge.workers.dev` (version `a58a611f-08ce-4d17-9ada-a8f5b1854ca2`, workers.dev subdomain `kalki-edge`).
- Custom domain `edge.kalki-intelligence.in`: the owner/main session adds the CNAME (not done from here).
- Live-tested: `/api/edge/health` 200 with all bindings true; `/go/:code` 301 (click counter incremented), unknown/invalid code 404; capture 400/413/415/403 paths; POST health 405; static asset `/` 200; `/api/edge/ai/chat` real model calls (see below).
- **Secrets not set** (values unknown here): `TURNSTILE_SECRET_KEY`, `VPS_INGEST_TOKEN`, `MAP_SNAPSHOT_TOKEN`, `AI_SHARED_SECRET` (optional). Until `TURNSTILE_SECRET_KEY` exists, `/api/edge/capture` correctly fails closed with 403.

## AI chat endpoint (`/api/edge/ai/chat`)

One endpoint, two methods:

- `GET` - status only (no model call, no cost): allowed models, today's neuron usage, rate-limit mode.
- `POST` - one chat completion under a hard daily neuron budget:

```bash
curl -s -X POST https://kalki-edge.kalki-edge.workers.dev/api/edge/ai/chat \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"Reply with exactly: KALKI-OK"}],"max_tokens":32}'
# {"ok":true,"model":"@cf/ibm-granite/granite-4.0-h-micro","response":"KALKI-OK",
#  "usage":{"neurons":0.121...,"prompt_tokens":39,"completion_tokens":6},
#  "budget":{"day":"20261223","used":31,"cap":8000}}
```

Request rules (strict validation, unknown fields dropped): body ≤ 8 KiB JSON; exactly one of `prompt` (≤4000 chars) or `messages` (1-20 of `{role: system|user|assistant, content}`); `max_tokens` 1-512 (default 256); `model` must be in the allowlist.

Model allowlist: `AI_MODEL_ALLOWLIST` (first entry is the default). Verified live against the account on 2026-12-23: `@cf/meta/llama-3.1-8b-instruct` is **not offered**; the default is `@cf/ibm-granite/granite-4.0-h-micro` (cheapest verified text-generation model, real calls cost ~0.02-0.12 neurons). `@cf/meta/llama-3.2-11b-vision-instruct` exists but requires accepting a Meta license agreement first - not accepted on the owner's behalf.

Daily neuron budget (hard cap):

- KV key `ai:neurons:YYYYMMDD` (UTC), TTL 2 days.
- Cap: `AI_DAILY_NEURON_CAP` (default **8000** - the owner playbook's cap even though the plan grants 10k/day).
- The estimated cost is **reserved before** the call (`AI_NEURONS_PER_TOKEN`, default 0.1, applied to input tokens + max_tokens). The real `usage.neurons` from the API corrects the counter **upward only**, so the cap can never be overspent by the estimate.
- Exhausted budget → `429 {"ok":false,"error":"ai_budget_exhausted",...}` (stable code).

Access control:

- If `AI_SHARED_SECRET` is set: `x-ai-secret: <value>` header required (constant-time compare), 401 otherwise.
- If not set: allowed, but rate-limited per client IP: `AI_RATE_LIMIT_PER_HOUR` (default 20/hour) via KV `ai:rl:<sha256(ip)>:<YYYYMMDDHH>` - raw IPs are never stored.

Privacy: prompt content is never logged or stored. KV holds only neuron counts, hashed IP counters and metadata.

Env vars: `AI_DAILY_NEURON_CAP`, `AI_MODEL_ALLOWLIST`, `AI_NEURONS_PER_TOKEN` (optional), `AI_RATE_LIMIT_PER_HOUR`, `AI_SHARED_SECRET` (`wrangler secret put`, optional).

**Not live-tested** (needs credentials or a deploy this session cannot do):

- the shared-secret mode of the AI endpoint (`AI_SHARED_SECRET` is not set; the constant-time compare is unit-tested);
- Turnstile `siteverify` (needs a real Turnstile widget + secret);
- the KV snapshot write of `map-snapshot-push.mjs` (needs a scoped API token; the dry-run path is tested against the real API).

Still open (owner action, see [Deploy runbook](#deploy-runbook)):

- **API token** for `wrangler deploy` (and a scoped one for the snapshot script).
- **Turnstile** widget + `TURNSTILE_SITE_KEY`/`TURNSTILE_SECRET_KEY`.
- **VPS ingest endpoint** (`VPS_INGEST_URL`) and its bearer token.
- **Dead letter queue** `kalki-capture-dlq` (not created; only the main queue was authorized).
- **Zones**: `kalki-intelligence.in` / `astradesk.kalki-intelligence.in` are **not** on this account (the zones API returns empty for both). Zone IDs must come from wherever the DNS actually lives.

## Tests (no installs, no network)

```bash
cd /opt/kalki/edge
node --test
```

Covers: shortlink code charset/length, `/go` path parsing, capture payload validation and size limit, PII-free queue message shape, canonical JSON hashing, snapshot change detection, signal extraction/capping, KV size limit, and the wrangler config invariants (golden rules: no `run_worker_first: ["/*"]`, sampling 0.1, binding names, no Durable Objects).

Do **not** run `npm install` on the VPS; the test suite and the snapshot script only use Node built-ins.

## Deploy runbook

Run from `/opt/kalki/edge` on a machine with Node + wrangler (install once on a dev machine, not the VPS):

```bash
npm install            # dev machine only; installs wrangler + typescript
npx wrangler login     # or: export CLOUDFLARE_API_TOKEN=... CLOUDFLARE_ACCOUNT_ID=...
npx wrangler whoami
```

1) Create resources (skip ones that already exist):

```bash
npx wrangler kv namespace create MAP_CACHE
npx wrangler d1 create kalki-edge
npx wrangler queues create kalki-capture-queue
npx wrangler queues create kalki-capture-dlq     # then uncomment dead_letter_queue in wrangler.jsonc
npx wrangler r2 bucket create kalki-r2-vault     # after activating R2 in the dashboard
```

2) Paste IDs into `wrangler.jsonc` (search `REPLACE_WITH_`, or copy from `wrangler.example.jsonc`).

3) Apply the D1 schema:

```bash
npx wrangler d1 execute EDGE_DB --remote --file=./d1/schema.sql
```

4) Secrets:

```bash
npx wrangler secret put TURNSTILE_SECRET_KEY   # Turnstile dashboard → widget → secret
npx wrangler secret put VPS_INGEST_TOKEN       # bearer token the VPS ingest expects
```

5) Build the frontend into `./out` (owned by the `web/` agents), or bootstrap a placeholder:

```bash
mkdir -p out && printf '<!doctype html><meta charset=utf-8><title>kalki</title>' > out/index.html
```

6) Deploy and smoke-test:

```bash
npx wrangler deploy
curl -s https://kalki-edge.<subdomain>.workers.dev/api/edge/health
curl -si https://kalki-edge.<subdomain>.workers.dev/go/doesnotexist   # expect 404
```

7) Tail logs only while debugging (sampling is 0.1 to keep volume/cost bounded):

```bash
npx wrangler tail
```

## Spend caps and budget alerts (zero-overage)

Set these in the Cloudflare dashboard once per account (wrangler cannot set them):

1. **Workers spend cap**: Manage Account → Billing → Plans → Workers Paid → set spend limit to **$0.50** above the plan. Never exceed the $5/mo plan.
2. **Durable Objects spend cap**: same screen → **$0.10**. (This project has no DOs; the cap protects against accidental future use.)
3. **Budget alerts**: Billing → Notifications / Budget alerts → add alerts at **$5.25** and **$6.00**.
4. Keep `observability.head_sampling_rate` at **0.1** (log volume is a real cost driver).
5. Keep `run_worker_first` scoped to `/api/edge/*` + `/go/*` - never `["/*"]`.

## Cloudflare Access (admin / CRM / noVNC only)

Access is only in front of admin surfaces, never the public site, `/go/*` or `/api/edge/capture` (capture is protected by Turnstile).

1. Zero Trust dashboard → Access → Applications → Add self-hosted application.
2. Create one application per hostname (e.g. `admin.kalki-intelligence.in`, `crm.kalki-intelligence.in`, `novnc.kalki-intelligence.in`) or one application with path rules.
3. Policy: Allow, include `Emails` = owner emails (or a one-time-PIN identity provider), session duration 24h.
4. Do not add Access policies to the map/capture/shortlink hosts.
5. Zone IDs are required for the hostnames: they are not on the Cloudflare account yet (see open items), so finish this after DNS is settled.

## Map snapshot push (VPS → KV, every 60s)

The script fetches `/api/v1/map/signals`, keeps the latest 200 contactable dots, canonicalizes the JSON, gzip-compresses it, and writes the single KV key `map:snapshot:v1`. It stores `sha256` in KV metadata and **skips the write when unchanged** (idempotent). Dry-run is the default.

Env (`/etc/kalki/map-snapshot.env`, mode 0600):

```bash
MAP_SNAPSHOT_URL=http://127.0.0.1:8000/api/v1/map/signals
MAP_SNAPSHOT_TOKEN=<token accepted by the API identity dependency>
MAP_SNAPSHOT_LIMIT=200
CF_ACCOUNT_ID=e12917ed742c11f1f00b4b05c2ebed20
CF_API_TOKEN=<scoped token: Workers KV Storage → Edit>
KV_NAMESPACE_ID=e0143dd412614aafa115cbbd680b761e
```

Manual check:

```bash
cd /opt/kalki/edge
node scripts/map-snapshot-push.mjs              # dry-run: prints hash/bytes, writes nothing
node scripts/map-snapshot-push.mjs --write      # gzip + single KV write (only when changed)
node scripts/map-snapshot-push.mjs --write --no-gzip
```

systemd timer (60s cadence):

```ini
# /etc/systemd/system/kalki-map-snapshot.service
[Unit]
Description=kalki map snapshot → Workers KV
After=network-online.target

[Service]
Type=oneshot
EnvironmentFile=/etc/kalki/map-snapshot.env
ExecStart=/usr/bin/node /opt/kalki/edge/scripts/map-snapshot-push.mjs --write
```

```ini
# /etc/systemd/system/kalki-map-snapshot.timer
[Unit]
Description=Run kalki map snapshot every 60s

[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=5s
Unit=kalki-map-snapshot.service

[Install]
WantedBy=timers.target
```

```bash
systemctl daemon-reload
systemctl enable --now kalki-map-snapshot.timer
systemctl list-timers kalki-map-snapshot.timer
journalctl -u kalki-map-snapshot.service -n 20
```

cron alternative:

```cron
* * * * * root . /etc/kalki/map-snapshot.env; /usr/bin/node /opt/kalki/edge/scripts/map-snapshot-push.mjs --write >> /var/log/kalki-map-snapshot.log 2>&1
```

Notes:

- The KV value is gzipped by default (`content_encoding: gzip` in metadata). A reader must gunzip (browser `DecompressionStream("gzip")` or `--no-gzip` for plain JSON).
- Value is capped well below the 25 MiB KV limit; the script fails loudly if that ever changes.
- One KV write per changed snapshot max; unchanged runs are read-only (one metadata list call). KV writes are batched by design - never write per dot.

## Capture pipeline contract

`POST /api/edge/capture` (JSON, ≤16 KiB):

```json
{ "form_id": "contact-main", "email": "a@b.co", "name": "Asha", "message": "hi",
  "consent": true, "turnstile_token": "..." }
```

- `form_id` `[a-z0-9][a-z0-9_-]{1,63}`, `email` or `phone` required, unknown fields dropped.
- Turnstile is verified server-side (`siteverify`) unless `TURNSTILE_BYPASS=true` (offline/dev only; ships `false`).
- One Queue message per accepted submission; no IP, user-agent or Turnstile token is carried.
- Responses: `202 {ok,id}` accepted, `400` invalid, `403` Turnstile/origin, `413` too large, `415` not JSON, `503` queue missing.

### Form UX contract (for the web clients)

Every state is defined - the form never has to guess or show a dead button:

| Status | UI behaviour |
| --- | --- |
| `202` | Success state (use the returned `id`), reset the form, keep it mobile-friendly (single column, large tap targets). |
| `400` | Inline errors per `fields[]` code (`email_invalid`, `message_too_long`, …); keep the user's input. |
| `403` | Show "please retry the bot check" and re-run Turnstile; never show the raw error. |
| `413` | Show "message too long" and keep the text. |
| `415`/`503` | Generic retry message; disable the submit button only while a request is in flight. |

Always disable the submit button during flight, re-enable it on every response, and poll no more than once for `202` - the id is the receipt.

Consumer (`queue/consumer.ts`) forwards to `VPS_INGEST_URL`:

```json
{ "v": 1, "messages": [ { "v": 1, "id": "...", "form_id": "...", "received_at": "...",
  "fields": { "email": "...", "consent": true } } ] }
```

`Authorization: Bearer $VPS_INGEST_TOKEN`. The VPS endpoint should be idempotent on `messages[].id` (Queues is at-least-once). `2xx` → forwarded; `408/425/429/5xx`/network → retry with exponential backoff (30s…30min); other `4xx` → `dead`. With `VPS_INGEST_URL` empty the consumer stages to D1 as `dry_run` and acks.

Retention (run periodically; `payload_json` holds PII):

```bash
npx wrangler d1 execute EDGE_DB --remote --command "DELETE FROM capture_staging WHERE status IN ('forwarded','dry_run','dead') AND received_at < datetime('now','-30 days');"
```

## Shortlink operations

```bash
# add
npx wrangler d1 execute EDGE_DB --remote --command "INSERT INTO shortlinks (code, target_url, note) VALUES ('launch', 'https://kalki-intelligence.in/launch', 'launch post');"
# list
npx wrangler d1 execute EDGE_DB --remote --command "SELECT code, target_url, clicks FROM shortlinks ORDER BY created_at DESC LIMIT 20;"
# retire (keeps history)
npx wrangler d1 execute EDGE_DB --remote --command "UPDATE shortlinks SET expires_at = datetime('now') WHERE code = 'launch';"
```

Codes are `[A-Za-z0-9_-]{4,32}`; redirects are `301` with `Cache-Control: no-store`, and only `http(s)` targets are honoured.

## Zero-overage checklist

- [x] `run_worker_first` scoped to `/api/edge/*` + `/go/*` (never `"/*"`)
- [x] Frontend served by Static Assets (unlimited), not worker responses
- [x] `head_sampling_rate: 0.1`
- [x] No Durable Objects, no SSE/WebSocket anywhere
- [x] KV writes batched: one key, at most once per 60s, skipped when hash unchanged
- [x] Queue consumer batches up to 100 messages, one HTTP forward per batch
- [x] R2 writes are for cold Parquet + audit PDFs only (batched by the archiver, not per event)
- [x] Workers AI hard-capped at 8000 neurons/day in the worker (`AI_DAILY_NEURON_CAP`, KV budget)
- [ ] Spend caps set: Workers $0.50, DO $0.10 (dashboard)
- [ ] Budget alerts at $5.25 / $6.00 (dashboard)
- [ ] `VPS_INGEST_URL` + token configured so the queue drains
- [ ] Snapshot systemd timer enabled on the VPS

## Security / PII notes

- No request bodies are ever logged; queue logs only ids, counts and statuses.
- Turnstile tokens are verified and discarded, never queued or logged.
- The queue message deliberately excludes IP and user-agent.
- `capture_staging.payload_json` contains PII: restrict D1 access and purge on the retention job.
- Secrets live in `wrangler secret` (Worker) and `/etc/kalki/map-snapshot.env` 0600 (VPS) - never in the repo.

