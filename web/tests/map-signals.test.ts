import { describe, expect, it } from 'vitest';
import {
  EMPTY_LIVE_STATE,
  LIVE_HISTORY_CAP,
  LIVE_MARKER_CAP,
  escapeHtml,
  isRenderableSignal,
  matchesFilters,
  pushLiveDot,
  safeHttpUrl,
  signalPopupHtml,
  toEpochMs,
  type MapFilters,
} from '../lib/map-signals';
import type { MapSignal } from '../types/api';

function dot(overrides: Partial<MapSignal> & { signal_id: string }): MapSignal {
  return {
    entity_id: 'ent-1',
    signal_type: 'comment',
    platform: 'instagram',
    signal_kind: 'comment',
    name: 'Rohit Sharma',
    company: null,
    phone: null,
    email: null,
    pin_code: '452010',
    lat: 22.75,
    lng: 75.89,
    score: 96,
    entity_role: 'consumer',
    crm_stage: null,
    espo_lead_id: null,
    signal_text: 'Need a WhatsApp bot for my clinic',
    extracted_summary: 'Tech buyer',
    source_url: 'https://instagram.com/p/abc',
    captured_at: 1_766_000_000,
    rating_stars: null,
    job_title: null,
    salary_band: null,
    ...overrides,
  };
}

const FILTERS: MapFilters = { platform: 'instagram', signalType: 'comment', minScore: 60 };

describe('filter matching', () => {
  it('accepts a dot that satisfies platform, type and score', () => {
    expect(matchesFilters(dot({ signal_id: 'a' }), FILTERS)).toBe(true);
  });
  it('rejects on platform, signal type or score independently', () => {
    expect(matchesFilters(dot({ signal_id: 'a', platform: 'x' }), FILTERS)).toBe(false);
    expect(matchesFilters(dot({ signal_id: 'a', signal_type: 'review' }), FILTERS)).toBe(false);
    expect(matchesFilters(dot({ signal_id: 'a', score: 10 }), FILTERS)).toBe(false);
  });
  it('treats all/0 as no constraint', () => {
    const open: MapFilters = { platform: 'all', signalType: 'all', minScore: 0 };
    expect(matchesFilters(dot({ signal_id: 'a', platform: 'x', signal_type: 'hiring', score: 1 }), open)).toBe(true);
  });
});

describe('dual-layer cap', () => {
  it('keeps at most 50 HTML markers and demotes the overflow into history', () => {
    let state = EMPTY_LIVE_STATE;
    for (let i = 0; i < 55; i += 1) state = pushLiveDot(state, dot({ signal_id: `s-${i}`, score: i }));
    expect(state.markers).toHaveLength(LIVE_MARKER_CAP);
    expect(state.history).toHaveLength(5);
    expect(state.markers[0]?.signal_id).toBe('s-54');
    // The dot pushed out is the oldest marker, kept on the WebGL layer instead of vanishing.
    expect(state.history[0]?.signal_id).toBe('s-4');
  });

  it('dedupes by signal id and moves the newest copy to the front', () => {
    let state = pushLiveDot(EMPTY_LIVE_STATE, dot({ signal_id: 'a', score: 10 }));
    state = pushLiveDot(state, dot({ signal_id: 'b', score: 20 }));
    state = pushLiveDot(state, dot({ signal_id: 'a', score: 99 }));
    expect(state.markers.map((marker) => marker.signal_id)).toEqual(['a', 'b']);
    expect(state.markers[0]?.score).toBe(99);
  });

  it('bounds the history buffer', () => {
    let state = EMPTY_LIVE_STATE;
    for (let i = 0; i < LIVE_MARKER_CAP + LIVE_HISTORY_CAP + 40; i += 1) state = pushLiveDot(state, dot({ signal_id: `s-${i}` }));
    expect(state.markers).toHaveLength(LIVE_MARKER_CAP);
    expect(state.history).toHaveLength(LIVE_HISTORY_CAP);
  });

  it('ignores malformed frames instead of rendering them', () => {
    expect(isRenderableSignal(null)).toBe(false);
    expect(isRenderableSignal({})).toBe(false);
    expect(isRenderableSignal({ signal_id: '' })).toBe(false);
    expect(isRenderableSignal({ signal_id: 'x', platform: 'x', signal_type: 'comment', score: Number.NaN })).toBe(false);
    expect(pushLiveDot(EMPTY_LIVE_STATE, { signal_id: '' } as MapSignal)).toBe(EMPTY_LIVE_STATE);
  });
});

