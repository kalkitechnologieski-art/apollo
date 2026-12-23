# Cloudflare $5 Spend Guardrails & Next.js Deployment Notes

This document explains how `web/` reconciles ASTRADESK's **$5/month Cloudflare spend ceiling** with Next.js **same-origin `__Host-` cookie session proxying**.

## 1. Why `output: 'standalone'` is kept (NOT `output: 'export'`)

`web/next.config.ts` intentionally configures:

```ts
output: 'standalone'
```

It is **not** switched to `output: 'export'` because `web/app/api/v1/[[...path]]/route.ts` acts as a same-origin Node.js route handler forwarding `/api/v1/*` requests to `KALKI_API_PROXY_ORIGIN`.

- The FastAPI gateway issues session cookies with the `__Host-` prefix and `SameSite=Strict`.
- A static export (`output: 'export'`) cannot run Next.js route handlers. Calling the gateway cross-origin directly from the browser causes browsers to drop `__Host-` `SameSite=Strict` cookies on subsequent requests, breaking authentication.
- Deploying the standalone Next.js server behind Caddy/Cloudflare Tunnel (or behind a single lightweight origin) preserves same-origin proxying with **zero Workers compute cost for API/SSR traffic**.

> **Static Assets tradeoff**: If static assets are offloaded to Cloudflare Workers Static Assets / Pages in the future, `/api/v1/*` must still be routed to the same origin (Caddy/tunnel -> FastAPI) so `__Host-` cookies stay valid.

## 2. Zero Durable Objects for SSE

Live Signal Map updates (`GET /api/v1/stream/map`) and console events (`GET /api/v1/stream`) are served directly by **FastAPI + Redis Pub/Sub** (`api/app/routers/stream.py`) behind Caddy with `flush_interval -1`.

- **Do NOT** deploy Cloudflare Durable Objects for WebSockets or SSE fanout.
- All SSE connections terminate at the origin VPS (`kalki-caddy` -> `kalki-api`) over the existing Cloudflare Tunnel (`kalki-tunnel`).

## 3. $5 Monthly Spend Policy Commands

Keep Cloudflare Workers / Durable Objects strictly capped using the platform billing policy CLI aliases (run from an authenticated ops shell when reviewing Cloudflare usage):

```bash
# Inspect / enforce Workers request & compute cap ($5 ceiling)
astradesk-workers-cap

# Inspect / enforce Durable Objects cap (target: 0 active DO namespaces for SSE)
astradesk-do-cap
```

## 4. Verification Checklist

- [ ] `web/next.config.ts` retains `output: 'standalone'`.
- [ ] `web/app/api/v1/[[...path]]/route.ts` remains intact with `runtime = 'nodejs'` and `dynamic = 'force-dynamic'`.
- [ ] Live map SSE connects to same-origin `/api/v1/stream/map?strict_both=...` (no Durable Object URL).
- [ ] Live CSS blinking dots on the signal map are capped at `<= 50`.
