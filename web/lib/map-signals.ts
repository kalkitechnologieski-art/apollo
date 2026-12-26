/**
 * Pure logic for the live signal map: filter matching, the dual-layer cap that keeps the
 * DOM at ≤50 blinking markers while demoting the overflow into the WebGL history, and the
 * escaped popup builder. Everything here is unit-testable without a browser.
 */

import type { MapSignal } from '../types/api';

/** Blueprint §3.1: Layer B never exceeds 50 HTML markers. */
export const LIVE_MARKER_CAP = 50;
/** Layer A is WebGL, but memory is still finite: keep the last 500 demoted dots. */
export const LIVE_HISTORY_CAP = 500;

export type SignalTypeFilter = 'all' | 'comment' | 'review' | 'hiring';

export interface MapFilters {
  platform: string;
  signalType: SignalTypeFilter;
  minScore: number;
  strictBoth?: boolean;
}

export const DEFAULT_MAP_FILTERS: MapFilters = { platform: 'all', signalType: 'all', minScore: 0 };

export function sameFilters(a: MapFilters, b: MapFilters): boolean {
  return (
    a.platform === b.platform &&
    a.signalType === b.signalType &&
    a.minScore === b.minScore &&
    Boolean(a.strictBoth) === Boolean(b.strictBoth)
  );
}

export function matchesFilters(
  dot: Pick<MapSignal, 'platform' | 'signal_type' | 'score' | 'contact_tier'>,
  filters: MapFilters,
): boolean {
  if (filters.platform !== 'all' && dot.platform !== filters.platform) return false;
  if (filters.signalType !== 'all' && dot.signal_type !== filters.signalType) return false;
  if (filters.minScore > 0 && dot.score < filters.minScore) return false;
  if (filters.strictBoth && dot.contact_tier !== 'DUAL_GOLD') return false;
  return true;
}

/** A frame is only renderable if the fields the UI dereferences actually exist. */
export function isRenderableSignal(value: unknown): value is MapSignal {
  if (!value || typeof value !== 'object') return false;
  const dot = value as Partial<MapSignal>;
  return (
    typeof dot.signal_id === 'string' &&
    dot.signal_id.length > 0 &&
    typeof dot.signal_type === 'string' &&
    typeof dot.platform === 'string' &&
    typeof dot.score === 'number' &&
    Number.isFinite(dot.score)
  );
}

export interface LiveDotState {
  /** Newest first, capped at LIVE_MARKER_CAP; these get the blinking HTML markers. */
  markers: MapSignal[];
  /** Demoted dots that stay on the WebGL layer, newest first, bounded. */
  history: MapSignal[];
}

export const EMPTY_LIVE_STATE: LiveDotState = { markers: [], history: [] };

/**
 * Push one live dot through the dual-layer engine.
 * Newest wins, duplicates by signal_id collapse, marker overflow demotes to history
 * instead of vanishing (the old code dropped dot #51 entirely).
 */
export function pushLiveDot(
  state: LiveDotState,
  dot: MapSignal,
  markerCap = LIVE_MARKER_CAP,
  historyCap = LIVE_HISTORY_CAP,
): LiveDotState {
  if (!isRenderableSignal(dot)) return state;

  const markers: MapSignal[] = [];
  const overflow: MapSignal[] = [];
  const seen = new Set<string>();
  for (const candidate of [dot, ...state.markers]) {
    if (seen.has(candidate.signal_id)) continue;
    seen.add(candidate.signal_id);
    if (markers.length < markerCap) markers.push(candidate);
    else overflow.push(candidate);
  }

  const markerIds = new Set(markers.map((m) => m.signal_id));
  const history: MapSignal[] = [];
  const seenHistory = new Set<string>();
  for (const candidate of [...overflow, ...state.history]) {
    if (markerIds.has(candidate.signal_id) || seenHistory.has(candidate.signal_id)) continue;
    seenHistory.add(candidate.signal_id);
    history.push(candidate);
    if (history.length >= historyCap) break;
  }

  return { markers, history };
}

/* ---------------------------------------------------------------- popup HTML */

const HTML_ESCAPES: Readonly<Record<string, string>> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

