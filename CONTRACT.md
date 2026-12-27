# KALKI OS — build contract

Normative for every directory in `kalki-os/`. The blueprint
(`KALKI_INTELLIGENCE_Apollo_Grade_OSINT_CRM_Fullstack_Blueprint_2026.docx`, v3.0 FINAL, 20 Dec 2026) is
the requirement; this file is how four parallel builds stay one system. Where this file and the blueprint
appear to differ, the blueprint's *capability* wins and this file's *name* wins.

## 1. Layout

```
kalki-os/
  CONTRACT.md            this file
  api/                   FastAPI control gateway  (Python 3.12, uvicorn, mem cap 480m)
    app/main.py  routers/  core/  schemas/  db/  tests/
  worker/                ARQ consumer             (mem cap 260m)
    settings.py  jobs/  collectors/  gate/  enrich/  archive/
  db/                    MariaDB 11 DDL           (mem cap 260m)
    control/001-control.sql        identity + tenancy, shared
    control/002-connect-branding.sql  connector handshakes, per-tenant white-label, industry catalogue
    tenant/001-tenant.sql          blueprint's nine + KALKI additions, applied per org
    tenant/002-signals-industry.sql  industry packs, signal playbooks, competitor footprint, CRM fields
    tenant/003-whatsapp-outreach.sql  WA binding, template mirror, consent ledger, threads, receipts
    seed/001-platform-control.sql  KALKI INTELLIGENCE org + first client + plans + catalogue
    seed/002-zealer-tenant.sql     Zealer's pack, playbooks and field defs (config, never fake leads)
    provision/{create-org.sql.in, drop-org.sql.in, grants.sql.in}
    redis-keyspace.md
  compose/               docker-compose.yml, .env.example, Caddyfile
  infra/                 one-time host prep: zram, oomd, sshd, sysctl, firewall, canary design
  collectors/            Tier0/Tier1 python packages imported by worker
  web/                   Next.js 16 console (Vercel, Node 22, TS 5.8)
  scripts/               kalki-provision.mjs (installer), verify-*.mjs gates, deploy.sh
```

Python: 3.12, `fastapi`, `uvicorn[standard]`, `arq`, `redis`, `asyncmy` or `aiomysql`, `pydantic` v2,
`argon2-cffi`, `pyotp`, `cryptography`. No SQLAlchemy ORM in request paths — explicit SQL with bound
parameters, so the tenant boundary is readable in the source. Frontend: React 19, Tailwind v4,
shadcn/Radix, TanStack Table v8 + Virtual + Query v5, MapLibre GL, Lucide, RHF + Zod.

## 2. Tenancy (the part the blueprint does not specify)

MariaDB has no row-level security. Isolation is **structural**:

- **`kalki_control`** — one shared schema. Identity, orgs, memberships, invites, org requests, session
  denylist, rate limits, per-tenant encrypted credentials, plans, audit. No lead data ever.
- **`kalki_t_<slug>`** — one schema per tenant, `<slug>` = 8 lowercase alnum chars derived from the org
  uuid (`org8`). Holds the blueprint's 9 tables plus outreach/campaign tables. Every table still carries
  `org_id CHAR(36) NOT NULL` as the leading PK column, so a dump of one schema is still self-describing.
- **`kt_<slug>`** — one MariaDB user per tenant, granted `SELECT, INSERT, UPDATE, DELETE` on
  `kalki_t_<slug>.*` and **nothing else**, no `CREATE`, no global privileges. The request path opens the
  tenant connection as this user. A missed predicate then fails with `ER_TABLEACCESS_DENIED_PRIV` instead
  of leaking — that is the assertion `verify-tenant` makes.
- `kalki_api` — the control-plane user the gateway uses for `kalki_control` only.
- Provisioning is `create org row → create schema → apply tenant DDL → create user → grant → settings →
  plan`, idempotent and reversible by `drop-org`.
- Redis: every key is `k:<org8>:<...>`. Object store (any S3-compatible endpoint, or nothing):
  `org=<org8>/dt=<yyyy-mm>/…`. DuckDB: one file per org under
  `/var/lib/kalki/duck/<org8>.duckdb`.

