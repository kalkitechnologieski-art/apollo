# Frontend Rules — ASTRADESK Space Black (`web/`)

Apply these rules to all changes inside `web/`.

---

## 1. Space Black Design Tokens (Canonical)

Unify all tokens in `web/lib/tokens.ts` and `web/app/globals.css`. Do **not** introduce legacy Obsidian Navy values (`#0B132B`, `#060C1C`, `#C9A227`, `#1B7A78`).

| Token | Hex / Value | Usage |
|---|---|---|
| `--space-void` | `#02040A` | Root canvas, Orbital Dawn intro, map void |
| `--space-nebula` | `#060A16` | Primary workspace shell, sidebar, table body |
| `--space-orbital` | `#0C1224` | Elevated cards, modals, accordions, popovers |
| `--space-glass` | `rgba(12, 18, 36, 0.78)` | Overlays/drawers only (`backdrop-filter: blur(12px)`) |
| `--rim-hairline` | `rgba(255, 255, 255, 0.07)` | 1px machined borders |
| `--solar-gold` | `#E5B84B` | Primary CTAs, Astrology signals, `DUAL_GOLD` dots, 90+ score beam |
| `--vastu-teal` | `#14B8A6` | Vastu signals, verified phone/email, healthy status LED |
| `--ion-blue` | `#38BDF8` | Tech/SaaS/Hiring signals, OSINT hop pulse |
| `--nova-crimson` | `#EF4444` | 1–3★ review pain, expired session cookie, Kill Rival |
| `--whatsapp-green` | `#25D366` | Zernio WhatsApp active rail, `[WA OK]` badge, WA Flow launcher |
| `--email-violet` | `#A78BFA` | Email sequences, `[EMAIL OK]` badge, warm SMTP active |
| `--text-star` | `#F8FAFC` | Primary text |
| `--text-lunar` | `#94A3B8` | Secondary labels & metadata |
| `--text-dust` | `#475569` | Muted placeholders & hairlines |

---

## 2. Typography Triad

Loaded in `web/app/layout.tsx`:

- **Display / Wordmark**: `Space Grotesk` (600–700, tight `-0.03em` headings; `+0.18em` uppercase on `ASTRADESK` brand mark).
- **Workspace UI**: `Inter` (12.5px dense table rows, 13px controls).
- **Telemetry / Data / Counters / Coordinates**: `JetBrains Mono` with **`font-variant-numeric: tabular-nums`** on all numbers, scores, timestamps, phone numbers, and KPI counters.

---

## 3. Hardware-Adaptive Performance Tiers

Respect `html[data-perf="CINEMA" | "BALANCED" | "LITE"]`:

- **`CINEMA`** (≥8 cores): Full Orbital Dawn intro, radar sweep animation, cursor spotlight borders, glass drawers, up to **50** CSS blinking map dots.
- **`BALANCED`** (default for 4-core / 6–8 GB laptops): Reduced DPR (`1.25`), solid opaque table rows (blur on drawers/overlays only), up to **30** blinking map dots.
- **`LITE`** (`prefers-reduced-motion` / low battery): 100ms fades, zero radar rotation, zero backdrop blur, pure WebGL circle dots only.

Never apply `backdrop-filter: blur(...)` to dense table rows or map markers.

---

## 4. MapLibre GL + `bharatmap` Stripped Mode

For `web/app/(console)/map/page.tsx` and map widgets:

- **Basemap**: MapLibre GL + OpenFreeMap Dark + `bharatmap` (Survey of India borders for J&K, Ladakh, Arunachal Pradesh).
- **Stripped Mode**: On style load, remove roads, buildings, transit, POIs, and landuse layers. Keep **only**: `background`, `water`, `boundary` (national + state borders), and `place` (cities, towns, suburbs, area labels).
- **Dual-Layer Dot Engine**:
  - **Layer A (WebGL GeoJSON `circle`)**: historical/bulk signal points rendered in a single GPU draw call.
  - **Layer B (HTML/CSS blinking markers)**: **hard-capped at `<= 50`** active pulsing dots (`LIVE_CAP = 50`). When dot #51 arrives, demote the oldest dot into Layer A.
- **Anti-Stacking Jitter**: Use backend-computed deterministic SHA-256 micro-offset (`±0.008°`, ~0.9 km) or exact PIN/area coordinates; preserve optional cluster toggle.

---

## 5. Contactable-Only Map Gate UI & Click-Dot Outreach Launchers

- **Header Filter Toggle**: Provide `[Strict: Email + WA Both]` wired to `?strict_both=true` on both `GET /api/v1/map/signals` and `GET /api/v1/stream/map`.
- **Visual Tier Encoding** (never render `HANDLE_ONLY` as a blinking dot):
  - **`DUAL_GOLD`** (`email_ready && wa_ready`): **double-ring solar-gold (`#E5B84B`) pulsing dot**, badge `[DUAL GOLD]`.
  - **`SINGLE_READY`** (`email_ready || wa_ready`): **single-ring pulsing dot**, labeled `[WA OK]` (`#25D366`) or `[EMAIL OK]` (`#A78BFA`).
  - **`HANDLE_ONLY`**: **silent** — excluded from blinking markers and default snapshot.
- **Click-Dot Direct Outreach Launchers**: Clicking any dot opens the inspector popover with direct action buttons:
  - `Send Zernio WA Template` (enabled/highlighted when `wa_ready` is true)
  - `Enroll Email Sequence` (enabled/highlighted when `email_ready` is true)
  - Keep existing dossier/source/re-enrich links intact.

---

## 6. Cloudflare $5 Guardrail & Next.js Config (`web/next.config.ts`)

- **`output: 'standalone'` is intentional and MUST be preserved** in `web/next.config.ts`:
  - The gateway (`api/`) sets `__Host-` prefixed, `SameSite=Strict` cookies.
  - `web/app/api/v1/[[...path]]/route.ts` proxies API traffic same-origin so browsers keep those cookies. Switching blindly to `output: 'export'` breaks that route handler and session auth.
- **SSE stays on the VPS**: Connect `EventSource` to `/api/v1/stream/map` (proxied to `kalki-api` via Caddy with `flush_interval -1`). **Never** introduce Cloudflare Durable Objects for SSE or WebSockets.
- **Cost discipline**: Keep static assets cacheable, avoid unnecessary SSR polling loops, and respect the Cloudflare $5/mo spend guardrails (no unbounded Workers/DO fan-out).