/** Every interpolation that reaches popup HTML goes through this. */
export function escapeHtml(value: unknown): string {
  if (value === null || value === undefined) return '';
  return String(value).replace(/[&<>"']/g, (char) => HTML_ESCAPES[char] ?? char);
}

/** Only http(s) links are ever put in an href; javascript:, data: and friends are dropped. */
export function safeHttpUrl(value: unknown): string | null {
  if (typeof value !== 'string' || value.trim() === '') return null;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.toString() : null;
  } catch {
    return null;
  }
}

function clip(value: string, max: number): string {
  return value.length <= max ? value : `${value.slice(0, max - 1)}…`;
}

export interface PopupPositionInfo {
  approximate: boolean;
  label: string | null;
}

const SIGNAL_LABEL: Readonly<Record<string, string>> = {
  comment: 'Comment',
  review: 'Review pain',
  hiring: 'Hiring',
};

/**
 * The popup card as HTML for MapLibre's Popup. Every field is escaped, and URLs are
 * filtered to http(s) before they reach an attribute.
 */
export function signalPopupHtml(dot: MapSignal, position?: PopupPositionInfo): string {
  const title = dot.name || dot.company || 'Unnamed lead';
  const company = dot.company && dot.company !== title ? `<p class="kk-popup-meta">${escapeHtml(dot.company)}</p>` : '';
  const source = safeHttpUrl(dot.source_url);
  const leadHref = `/leads?open=${encodeURIComponent(dot.entity_id)}`;
  const typeLabel = dot.source_label || SIGNAL_LABEL[dot.signal_type] || dot.signal_type;
  const badgeHtml = dot.contact_badge
    ? `<span class="kk-popup-badge ${dot.contact_tier === 'DUAL_GOLD' ? 'kk-popup-badge--gold' : 'kk-popup-badge--teal'}">${escapeHtml(dot.contact_badge)}</span>`
    : '';
  const urgHtml = dot.urgency === 'HOT' ? '<span class="kk-popup-badge kk-popup-badge--hot">HOT</span>' : '';
  const cityLine = [dot.city, dot.state].filter(Boolean).join(', ');
  const location = position?.approximate
    ? `<p class="kk-popup-approx">Approximate · ${escapeHtml(position.label ?? 'city centre')}</p>`
    : cityLine || dot.pin_code
      ? `<p class="kk-popup-meta">${escapeHtml([cityLine, dot.pin_code ? `PIN ${dot.pin_code}` : ''].filter(Boolean).join(' · '))}</p>`
      : '';
  const scenarioLine = dot.scenario_label
    ? `<p class="kk-popup-scenario">${escapeHtml(dot.scenario_id ? `${dot.scenario_id} · ` : '')}${escapeHtml(dot.scenario_label)}</p>`
    : '';
  const signalText = dot.signal_text ? `<p class="kk-popup-text">${escapeHtml(clip(dot.signal_text, 180))}</p>` : '';
  const summary = dot.extracted_summary
    ? `<p class="kk-popup-summary">${escapeHtml(clip(dot.extracted_summary, 120))}</p>`
    : '';
  const job = dot.job_title
    ? `<p class="kk-popup-meta">${escapeHtml(dot.job_title)}${dot.salary_band ? ` · ${escapeHtml(dot.salary_band)}` : ''}</p>`
    : '';

  return [
    '<div class="kk-popup-card">',
    `<div class="kk-popup-badges">${badgeHtml}${urgHtml}</div>`,
    `<p class="kk-popup-kicker">${escapeHtml(typeLabel)} · score ${escapeHtml(dot.score)}</p>`,
    `<p class="kk-popup-title">${escapeHtml(title)}</p>`,
    company,
    location,
    scenarioLine,
    job,
    signalText,
    summary,
    '<p class="kk-popup-actions">',
    `<a class="kk-popup-link" href="${escapeHtml(leadHref)}">Open dossier</a>`,
    source ? `<a class="kk-popup-link" href="${escapeHtml(source)}" target="_blank" rel="noreferrer noopener">View source</a>` : '',
    '</p>',
    '</div>',
  ].join('');
}

/**
 * `captured_at` crosses the wire as an epoch number, but seconds and milliseconds are both
 * seen in the wild. Anything below 10^12 is seconds.
 */
export function toEpochMs(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === 'string') {
    const parsed = Date.parse(value);
    return Number.isNaN(parsed) ? null : parsed;
  }
  if (!Number.isFinite(value) || value <= 0) return null;
  return value < 1e12 ? value * 1000 : value;
}
