# ASTRADESK — Design System (Space Black, 2026)

Source: `astradesk-master-frontend-zernio-whatsapp-email-automation-blueprint.txt` (§02), mapped onto
the existing token names in `app/globals.css` so every component class keeps working.

## Colors (tokens in `globals.css` `@theme` + `:root`)

| Token (blueprint)      | Value                          | Console alias |
|------------------------|--------------------------------|---------------|
| `--space-void`         | `#02040A`                      | `obsidian-950` |
| `--space-nebula`       | `#060A16`                      | `obsidian-900` |
| `--space-orbital`      | `#0C1224`                      | `obsidian-850` / `obsidian-800` |
| `--rim-hairline`       | `rgba(255,255,255,0.07)`       | `.kk-hairline` |
| `--solar-gold`         | `#E5B84B`                      | `gold-500` / `gold-400` |
| `--solar-corona`       | `#F59E0B`                      | `gold-600` |
| `--vastu-teal`         | `#14B8A6`                      | `verdict-yes` |
| `--ion-blue`           | `#38BDF8`                      | `verdict-cool` |
| `--whatsapp-green`     | `#25D366`                      | `whatsapp` |
| `--email-violet`       | `#A78BFA`                      | `email` |
| `--nova-crimson`       | `#EF4444`                      | `verdict-no` |
| `--text-star`          | `#F8FAFC`                      | `parchment` |
| `--text-lunar`         | `#94A3B8`                      | `muted` |
| `--text-dust`          | `#475569`                      | `faint` |

Signal colour code: Astrology = gold, Vastu = teal, Tech/SaaS = ion blue, Review pain = crimson,
Hiring = teal→ion, WhatsApp rail = `#25D366`, email = violet.

## Typography

- Display / wordmark: **Space Grotesk** 600–700, `-0.03em` headings; brand mark uppercase `+0.18em`.
- Workspace UI: **Inter** — 13px controls, 12.5px dense rows, 16px minimum mobile body.
- Telemetry: **JetBrains Mono**, `font-variant-numeric: tabular-nums` on every live number/score.

## Surfaces, depth, texture

- Panels: `obsidian-850`, 1px `--rim-hairline` border, top sheen `--rim-specular`, radius 7px.
- Glass: `rgba(12,18,36,0.78)` + `backdrop-filter: blur(12px)` on drawers/sheets ONLY.
- Grain: single inline SVG `<feTurbulence>` overlay at `opacity: 0.028`, `pointer-events: none`.
- Gold accent beam on 90+ score cards: pure CSS `@property --beam-angle` conic gradient.

## Spacing & motion

- 4/8dp rhythm; touch targets ≥ 44px; motion 150–300ms, ease-out; `prefers-reduced-motion` disables ping/beam.
- Performance tiers via `html[data-perf]` (`cinema` / `balanced` / `lite`) — default balanced.

## Components (shipped in `web/`)

1. `OrbitalNavShell` — 48px top rail + sidebar icon rail + mobile drawer (`components/app-shell.tsx`).
2. `IndiaLiveRadarWidget` — MapLibre + OpenFreeMap dark + bharatmap, stripped basemap, WebGL dots + ≤50
   blinking CSS markers, faceted pills (`app/(console)/map/page.tsx`).
3. `DotInspectorPopover` — lead/signal card with actions (Open lead · View source · Re-enrich ·
   Copy contact · Mark rival · Suppress).
4. `SignalArrivalTicker` — live arrival stack under the map.
5. `KpiOdometerBento` / `EnrichmentHopVisualizer` / `ZernioWhatsAppStudio` / `EmailOutreachStudio` —
   next wave (need their backend routes; no mocked data is rendered before then).

## Accessibility (WCAG 2.1 AA)

- Text ≥ 4.5:1 on `obsidian-900` (gold 500 `#E5B84B` on `#060A16` ≈ 10:1; muted `#94A3B8` ≈ 7:1).
- Focus visible: 2px gold outline on every interactive element; skip link to `#kalki-main`.
- All icon-only controls carry `aria-label`; state chips have `aria-pressed` / `aria-current`.
- Reduced motion honoured globally (`@media (prefers-reduced-motion: reduce)`); map pings stop.
