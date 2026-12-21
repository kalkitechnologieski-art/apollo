/**
 * JS-side mirror of the Tailwind v4 `@theme` block in app/globals.css.
 * Anything that paints outside the CSS cascade (MapLibre layers, SVG, canvas
 * meters) reads these so a token change is one edit. Keep both in step.
 */
export const palette = {
  obsidian950: '#060C1C',
  obsidian900: '#0B132B',
  obsidian850: '#0E1834',
  obsidian800: '#121F42',
  obsidian700: '#1B2C56',
  obsidian600: '#26396A',
  parchment: '#E8EDF8',
  parchmentDim: '#C6D0E6',
  muted: '#96A3C4',
  faint: '#6E7C9E',
  gold300: '#E3CE8A',
  gold400: '#D9B84A',
  gold500: '#C9A227',
  gold600: '#A8851B',
  goldDeep: '#8A6F1B',
  yes: '#56B880',
  warn: '#D8A02B',
  no: '#E06A5A',
  cool: '#7FA6E8',
} as const;

/** `osint_provenance.source_tier` (CONTRACT §6) → accent and rank. Lower rank = stronger claim. */
export const sourceTiers = [
  {
    tier: 'official_gov',
    label: 'Official register',
    color: palette.gold500,
    rank: 0,
    note: 'Published by a government source',
  },
  {
    tier: 'platform_primary',
    label: 'Platform first-party',
    color: palette.cool,
    rank: 1,
    note: 'Read directly from the platform record',
  },
  {
    tier: 'cross_match',
    label: 'Cross-matched',
    color: palette.yes,
    rank: 2,
    note: 'Two independent sources agree',
  },
  {
    tier: 'inferred',
    label: 'Inferred',
    color: palette.muted,
    rank: 3,
    note: 'Model-derived; confirm before outreach',
  },
] as const;

export type SourceTier = (typeof sourceTiers)[number]['tier'];

export const tierMeta: Record<SourceTier, (typeof sourceTiers)[number]> = Object.fromEntries(
  sourceTiers.map((t) => [t.tier, t]),
) as Record<SourceTier, (typeof sourceTiers)[number]>;

export const stageLabels = {
  enrichment: ['Raw hit', 'Contactable', 'Firmographic', 'Enriched', 'Ready to work'],
  crm: ['New', 'Assigned', 'Contacted', 'Qualified', 'Won', 'Lost', 'Suppressed'],
} as const;

export const roleLabels = {
  platform_admin: 'KALKI platform admin',
  founder: 'Owner',
  operator: 'Operator',
  viewer: 'Viewer',
} as const;

export const radius = { xs: 3, sm: 5, md: 7, lg: 10, xl: 14 } as const;

export const density = {
  rowHeight: 40,
  overscan: 12,
  sidebarWidth: 236,
  drawerWidth: 560,
} as const;
