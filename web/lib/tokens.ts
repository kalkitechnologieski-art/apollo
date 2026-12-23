/**
 * JS-side mirror of the Tailwind v4 `@theme` block in app/globals.css.
 * Anything that paints outside the CSS cascade (MapLibre layers, SVG, canvas
 * meters) reads these so a token change is one edit. Keep both in step.
 */
export const palette = {
  obsidian950: '#02040A', // Void
  obsidian900: '#060A16', // Nebula
  obsidian850: '#0C1224', // Orbital
  obsidian800: '#111A33',
  obsidian700: '#172447',
  obsidian600: '#22345F',
  parchment: '#F8FAFC', // Text Star
  parchmentDim: '#DBE3F0',
  muted: '#94A3B8', // Text Lunar
  faint: '#475569', // Text Dust
  gold300: '#F6E3AE',
  gold400: '#EFCC73',
  gold500: '#E5B84B', // Solar Gold
  gold600: '#F59E0B', // Solar Corona
  goldDeep: '#9E7718',
  yes: '#14B8A6', // Vastu Teal
  warn: '#F59E0B', // Solar Corona
  no: '#EF4444', // Nova Crimson
  cool: '#38BDF8', // Ion Blue
  whatsapp: '#25D366', // WhatsApp Green
  email: '#A78BFA', // Email Violet
} as const;

export const spaceTokens = {
  void: palette.obsidian950,
  nebula: palette.obsidian900,
  orbital: palette.obsidian850,
  solarGold: palette.gold500,
  solarCorona: palette.gold600,
  vastuTeal: palette.yes,
  ionBlue: palette.cool,
  novaCrimson: palette.no,
  whatsappGreen: palette.whatsapp,
  emailViolet: palette.email,
  textStar: palette.parchment,
  textLunar: palette.muted,
  textDust: palette.faint,
} as const;

export type ContactTier = 'DUAL_GOLD' | 'SINGLE_READY' | 'HANDLE_ONLY';

export const contactTierMeta = {
  DUAL_GOLD: {
    label: '[DUAL GOLD]',
    color: palette.gold500,
    description: 'Verified email and WhatsApp-ready phone',
  },
  SINGLE_READY_WA: {
    label: '[WA OK]',
    color: palette.whatsapp,
    description: 'WhatsApp-ready phone verified',
  },
  SINGLE_READY_EMAIL: {
    label: '[EMAIL OK]',
    color: palette.email,
    description: 'Verified email ready',
  },
  HANDLE_ONLY: {
    label: 'HANDLE ONLY',
    color: palette.faint,
    description: 'No verified email or WhatsApp — silent on map',
  },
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
