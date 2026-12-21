# KALKI OS

Apollo-grade OSINT + CRM for an agency that serves many industries from one build. Multi-tenant
MariaDB, a FastAPI control gateway, an ARQ worker, a four-tier collector waterfall and a Next.js
console — one tenant schema per client, one edge, one deploy.

First tenant: **Zealer**. Super admin: **KALKI INTELLIGENCE**.

The requirement is `KALKI_INTELLIGENCE_Apollo_Grade_OSINT_CRM_Fullstack_Blueprint_2026.docx`
(v3.0 FINAL). [CONTRACT.md](CONTRACT.md) is how parallel builds stay one system: where the two appear
to differ, the blueprint's *capability* wins and the contract's *name* wins.

## Layout

```
api/        FastAPI control gateway  (routers, schemas, core, tests)
worker/     ARQ consumer — durable jobs, tier budgets, enrichment arsenal
collectors/ tier0..tier3 waterfall, validate, provenance, archive
db/         MariaDB 11 DDL: control/ shared identity + tenancy, tenant/ applied per org,
            seed/ the Zealer + platform rows, provision/ org create/drop templates
compose/    docker-compose.yml, .env.example, Caddyfile (the only public listener)
infra/      one-time host prep: zram, oomd, sysctl, mariadb, firewall, canary
web/        Next.js console (App Router, React 19, TS)
scripts/    three verification gates + provision/verify-tenant
```

## Boot

```bash
cp compose/.env.example compose/.env      # fill it; blank secrets are generated, see the header
docker compose -f compose/docker-compose.yml --env-file compose/.env up -d
```

`compose/.env` is gitignored and never committed. Every `${VAR:?required}` fails at parse rather than
at 03:00 with a half-served origin — that is deliberate, so read the error instead of editing it away.

TLS needs no DNS provider: Caddy orders ACME **TLS-ALPN-01** over the published `:443`, so the only
outstanding precondition is that `KALKI_API_HOST` resolves to the box before the first boot.

## Verify

```bash
api/.venv/Scripts/python.exe scripts/verify-schema-drift.py      # SQL in code exists in the DDL
api/.venv/Scripts/python.exe scripts/verify-env-contract.py      # every interpolated var is declared
api/.venv/Scripts/python.exe scripts/verify-endpoint-coverage.py # CONTRACT §5 == mounted routes
cd api && .venv/Scripts/python.exe -m pytest app/tests -q
```

Each gate exits non-zero on a finding. A green build is not evidence; these are.

## The rules that shaped the code

- **Nothing leaves the stack without a human tap.** Every outbound lane — WhatsApp, cold email,
  publish, spend — stages a `taps` row and returns it for approval. No route sends. Caps are DDL
  `CHECK`s, not application hopes: 100 cold emails/day, WhatsApp per-tenant with hour/day/window and
  minimum-spacing bounds, one tap per exact body hash.
- **Consent and suppression are gates, not flags.** A contact with no granted consent record cannot
  be messaged, and `suppression_reason` blocks a send before any counter is read.
- **Tenancy is structural.** Every tenant statement carries `org_id` from the session, never from a
  body field; a foreign id is absent (404), not forbidden (403). PostgREST-facing roles cannot see PII.
- **Response shapes are frozen.** `app.schemas.common.ApiModel` is `frozen=True, extra="forbid"` —
  mutate a local, construct the model once.
- **No internal memory.** RAG is deleted by owner order. Agents call live tools and cite what came
  back, or say they don't know.

## Status

Built and gate-green: auth + sessions + TOTP, org lifecycle and impersonation, industry packs and
signal playbooks with reconcile-to-rules, competitor footprints and their time series, CRM field
definitions, leads/search/bulk-stage/export, taps, views, connect catalog, SSE stream, map.

Not yet built: the WhatsApp/email provider adapters behind the staged taps, list membership storage,
and the ops canary/splink/archive lanes. [CONTRACT.md](CONTRACT.md) §5 lists what is declared but
unmounted rather than hiding the gap.