A request never receives an org from a body field. Chain: session cookie → `kalki_control.users` →
`memberships` (must be `active`) → `X-Active-Org` header (or the switcher's selection) validated against
memberships → tenant handle. `platform_admin` is a role in `kalki_control`, not a bypass: to see a tenant
it opens an impersonation child session and goes through the same handle.

### 2.1 Who is on the platform (owner decision, 20 Dec 2026)

| Org | org8 source | Role of this org |
|---|---|---|
| **KALKI INTELLIGENCE** | `0f000000-…-0000000000a1` | the `is_platform_flag = 1` org. The super-admin seat lives here and nowhere else (`trg_memberships_platform_admin_*` enforces it). Serves every client; owns no leads of its own. |
| **Zealer** (zealer.co.in) | `0f000000-…-0000000000a2` | first client tenant. Astrology / therapy / wellness consultation marketplace, so its signals are supply-side. Verticals after it are added by copying a row out of `industry_catalogue`, not by shipping code. |

Seed ids are literal and permanent (see `db/seed/001-platform-control.sql`); emails and the founder invite
token are supplied at install time and are never committed. The platform admin row boots with
`pw_envelope = 'bootstrap$unset'` and `status = 'pending'`, so it cannot authenticate until the owner sets
a real credential and enrols TOTP through the first-login flow.

### 2.2 The provisioning sequence, and the two traps in it

`ensure(org_id, org8, name)` in `api/app/services/provisioner.py` renders `db/provision/*.sql.in` and runs
them on a privileged connection. Two things about that renderer are load-bearing and easy to break:

1. **A template must consume every value the caller supplies.** `render()` fails with 503 if a placeholder
   is unknown *or* if a supplied value goes unused. So the prose in those files is not decoration —
   deleting a comment that mentions `{{PLAN_ID}}` breaks provisioning for every future tenant.
2. **`{{ORG_NAME}}` must never appear inside a quoted literal in a template.** It is the one supplied value
   whose regex allows an apostrophe. The org row is inserted with bound parameters by
   `control_store.py::ORG_INSERT`; the templates do not need the name at all, and must not acquire it.

And one gap, to be closed before P1 is called done: **`ensure()` applies `create-org` + `grants` only, so
it creates an empty schema.** The tenant tables live in `db/tenant/00{1,2,3}-*.sql`, which carry the same
`{{SCHEMA}}` placeholder and are applied by `scripts/kalki-provision.mjs`. Until `ensure()` is taught to
apply them after the schema exists, an API-driven approval yields a tenant that signs in to nothing.

## 3. Identity, roles, sessions

| Role | Scope | Authority |
|---|---|---|
| `platform_admin` | control | approve org requests, impersonate, set plans, read audit of every org |
| `founder` | one org | everything in the org incl. credentials, members, taps |
| `operator` | one org | leads, signals, enrich, campaigns, taps to request only |
| `viewer` | one org | read-only |

- Password: Argon2id `m=65536, t=3, p=4`, stored as `argon2id$<b64salt>$<b64hash>`; verify accepts a
  legacy prefix and upgrades on successful login.
- Access token: JWT HS256, **15 min**, claims `sub`, `org8`, `role`, `jti`, `typ=access`.
- Refresh: JWT, 7 d, `typ=refresh`, `jti` recorded in `kalki_control.session_jtis`; **revocation is a
  denylist table**, written on logout, password change, role change and impersonation exit, and consulted
  on every request. A token is never trusted for longer than it can be revoked.
- Cookies: `__Host-kalki_at`, `__Host-kalki_rt`, `__Host-kalki_csrf`. `HttpOnly`, `Secure`,
  `SameSite=Strict`, `Path=/`, **no `Domain` attribute**. `app.<zone>` → `api.<zone>` is same-site by
  eTLD+1, so Strict survives the Vercel/VPS split.
- CSRF: double-submit — `X-Kalki-CSRF` header must equal the `__Host-kalki_csrf` cookie, required on every
  non-GET. `originOk` parses the Origin URL (scheme, host, port) against an allowlist; never a substring.
- MFA: TOTP mandatory for `founder` and `platform_admin`; single-use recovery codes, encrypted.
- Rate limits (durable, in `kalki_control.auth_rate_limits`): auth 10/min per IP, 5/15 min per account
  with progressive lockout to 60 min, 20/min per org for everything else. In-process L1 map on top.

## 4. HTTP contract

Base `https://api.<zone>/api/v1`. Errors are always
`{"error":{"code":"<snake>","message":"<human>","request_id":"<8 hex>"}}`. `401` for anything
identity-shaped, `403` for a resolved-but-unauthorised action, `404` for a foreign-tenant id (never 403 —
a tenant cannot learn the id exists), `409` for idempotency conflicts, `429` with `Retry-After`, `202` +
`{"job_id"}` for every async op. `X-Request-Id` is echoed and is the join key into `audit_log`.
Writes accept `Idempotency-Key`. `GET /api/v1/stream` is SSE (`text/event-stream`, `Retry: 3000`,
heartbeat comment every 15 s) with events `new_consumer`, `job_update`, `session_alert`, `tap_request`.

## 5. Endpoint inventory

Blueprint's 28, verbatim in path and verb:

```
POST   /auth/login            GET /auth/me              POST /auth/refresh        POST /auth/logout
GET    /leads/search          GET /leads/{id}           PATCH /leads/{id}         POST /leads/bulk-stage
POST   /leads/{id}/mark-competitor  GET /leads/export   POST /leads/verify
GET    /signals               POST /signals             DELETE /signals/{id}      POST /signals/poll-now
POST   /enrich/{id}           POST /enrich/bulk
GET    /competitors           POST /competitors         DELETE /competitors/{id}
GET    /lists                 POST /lists               GET /views                POST /views
POST   /sessions/verify       POST /sessions/novnc-start  POST /sessions/{id}/pause
POST   /crm/sync              POST /crm/reconcile       POST /webhooks/espocrm
GET    /stream
GET    /ops/health            POST /ops/canary-probe    POST /ops/splink-run
```

Tenancy and sign-in additions:

```
POST   /auth/request-access      POST /auth/verify-email     POST /auth/password-reset
POST   /auth/totp/enroll         POST /auth/totp/verify      GET  /auth/sessions   DELETE /auth/sessions/{jti}
GET    /orgs  POST /orgs/{id}/approve  POST /orgs/{id}/suspend   POST /orgs/{id}/impersonate  POST /orgs/{id}/abandon-impersonation   (platform_admin)
GET/PUT /org/settings  GET/PUT /org/brand  GET/POST /org/credentials  DELETE /org/credentials/{id}  GET /org/members  POST /org/invites
GET   /taps  POST /taps/{id}/approve  POST /taps/{id}/reject        (the Tap Law surface)
POST  /leads/{id}/suppress     (blacklist and restore: the `suppression_reason` the outreach gate reads)
GET   /map/india  (PIN geocoder + live counts)   GET /map/signals   GET /stream/map (live signal-dot SSE)
GET    /map/aggregate
```

Industry and connector surface (the parts that make "many industries, one build" true):

```
GET/POST/PATCH /org/packs            GET /org/packs/{code}/playbooks
PATCH /org/playbooks/{id}            POST /org/playbooks/reconcile    (rewrites signal_rules)
POST   /org/playbooks                (a playbook is the pack x platform x signal_kind row reconcile reads)
GET/POST /footprints                 PATCH /footprints/{id}  DELETE /footprints/{id}
GET /footprints/{id}/metrics     (time series for the chart)
GET/PUT /org/fields                  (CRM column definitions, per tenant)
GET  /connect                        POST /connect/{capability}/start
POST /connect/callback  GET /connect/callback   DELETE /connect/{capability}     (revoke)
GET/POST/DELETE /whatsapp/binding  GET /whatsapp/templates
POST /outreach/preview               POST /outreach/send               (stages a tap, never sends)
GET  /inbox  PATCH /inbox/{id}       GET/POST /inbox/{id}/messages     (thread feed; replies stage a tap)
```

Rules for that surface: `POST /connect/{capability}/start` returns a URL and stores nothing secret
(`authorize_url` when a connector adapter is configured, e.g. the hosted white-label WhatsApp
onboarding); the callback — `POST` for a pasted secret, `GET` for the hosted onboarding redirect,
which verifies the account against the provider before sealing — is the only writer of
`org_credentials`; `/outreach/preview` is what a tap is granted
against, and `/outreach/send` answers `202` with the `tap_id` — it does not send. `PATCH
/org/playbooks/{id}` changes collection, never history: no playbook edit rewrites an existing
`osint_signals` row.

Implementation additions the blueprint's list does not name, each because a rule elsewhere in this
document needs an endpoint to be honest. `scripts/verify-endpoint-coverage.py` fails if a route is
mounted that is not in one of the four blocks above or here:

```
GET    /jobs/{job_id}                  the 202 answer's status_url target (CONTRACT §4)
GET    /crm/status  GET /crm/changes   what the console renders instead of polling EspoCRM per row
POST   /taps                           stages a tap; approve/reject below only answer a staged one
POST   /taps/{id}/consume            the worker's single-use claim, which is where the spend happens
POST   /auth/password                 password change from inside a session (reset is the anonymous lane)
GET    /sessions/browser              the noVNC url for a live capture session, for the operator screen
GET    /orgs/requests                 the self-serve sign-up queue; §5 names the approval but nothing read
                                      the thing being approved, so a request could never be answered
GET    /signals/feed                 the collected-signal feed; §5 has the rule list but no read of the rows
GET    /org/invites                  the invite list behind the console's People tab; §5 names only the POST
GET    /enrich/jobs                  the console's enrichment queue; §5 has the two POSTs but no read
GET    /ops/counters                 the console's daily funnel; /ops/health reports state, not counts
GET    /ops/demand-analytics
GET    /ops/notifications            POST /ops/notifications/read
POST   /ops/notifications/ai-status  (instant AI status, number-guarded)
GET    /plans                        the plan catalogue the admin console offers on approval
```

## 6. Data inventory

`kalki_control`: `orgs`, `org_requests`, `users`, `memberships`, `invites`, `plans`,
`session_jtis` (denylist), `auth_rate_limits`, `org_credentials`, `organization_settings`, `audit_log`,
plus 002: `connect_flows` (white-label connector handshakes, single-use), `org_branding` (per-tenant
white-label), `industry_catalogue` (the verticals we ship packs for).

`kalki_migrations` (`name`, `checksum CHAR(64)`, `applied_at`, `actor`, `detail`) is not in the blueprint
and is not optional. It is created by the runner (`scripts/kalki-provision.mjs:113`), not by a DDL file,
because the runner is the only thing that can be trusted to keep its own bookkeeping. It exists because
`db/control/001-control.sql:74` is a single `DROP TABLE IF EXISTS audit_log, org_credentials,
organization_settings, session_jtis, invites, memberships, plans, org_requests, orgs, users;` written on
the assumption that it is rebuilding an empty database. Without a ledger there is no way to distinguish
"this schema has never been built" from "this schema was rebuilt under us at 03:00", and a re-run is
exactly what a green `docker compose up` looks like from the outside. The checksum is of the rendered SQL,
so an edited-and-rerun migration refuses instead of dropping a client's rows.

`kalki_t_<org8>` — the blueprint's nine, columns per ch.04, `ENGINE=InnoDB ROW_FORMAT=COMPRESSED
KEY_BLOCK_SIZE=8`: `osint_entities` (golden consumer: `entity_role consumer|competitor|bot|suppressed`,
`consumer_score`, `enrichment_stage 0-4`, `crm_stage`, `espo_lead_id`, `lat`, `lng`, `pin_code`, FULLTEXT
on name/notes; 002 adds `pack_id`, `owner_user_id`, `custom_fields JSON`), `osint_identifiers`
(`uq id_type+platform+id_value`), `osint_signals` (`uq platform+entity+source_url`, 002 adds
`target_id`), `osint_provenance` (`source_tier official_gov|platform_primary|cross_match|inferred`,
`confidence 0-100`), `signal_rules`, `competitor_watchlist`, `browser_sessions`
(AES-256-GCM sticky proxy, never plaintext), `enrichment_jobs` (`status queued|running|done|failed|
sniped_oom`, `ram_peak_mb`), `lists_views_suppression`. Plus KALKI additions: `campaigns`, `taps`,
`message_log`, `daily_counters`, `outbox`, `crm_mirror`.

002 (industry layer, because one build serves many verticals):
- `industry_packs` — the tenant's vertical: `icp_json`, `weights_json` (per-signal-kind score weights the
  consumer gate reads), `lexicon_json` (vocabulary that makes a match mean something in *this* industry).
- `signal_playbooks` — the switchboard: `(pack, platform, signal_kind)` → enabled, `tier_policy`,
  `poll_interval_minutes`, `weight`, `daily_entity_cap`, `yield_7d`, `review_state`. The operator edits
  these; the worker reconciles `signal_rules` from them (`playbook.rule_id` is the proof it did).
- `footprint_targets` — a rival's or the client's own **account** on a platform (not a person): handle,
  `handle_hash` (unique, because a utf8mb4 varchar index hits the 767-byte cliff), `capture_tier`,
  `watch_state`, `next_capture_at`, failure backoff. Same rival on three platforms = three targets.
- `footprint_metrics` — the time series per target (`metric`, `value_num`/`value_str`, `bucket_at`,
  `source_tier`, `confidence`). This is what a competitor price drop, follower curve or review surge
  actually *is*, and it is the only honest way to say "we could not read this since Tuesday".
- `entity_field_defs` — the CRM's columns are data: `code`, `value_type`, `options_json`, `section`,
  `required_for_stage`, `searchable`, `position`. Values live in `osint_entities.custom_fields` (one read
  per grid row), and anything a client filters on at scale gets a real column later.

003 (WhatsApp outreach over the white-label connector lane):
- `wa_bindings` — which business number sends, its `limit_tier`, `quality_rating`, `webhook_state`;
  **no token in a tenant schema**, only `credential_ref` into `kalki_control.org_credentials`.
  One live binding per org (`live_slot` generated unique).
- `wa_template_mirror` — approved templates mirrored, with `variable_count`, `body_hash` and
  `rejection_reason`. The hash is what a tap is bound to.
- `contact_consents` — opt-in ledger per `(entity, channel)` with `source`, `proof_text`/`proof_hash`,
  the address the consent was *captured against*, and withdrawal time. A boolean on the entity is not
  defensible in front of a platform reviewer; this is.
- `conversations` — the inbox: `status`, `unread_count` (denormalised, maintained by triggers),
  `assigned_to`, `window_expires_at` (the 24-hour service window, stored as an instant so no client
  computes it in its own timezone).
- `message_events` — sent/delivered/read/received/failed/opt_out receipts, deduped by
  `(provider_message_id, event_type, occurred_at)` so a retried webhook cannot double the counters.
- `message_log` gains `conversation_id`, `direction`, `binding_id`, `template_name`, `body_hash`,
  `tapped_by`, `tap_body_hash`.

## 7. Resource law (blueprint-exact)

| service | mem_limit | cpus |
|---|---|---|
| mariadb | 260m | 1.0 |
| espocrm | 450m | 1.0 |
| redis | 96m | 0.5 |
| kalki-api | 480m | 1.5 |
| kalki-worker | 260m | 1.0 |
| freellmapi | 80m | 0.5 |
| searxng | 96m | 0.5 |
| sablier | 48m | 0.25 |
| presenton / novnc-login | 0 (scale-to-zero via Sablier) | — |
| Tier2 browser scope | `MemoryMax=1100M` on `systemd-run --scope` | 1.0 |

Public listeners: Caddy `:443` only. Everything else binds `127.0.0.1`. `oomd` guards the host and
`sshd.service` + `lead-engine` carry `ManagedOOMPreference=avoid`; `earlyoom` is removed, not doubled.
No service may be added without ≥1,100 MB measured free after it, or an explicit owner command.

## 8. Non-negotiables

1. **Nothing sends, publishes or spends without an owner tap.** A send is a two-step
   stage → capability → execute: `POST /taps` stages the exact body, the capability is HMAC'd, 60 s,
   single-use, bound to `id+method+path+action+sha256(body)`, and only the tap route consumes it. Ported
   from `siddhi-ai/api/lib/owner-auth.cjs:201-219`.
2. Cold email ≤ 100/day. WhatsApp per-org default 10/day, ≤2/hour, ≥30 min spacing, 09:00-23:00 IST.
   Caps live in `organization_settings`, enforced in `kalki_control`-adjacent `daily_counters`, and the
   enforcement is tested, not assumed.
3. **Neutral naming.** No provider name in code, UI, logs or error strings; provider errors pass through a
   neutraliser. The lane is `official`. **Owner decision 20 Dec 2026:** WhatsApp runs over the white-label
   connector lane, and the connector platform's product name is therefore permitted in exactly three places
   — the adapter module that speaks its API, the env var that selects it, and this file. Everywhere else,
   including `connect_flows.capability`, table names, routes and every UI string, the word is `official`.
4. Secrets: never logged, never in an error body, never in a fixture. `org_credentials` is AES-256-GCM
   with AAD bound to `org_id|provider|version` (pattern from `siddhi-ai/api/lib/mail.cjs`).
5. `lead-engine` and `astro-app` are untouched until cut-over. New stack is isolated at `/opt/kalki`.
6. No synthetic tenant data in a production schema; cross-tenant proofs run against a throwaway staging
   database. **Seeds carry configuration, never a seeded competitor:** `002-zealer-tenant.sql` ships packs,
   playbooks and field defs and stops there. A rival that appears as a row in a git-tracked file is
   indistinguishable from a real one six months later, and the client enters their own in the console.
7. **Industry is data, not a branch.** A new vertical is a row in `industry_catalogue` plus a copied pack.
   `if org == 'zealer'` in application code is a defect, and so is any collector that hardcodes a
   signal kind the playbooks could have supplied.
8. **Realtime is a budget, not a feature.** One query per grid page (custom fields ride on the entity row,
   not an EAV join), virtualise above ~200 rows, and an inbound receipt must reach the browser in under a
   second from the webhook. Front-end timer-polling of a count is a defect; `GET /stream` carries it.
9. Connecting is an authorisation the owner performs in a browser. Nothing about a connect, a preview, a
   reconcile or a playbook edit publishes, sends or spends.
10. **A name appears in compose only if a consumer in that container reads it.** `scripts/verify-env-contract.py`
    is the gate, and it checks both directions: a key a container sets that nothing in that image reads, and a
    name code reads that compose never sets. The DSN-style names this project grew up with (`KALKI_CONTROL_DSN`,
    `KALKI_MASTER_KEY`, `KALKI_TENANT_DSN_TEMPLATE`) were the first harvest — the worker was configured in a
    vocabulary its own code did not speak, so `KALKI_MARIADB_HOST` fell through to `127.0.0.1`, which inside a
    container is the container. An env key nothing reads is invisible; a plausible wrong default is worse.
    Least privilege applies to the same list: the worker is handed no envelope key, because credential
    decryption is injected and the api owns the key schedule (`worker/tenancy.py`).
11. **Worker liveness is the age of a key, not the presence of one.** `k:tenancy:worker:tick` is written every
    scheduler pass and carries no TTL, deliberately: redis runs `volatile-lru` in 96 MB, so a TTL'd heartbeat is
    evictable under memory pressure, and the probe then restarts a worker that is alive mid-burst — which puts
    two browsers on one real platform account. `/health` treats the beat as stale past 300 s against a 90 s tick.
12. **An option token is an option only because a call site declared it.** `collectors/memory.py::TOOL_FLAGS` pairs each
    allowlisted tool with the option names our own tiers pass it, and `collectors/validate.py::argv` treats an argv element as an
    option only if that tool's set names it, plus the literal `--`. Both directions of this were wrong before it was written:
    refusing every leading dash made `--url` an `UnsafeInput`, so no Tier0–3 job could build an argv at all, and accepting every
    leading dash lets a scraped string choose an option — `--no-sandbox` is a perfectly well-formed long flag. Shape is not
    authority. Adding an option at a call site is a one-line edit in the same file as the executable allowlist, and forgetting it
    fails closed at build time rather than at 3 a.m.