describe('popup escaping (XSS)', () => {
  it('escapes every HTML metacharacter', () => {
    expect(escapeHtml(`<img src=x onerror="alert('1')">&`)).toBe(
      '&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt;&amp;',
    );
  });

  it('never lets lead text become markup', () => {
    const evil = dot({
      signal_id: 'evil',
      name: '<script>alert(1)</script>',
      signal_text: '<img src=x onerror=alert(1)>',
      extracted_summary: '</p><svg onload=alert(1)>',
      source_url: 'javascript:alert(1)',
      entity_id: 'ent"><script>',
    });
    const html = signalPopupHtml(evil, { approximate: true, label: '<b>Indore</b>' });
    expect(html).not.toContain('<script>');
    expect(html).not.toContain('<img');
    expect(html).not.toContain('<svg');
    expect(html).not.toContain('javascript:');
    expect(html).toContain('&lt;script&gt;');
    expect(html).toContain('&lt;img');
    expect(html).toContain('&lt;b&gt;Indore&lt;/b&gt;');
  });

  it('encodes the entity id in the lead link and drops unsafe source URLs', () => {
    const html = signalPopupHtml(dot({ signal_id: 'a', entity_id: 'ent"><script>', source_url: 'javascript:alert(1)' }));
    expect(html).toContain('/leads?open=ent%22%3E%3Cscript%3E');
    expect(html).not.toContain('View source');
  });

  it('only allows http(s) URLs', () => {
    expect(safeHttpUrl('https://instagram.com/p/abc')).toBe('https://instagram.com/p/abc');
    expect(safeHttpUrl('http://example.com')).toBe('http://example.com/');
    expect(safeHttpUrl('javascript:alert(1)')).toBeNull();
    expect(safeHttpUrl('data:text/html,<script>')).toBeNull();
    expect(safeHttpUrl('/relative')).toBeNull();
    expect(safeHttpUrl(null)).toBeNull();
  });

  it('renders a normal popup with a source link', () => {
    const html = signalPopupHtml(
      dot({
        signal_id: 'a',
        contact_tier: 'DUAL_GOLD',
        contact_badge: 'DUAL GOLD',
        urgency: 'HOT',
        source_label: 'YouTube Buyer Comment',
        city: 'Indore',
        state: 'MP',
        scenario_id: 'AST-01',
        scenario_label: 'Active kundli consultation ask',
      }),
    );
    expect(html).toContain('Rohit Sharma');
    expect(html).toContain('https://instagram.com/p/abc');
    expect(html).toContain('Open dossier');
    expect(html).toContain('DUAL GOLD');
    expect(html).toContain('HOT');
    expect(html).toContain('AST-01');
    expect(html).toContain('Indore, MP');
  });
});

describe('captured_at normalisation', () => {
  it('treats values below 10^12 as epoch seconds', () => {
    expect(toEpochMs(1_766_000_000)).toBe(1_766_000_000_000);
  });
  it('passes milliseconds through and parses ISO strings', () => {
    expect(toEpochMs(1_766_000_000_000)).toBe(1_766_000_000_000);
    expect(toEpochMs('2026-12-21T21:35:10+05:30')).toBe(Date.parse('2026-12-21T21:35:10+05:30'));
  });
  it('returns null for junk', () => {
    expect(toEpochMs(null)).toBeNull();
    expect(toEpochMs(undefined)).toBeNull();
    expect(toEpochMs(0)).toBeNull();
    expect(toEpochMs(Number.NaN)).toBeNull();
    expect(toEpochMs('not a date')).toBeNull();
  });
});
