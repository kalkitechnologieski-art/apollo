'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import maplibregl from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import { Ban, Copy, Crosshair, ExternalLink, Mail, MessageCircle, RefreshCcw, ShieldCheck, Swords, X } from 'lucide-react';
import { clsx } from 'clsx';
import type { ContactTier, Lead, MapSignal } from '../../../types/api';
import { API_BASE, ApiError, api } from '../../../lib/api';
import { ago, num } from '../../../lib/format';
import { palette } from '../../../lib/tokens';
import { pushToast } from '../../../lib/toast';
import { PageHeader } from '../../../components/page-header';
import { Button } from '../../../components/ui/button';

const STYLE_URL = process.env.NEXT_PUBLIC_KALKI_MAP_STYLE || 'https://tiles.openfreemap.org/styles/dark';
const BORDER_URL =
  process.env.NEXT_PUBLIC_KALKI_BHARATMAP_URL ||
  'https://raw.githubusercontent.com/iam-sarbesrat/bharatmap-data/main/latest.geojson';
const INDIA_CENTER: [number, number] = [78.9, 22.6];
const INDIA_BOUNDS: [[number, number], [number, number]] = [[67.4, 6.2], [98.5, 38.0]];
const LIVE_CAP = 50;

const PLATFORMS: { key: string; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'instagram', label: 'Instagram' },
  { key: 'facebook', label: 'Facebook' },
  { key: 'x', label: 'X' },
  { key: 'reddit', label: 'Reddit' },
  { key: 'quora', label: 'Quora' },
  { key: 'telegram', label: 'Telegram' },
  { key: 'youtube', label: 'YouTube' },
  { key: 'gbp', label: 'Google Reviews' },
  { key: 'trustpilot', label: 'Trustpilot' },
  { key: 'naukri', label: 'Naukri' },
  { key: 'indeed', label: 'Indeed' },
  { key: 'linkedin', label: 'LinkedIn' },
  { key: 'glassdoor', label: 'Glassdoor' },
  { key: 'greenhouse', label: 'Greenhouse' },
  { key: 'lever', label: 'Lever' },
  { key: 'ashby', label: 'Ashby' },
];
const TYPES: { key: 'all' | 'comment' | 'review' | 'hiring'; label: string }[] = [
  { key: 'all', label: 'All signals' },
  { key: 'comment', label: 'Comments' },
  { key: 'review', label: 'Review pain' },
  { key: 'hiring', label: 'Hiring' },
];
const WINDOWS: { key: number; label: string }[] = [
  { key: 1, label: '1h' },
  { key: 24, label: '24h' },
  { key: 168, label: '7d' },
];
const SCORES: { key: number; label: string }[] = [
  { key: 0, label: 'Any score' },
  { key: 60, label: '60+' },
  { key: 75, label: '75+' },
  { key: 85, label: '85+' },
];
const TYPE_COLOR: Record<string, string> = {
  comment: palette.gold500,
  review: palette.no,
  hiring: palette.yes,
};

interface ResolvedContact {
  tier: ContactTier;
  emailReady: boolean;
  waReady: boolean;
  badge: string | null;
  dotColor: string;
  markerClass: string;
}

/**
 * Prefer backend-supplied Contactable-Only gate fields (`contact_tier`, `email_ready`,
 * `wa_ready`, `contact_badge`). Derive gracefully from `email`/`phone` only when omitted.
 */
function resolveContactInfo(dot: MapSignal): ResolvedContact {
  const emailReady =
    typeof dot.email_ready === 'boolean'
      ? dot.email_ready
      : Boolean(dot.email && dot.email.includes('@'));
  const waReady =
    typeof dot.wa_ready === 'boolean'
      ? dot.wa_ready
      : Boolean(dot.phone && dot.phone.replace(/\D/g, '').length >= 10);

  let tier: ContactTier;
  if (dot.contact_tier === 'DUAL_GOLD' || dot.contact_tier === 'SINGLE_READY' || dot.contact_tier === 'HANDLE_ONLY') {
    tier = dot.contact_tier;
  } else if (emailReady && waReady) {
    tier = 'DUAL_GOLD';
  } else if (emailReady || waReady) {
    tier = 'SINGLE_READY';
  } else {
    tier = 'HANDLE_ONLY';
  }

  let badge: string | null = dot.contact_badge ?? null;
  if (!badge) {
    if (tier === 'DUAL_GOLD') badge = '[DUAL GOLD]';
    else if (tier === 'SINGLE_READY' && waReady) badge = '[WA OK]';
    else if (tier === 'SINGLE_READY' && emailReady) badge = '[EMAIL OK]';
    else badge = null;
  }

  if (tier === 'DUAL_GOLD') {
    return { tier, emailReady, waReady, badge, dotColor: palette.gold500, markerClass: 'kk-live-dot kk-live-dual-gold' };
  }
  if (tier === 'SINGLE_READY' && waReady) {
    return { tier, emailReady, waReady, badge, dotColor: palette.whatsapp, markerClass: 'kk-live-dot kk-live-wa-ok' };
  }
  if (tier === 'SINGLE_READY' && emailReady) {
    return { tier, emailReady, waReady, badge, dotColor: palette.email, markerClass: 'kk-live-dot kk-live-email-ok' };
  }
  return { tier: 'HANDLE_ONLY', emailReady, waReady, badge: null, dotColor: palette.faint, markerClass: '' };
}

function passesStrictGate(dot: MapSignal, strictBoth: boolean): boolean {
  const info = resolveContactInfo(dot);
  if (info.tier === 'HANDLE_ONLY') return false;
  if (strictBoth) return info.tier === 'DUAL_GOLD';
  return true;
}

type Feature = { type: 'Feature'; geometry: { type: 'Point'; coordinates: [number, number] }; properties: Record<string, unknown> };

function toFeature(dot: MapSignal): Feature {
  const info = resolveContactInfo(dot);
  return {
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [dot.lng, dot.lat] },
    properties: {
      ...dot,
      contact_tier: info.tier,
      email_ready: info.emailReady,
      wa_ready: info.waReady,
      contact_badge: info.badge,
      dot_color: info.dotColor,
    },
  };
}

function pill(active: boolean): string {
  return clsx(
    'shrink-0 rounded-full border px-2.5 py-1 text-2xs transition-colors',
    active ? 'border-gold-500/80 bg-gold-500/15 text-gold-300' : 'kk-hairline text-muted hover:text-parchment',
  );
}

export default function SignalMapPage() {
  const [platform, setPlatform] = useState('all');
  const [signalType, setSignalType] = useState<'all' | 'comment' | 'review' | 'hiring'>('all');
  const [hours, setHours] = useState(24);
  const [minScore, setMinScore] = useState(0);
  const [autoFly, setAutoFly] = useState(false);
  const [clusters, setClusters] = useState(true);
  const [strictBoth, setStrictBoth] = useState(false);
  const [selected, setSelected] = useState<MapSignal | null>(null);
  const [liveDots, setLiveDots] = useState<MapSignal[]>([]);
  const [ticker, setTicker] = useState<MapSignal[]>([]);
  const [streamState, setStreamState] = useState<'connecting' | 'open' | 'closed'>('connecting');
  const [busy, setBusy] = useState('');
  const [outreachFeedback, setOutreachFeedback] = useState<{ tone: 'good' | 'bad' | 'warn'; text: string } | null>(null);
  const [mapReady, setMapReady] = useState(false);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const markersRef = useRef<Map<string, maplibregl.Marker>>(new Map());
  const featuresRef = useRef<Map<string, MapSignal>>(new Map());

  const query = useMemo(
    () => ({
      platform: platform === 'all' ? undefined : platform,
      signal_type: signalType === 'all' ? undefined : signalType,
      hours,
      min_score: minScore || undefined,
      strict_both: strictBoth,
      limit: 800,
    }),
    [platform, signalType, hours, minScore, strictBoth],
  );
  const snap = useQuery({ queryKey: ['map', 'signals', query], queryFn: () => api.map.signals(query), refetchInterval: 60_000 });
  const items = useMemo(
    () => (snap.data?.items ?? []).filter((dot) => passesStrictGate(dot, strictBoth)),
    [snap.data, strictBoth],
  );
  const visibleLiveDots = useMemo(
    () => liveDots.filter((dot) => passesStrictGate(dot, strictBoth)).slice(0, LIVE_CAP),
    [liveDots, strictBoth],
  );

  const select = useCallback((dot: MapSignal | null) => {
    setSelected(dot);
    setOutreachFeedback(null);
  }, []);

  /* ---- map bootstrap: one listener, stripped basemap, two dot layers ---- */
  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;
    const map = new maplibregl.Map({
      container: containerRef.current,
      style: STYLE_URL,
      center: INDIA_CENTER,
      zoom: 4.2,
      minZoom: 3,
      maxZoom: 13,
      attributionControl: false,
    });
    map.fitBounds(INDIA_BOUNDS, { padding: 20, duration: 0 });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'bottom-right');
    mapRef.current = map;
    map.on('load', () => {
      const style = map.getStyle();
      const keep = /^(background|water|waterway|boundary|place)/i;
      for (const layer of style.layers ?? []) {
        if (layer.type !== 'background' && !keep.test(layer.id)) {
          try {
            map.removeLayer(layer.id);
          } catch {
            /* layer already gone */
          }
        }
      }
      fetch(BORDER_URL, { mode: 'cors' })
        .then((r) => (r.ok ? r.json() : null))
        .then((geo) => {
          if (!geo || !mapRef.current || map.getSource('bharatmap')) return;
          map.addSource('bharatmap', { type: 'geojson', data: geo });
          map.addLayer({
            id: 'bharatmap-line',
            type: 'line',
            source: 'bharatmap',
            paint: { 'line-color': palette.gold500, 'line-width': 1, 'line-opacity': 0.5 },
          });
        })
        .catch(() => undefined);
      map.on('click', (event) => {
        const hits = map.queryRenderedFeatures(event.point, { layers: ['signals-point'] });
        const hit = hits[0];
        if (!hit) return;
        const id = String((hit.properties as { signal_id?: string } | null)?.signal_id ?? '');
        const dot = featuresRef.current.get(id);
        if (dot) select(dot);
      });
      map.on('click', 'signals-cluster', async (event) => {
        const hit = event.features?.[0];
        if (!hit || hit.geometry.type !== 'Point') return;
        const source = map.getSource('signals');
        const clusterId = (hit.properties as { cluster_id?: number } | null)?.cluster_id;
        if (!(source instanceof maplibregl.GeoJSONSource) || clusterId === undefined) return;
        try {
          const zoom = await source.getClusterExpansionZoom(clusterId);
          map.easeTo({ center: hit.geometry.coordinates as [number, number], zoom });
        } catch {
          /* cluster vanished mid-flight */
        }
      });
      setMapReady(true);
    });
    return () => {
      for (const marker of markersRef.current.values()) marker.remove();
      markersRef.current.clear();
      map.remove();
      mapRef.current = null;
    };
  }, [select]);

  const addSignalLayers = useCallback(
    (map: maplibregl.Map, data: { type: string; features: Feature[] }) => {
      map.addSource('signals', { type: 'geojson', data: data as never, cluster: clusters, clusterRadius: 42, clusterMaxZoom: 8 });
      map.addLayer({
        id: 'signals-cluster',
        type: 'circle',
        source: 'signals',
        filter: ['has', 'point_count'],
        paint: {
          'circle-color': ['step', ['get', 'point_count'], palette.yes, 10, palette.gold500, 50, palette.no],
          'circle-radius': ['step', ['get', 'point_count'], 14, 10, 20, 50, 28],
          'circle-stroke-color': palette.obsidian900,
          'circle-stroke-width': 2,
        },
      });
      map.addLayer({
        id: 'signals-point',
        type: 'circle',
        source: 'signals',
        filter: ['!', ['has', 'point_count']],
        paint: {
          'circle-radius': ['match', ['get', 'contact_tier'], 'DUAL_GOLD', 7, 5.5],
          'circle-color': ['coalesce', ['get', 'dot_color'], palette.gold500],
          'circle-stroke-color': ['match', ['get', 'contact_tier'], 'DUAL_GOLD', palette.gold600, palette.obsidian900],
          'circle-stroke-width': ['match', ['get', 'contact_tier'], 'DUAL_GOLD', 2.2, 1.5],
        },
      });
    },
    [clusters],
  );

  /* ---- layer A: WebGL snapshot dots (+ any demoted live dots) ---- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || !map.isStyleLoaded()) return;
    const merged = new Map<string, MapSignal>();
    for (const dot of items) merged.set(dot.signal_id, dot);
    for (const dot of visibleLiveDots) merged.set(dot.signal_id, dot);
    featuresRef.current = merged;
    const data = { type: 'FeatureCollection', features: Array.from(merged.values(), toFeature) };
    const existing = map.getSource('signals');
    if (existing) {
      (existing as maplibregl.GeoJSONSource).setData(data as never);
      return;
    }
    addSignalLayers(map, data);
  }, [items, visibleLiveDots, mapReady, addSignalLayers]);

  /* cluster toggle rebuilds the source: cluster is a source property, not a paint one */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || !map.isStyleLoaded()) return;
    if (map.getSource('signals')) {
      for (const id of ['signals-cluster', 'signals-point']) {
        try {
          if (map.getLayer(id)) map.removeLayer(id);
        } catch {
          /* already gone */
        }
      }
      try {
        map.removeSource('signals');
      } catch {
        /* already gone */
      }
    }
    const merged = new Map<string, MapSignal>();
    for (const dot of items) merged.set(dot.signal_id, dot);
    for (const dot of visibleLiveDots) merged.set(dot.signal_id, dot);
    const data = { type: 'FeatureCollection', features: Array.from(merged.values(), toFeature) };
    addSignalLayers(map, data);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clusters]);

  /* ---- live SSE: the map's own filtered stream ---- */
  useEffect(() => {
    setStreamState('connecting');
    const qs = new URLSearchParams();
    if (platform !== 'all') qs.set('platform', platform);
    if (signalType !== 'all') qs.set('signal_type', signalType);
    if (minScore) qs.set('min_score', String(minScore));
    qs.set('strict_both', String(strictBoth));
    const source = new EventSource(`${API_BASE}/stream/map?${qs.toString()}`, { withCredentials: true });
    source.onopen = () => setStreamState('open');
    source.onerror = () => setStreamState('closed');
    source.addEventListener('signal_dot', (event) => {
      try {
        const dot = JSON.parse((event as MessageEvent).data) as MapSignal;
        if (!dot || typeof dot.lat !== 'number' || typeof dot.lng !== 'number') return;
        if (!passesStrictGate(dot, strictBoth)) return;
        setLiveDots((prev) => [dot, ...prev.filter((d) => d.signal_id !== dot.signal_id)].slice(0, LIVE_CAP));
        setTicker((prev) => [dot, ...prev.filter((d) => d.signal_id !== dot.signal_id)].slice(0, 12));
        if (autoFly && mapRef.current) {
          mapRef.current.flyTo({ center: [dot.lng, dot.lat], zoom: Math.max(mapRef.current.getZoom(), 6.2), duration: 800 });
        }
      } catch {
        /* a malformed frame is dropped, never rendered */
      }
    });
    return () => source.close();
  }, [platform, signalType, minScore, strictBoth, autoFly]);

  /* ---- layer B: capped CSS-animated blinking markers (never HANDLE_ONLY) ---- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    const alive = new Set(visibleLiveDots.map((d) => d.signal_id));
    for (const [id, marker] of markersRef.current) {
      if (!alive.has(id)) {
        marker.remove();
        markersRef.current.delete(id);
      }
    }
    for (const dot of visibleLiveDots) {
      const info = resolveContactInfo(dot);
      if (info.tier === 'HANDLE_ONLY' || !info.markerClass) continue;
      if (markersRef.current.has(dot.signal_id)) continue;
      const el = document.createElement('div');
      el.className = info.markerClass;
      el.title = `${info.badge ?? info.tier} · ${dot.name || dot.platform} · ${dot.signal_type}`;
      el.addEventListener('click', (event) => {
        event.stopPropagation();
        select(dot);
      });
      markersRef.current.set(dot.signal_id, new maplibregl.Marker({ element: el, anchor: 'center' }).setLngLat([dot.lng, dot.lat]).addTo(map));
    }
  }, [visibleLiveDots, mapReady, select]);

  const run = async (label: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(label);
    try {
      await fn();
      pushToast({ id: `map-${Date.now()}`, tone: 'good', title: ok });
    } catch (err) {
      const msg = err instanceof ApiError ? err.plain : 'That action did not go through. Check your role and try again.';
      pushToast({ id: `map-${Date.now()}`, tone: 'bad', title: msg });
    } finally {
      setBusy('');
    }
  };

  const launchOutreach = async (channel: 'whatsapp' | 'email') => {
    if (!selected) return;
    const info = resolveContactInfo(selected);
    const label = channel === 'whatsapp' ? 'wa_outreach' : 'email_outreach';
    if (channel === 'whatsapp' && !info.waReady) {
      setOutreachFeedback({ tone: 'warn', text: 'No verified WhatsApp-ready phone on this signal.' });
      return;
    }
    if (channel === 'email' && !info.emailReady) {
      setOutreachFeedback({ tone: 'warn', text: 'No verified email address on this signal.' });
      return;
    }
    setBusy(label);
    setOutreachFeedback(null);
    try {
      const to = channel === 'whatsapp' ? selected.phone : selected.email;
      const ack = await api.taps.stage({
        action: channel === 'whatsapp' ? 'send_whatsapp' : 'send_email',
        path: `/leads/${encodeURIComponent(selected.entity_id)}/message`,
        body: {
          entity_id: selected.entity_id,
          channel,
          template_mode: channel === 'whatsapp' ? 'zernio_wa_template' : 'email_sequence',
          to,
          signal_id: selected.signal_id,
        },
      });
      const text =
        channel === 'whatsapp'
          ? `Staged for Tap Law approval (tap ${ack.tap_id.slice(0, 8)}). Open Approvals to send via Zernio.`
          : `Email sequence staged for Tap Law approval (tap ${ack.tap_id.slice(0, 8)}). Open Approvals to dispatch.`;
      setOutreachFeedback({ tone: 'good', text });
      pushToast({ id: `map-out-${Date.now()}`, tone: 'good', title: text });
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.plain
          : 'Outreach endpoint unreachable or not configured for this workspace.';
      setOutreachFeedback({ tone: 'bad', text: msg });
      pushToast({ id: `map-out-err-${Date.now()}`, tone: 'bad', title: msg });
    } finally {
      setBusy('');
    }
  };

  const copyContact = async () => {
    if (!selected) return;
    const text = [selected.phone, selected.email].filter(Boolean).join(' · ');
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      pushToast({ id: `map-copy-${Date.now()}`, tone: 'good', title: 'Contact copied' });
    } catch {
      pushToast({ id: `map-copy-${Date.now()}`, tone: 'warn', title: 'Clipboard is unavailable in this browser' });
    }
  };

  const q = query;
  const selectedContact = selected ? resolveContactInfo(selected) : null;

  return (
    <div className="space-y-3">
      <PageHeader
        title="Signal Map"
        blurb="Contactable-only geocoded signals, live. Double-ring gold = [DUAL GOLD] (Email + WA), green = [WA OK], violet = [EMAIL OK]. Handle-only leads never blink."
        meta={
          <span className="flex items-center gap-1.5 text-2xs text-muted">
            <span
              aria-hidden
              className={clsx('size-1.5 rounded-full', streamState === 'open' && 'animate-[var(--animate-breathe)]')}
              style={{ background: streamState === 'open' ? 'var(--color-verdict-yes)' : streamState === 'connecting' ? 'var(--color-verdict-warn)' : 'var(--color-verdict-no)' }}
            />
            {streamState === 'open' ? 'Live' : streamState === 'connecting' ? 'Connecting' : 'Stream closed'} · {num(items.length)} on map · {num(visibleLiveDots.length)}/{LIVE_CAP} live dots · {num(snap.data?.total ?? 0)} in view
          </span>
        }
      />

      {/* filters: horizontally scrollable on mobile, one row on desktop */}
      <div className="kk-panel space-y-2 p-2.5">
        <div className="-mx-1 flex gap-1.5 overflow-x-auto px-1 pb-0.5" role="group" aria-label="Platform">
          {PLATFORMS.map((p) => (
            <button key={p.key} type="button" className={pill(platform === p.key)} aria-pressed={platform === p.key} onClick={() => setPlatform(p.key)}>
              {p.label}
            </button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <div className="flex gap-1.5" role="group" aria-label="Signal type">
            {TYPES.map((t) => (
              <button key={t.key} type="button" className={pill(signalType === t.key)} aria-pressed={signalType === t.key} onClick={() => setSignalType(t.key)}>
                {t.label}
              </button>
            ))}
          </div>
          <span className="hidden h-4 w-px bg-obsidian-600 sm:block" aria-hidden />
          <div className="flex gap-1.5" role="group" aria-label="Time window">
            {WINDOWS.map((w) => (
              <button key={w.key} type="button" className={pill(hours === w.key)} aria-pressed={hours === w.key} onClick={() => setHours(w.key)}>
                {w.label}
              </button>
            ))}
          </div>
          <span className="hidden h-4 w-px bg-obsidian-600 sm:block" aria-hidden />
          <div className="flex gap-1.5" role="group" aria-label="Minimum score">
            {SCORES.map((s) => (
              <button key={s.key} type="button" className={pill(minScore === s.key)} aria-pressed={minScore === s.key} onClick={() => setMinScore(s.key)}>
                {s.label}
              </button>
            ))}
          </div>
          <div className="ml-auto flex flex-wrap gap-1.5">
            <button
              id="strict-both-toggle"
              type="button"
              className={clsx(
                pill(strictBoth),
                strictBoth && 'font-medium shadow-[0_0_12px_rgba(229,184,75,0.22)]',
              )}
              aria-pressed={strictBoth}
              onClick={() => setStrictBoth((v) => !v)}
            >
              <ShieldCheck className="mr-1 inline size-3" aria-hidden />
              [Strict: Email + WA Both]
            </button>
            <button type="button" className={pill(autoFly)} aria-pressed={autoFly} onClick={() => setAutoFly((v) => !v)}>
              <Crosshair className="mr-1 inline size-3" aria-hidden /> Auto-fly
            </button>
            <button type="button" className={pill(clusters)} aria-pressed={clusters} onClick={() => setClusters((v) => !v)}>
              Clusters
            </button>
          </div>
        </div>
      </div>

      <div className="relative">
        <div ref={containerRef} className="kk-panel h-[62dvh] min-h-[320px] w-full overflow-hidden lg:h-[70dvh]" role="application" aria-label="Live signal map of India" />

        {snap.isError ? (
          <div className="kk-panel mt-2 p-3 text-sm text-verdict-no">The map snapshot could not be loaded. Sign in again and retry.</div>
        ) : null}
        {!snap.isPending && !snap.isError && items.length === 0 && visibleLiveDots.length === 0 ? (
          <p className="kk-panel mt-2 p-3 text-sm text-muted">
            {strictBoth
              ? 'No [DUAL GOLD] signals (both verified email and WhatsApp) match these filters yet.'
              : 'No contactable geocoded signals match these filters yet.'}{' '}
            {snap.data?.note ?? 'Handle-only leads are intentionally excluded from blinking on the map.'}
          </p>
        ) : null}

        {/* ticker: the newest contactable live dots */}
        {ticker.length > 0 ? (
          <ol className="kk-panel mt-2 max-h-28 space-y-1 overflow-y-auto p-2 text-2xs" aria-label="Live signal ticker">
            {ticker.filter((d) => passesStrictGate(d, strictBoth)).map((d) => {
              const info = resolveContactInfo(d);
              return (
                <li key={`${d.signal_id}-${d.captured_at}`} className="flex items-center gap-2 text-muted">
                  <span aria-hidden className="size-1.5 shrink-0 rounded-full" style={{ background: info.dotColor ?? TYPE_COLOR[d.signal_type] ?? palette.gold500 }} />
                  <span className="kk-num shrink-0 font-medium" style={{ color: info.dotColor }}>
                    {info.badge ?? info.tier}
                  </span>
                  <span className="truncate">
                    {d.signal_type} · {d.platform} · {d.name || 'Unnamed'} · score {d.score}
                  </span>
                  <span className="kk-num ml-auto shrink-0 text-faint">{ago(new Date().toISOString())}</span>
                </li>
              );
            })}
          </ol>
        ) : null}

        {/* popover: bottom sheet on mobile, floating card on desktop */}
        {selected && selectedContact ? (
          <aside
            className="kk-glass fixed inset-x-0 bottom-0 z-40 max-h-[72dvh] overflow-y-auto rounded-t-2xl border kk-hairline p-4 lg:absolute lg:inset-x-auto lg:bottom-auto lg:right-3 lg:top-3 lg:w-[24rem] lg:rounded-2xl"
            aria-label="Selected signal"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-1.5">
                  <p className="kk-label">{selected.signal_type} · {selected.platform}</p>
                  {selectedContact.badge ? (
                    <span
                      className="kk-num rounded-sm border px-1.5 py-0.5 text-[10px] font-semibold tracking-wide"
                      style={{
                        color: selectedContact.dotColor,
                        borderColor: `${selectedContact.dotColor}66`,
                        backgroundColor: `${selectedContact.dotColor}18`,
                      }}
                    >
                      {selectedContact.badge}
                    </span>
                  ) : null}
                </div>
                <h2 className="mt-0.5 truncate text-base font-medium text-parchment">{selected.name || selected.company || 'Unnamed lead'}</h2>
                {selected.company ? <p className="truncate text-2xs text-muted">{selected.company}</p> : null}
              </div>
              <Button variant="quiet" size="xs" icon={<X className="size-3.5" aria-hidden />} onClick={() => select(null)}>Close</Button>
            </div>
            <dl className="mt-3 grid grid-cols-2 gap-2 text-2xs">
              <div><dt className="kk-label">Score</dt><dd className="kk-num text-parchment">{selected.score}</dd></div>
              <div><dt className="kk-label">PIN</dt><dd className="kk-num text-parchment">{selected.pin_code ?? '—'}</dd></div>
              <div className="col-span-2"><dt className="kk-label">Coordinates</dt><dd className="kk-num text-parchment">{selected.lat.toFixed(4)}, {selected.lng.toFixed(4)}</dd></div>
              {selected.phone ? <div><dt className="kk-label">Phone {selectedContact.waReady ? '· WA OK' : ''}</dt><dd className="kk-num text-parchment">{selected.phone}</dd></div> : null}
              {selected.email ? <div className="min-w-0"><dt className="kk-label">Email {selectedContact.emailReady ? '· OK' : ''}</dt><dd className="truncate text-parchment">{selected.email}</dd></div> : null}
            </dl>
            {selected.signal_text ? <p className="mt-3 max-h-28 overflow-y-auto rounded-[var(--radius-sm)] bg-obsidian-950/70 p-2 text-xs text-parchment-dim">{selected.signal_text}</p> : null}
            {selected.extracted_summary ? <p className="mt-2 text-2xs text-gold-300">{selected.extracted_summary}</p> : null}

            {/* Direct outreach launchers (stages via real /api/v1/taps Tap Law flow) */}
            <div className="mt-3 space-y-1.5 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/60 p-2">
              <p className="kk-label">Direct outreach launchers</p>
              <div className="flex flex-wrap gap-1.5">
                <button
                  id="send-zernio-wa-btn"
                  type="button"
                  disabled={!selectedContact.waReady || busy === 'wa_outreach'}
                  onClick={() => void launchOutreach('whatsapp')}
                  className={clsx(
                    'inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border px-2.5 py-1.5 text-2xs font-medium transition-colors',
                    selectedContact.waReady
                      ? 'border-[#25D366]/60 bg-[#25D366]/12 text-[#25D366] hover:bg-[#25D366]/20'
                      : 'cursor-not-allowed border-obsidian-700 text-faint opacity-60',
                  )}
                >
                  <MessageCircle className="size-3" aria-hidden />
                  {busy === 'wa_outreach' ? 'Staging…' : '[Send Zernio WA Template]'}
                </button>
                <button
                  id="enroll-email-seq-btn"
                  type="button"
                  disabled={!selectedContact.emailReady || busy === 'email_outreach'}
                  onClick={() => void launchOutreach('email')}
                  className={clsx(
                    'inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border px-2.5 py-1.5 text-2xs font-medium transition-colors',
                    selectedContact.emailReady
                      ? 'border-[#A78BFA]/60 bg-[#A78BFA]/12 text-[#A78BFA] hover:bg-[#A78BFA]/20'
                      : 'cursor-not-allowed border-obsidian-700 text-faint opacity-60',
                  )}
                >
                  <Mail className="size-3" aria-hidden />
                  {busy === 'email_outreach' ? 'Staging…' : '[Enroll Email Sequence]'}
                </button>
              </div>
              {outreachFeedback ? (
                <p
                  role="status"
                  className={clsx(
                    'text-2xs',
                    outreachFeedback.tone === 'good'
                      ? 'text-verdict-yes'
                      : outreachFeedback.tone === 'warn'
                        ? 'text-verdict-warn'
                        : 'text-verdict-no',
                  )}
                >
                  {outreachFeedback.text}
                </p>
              ) : null}
            </div>

            <div className="mt-3 flex flex-wrap gap-1.5">
              <a
                className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline px-2.5 py-1.5 text-2xs text-parchment hover:border-gold-500"
                href={`/leads?open=${encodeURIComponent(selected.entity_id)}`}
              >
                <ExternalLink className="size-3" aria-hidden /> Open lead
              </a>
              {selected.source_url ? (
                <a className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline px-2.5 py-1.5 text-2xs text-parchment hover:border-gold-500" href={selected.source_url} target="_blank" rel="noreferrer noopener">
                  <ExternalLink className="size-3" aria-hidden /> View source
                </a>
              ) : null}
              <Button
                variant="outline"
                size="xs"
                icon={<RefreshCcw className="size-3" aria-hidden />}
                pending={busy === 'enrich'}
                onClick={() => void run('enrich', () => api.enrich.one(selected.entity_id), 'Enrichment queued')}
              >
                Re-enrich
              </Button>
              <Button variant="outline" size="xs" icon={<Copy className="size-3" aria-hidden />} onClick={() => void copyContact()}>
                Copy contact
              </Button>
              <Button
                variant="outline"
                size="xs"
                icon={<Swords className="size-3" aria-hidden />}
                pending={busy === 'rival'}
                onClick={() => void run('rival', () => api.leads.patch(selected.entity_id, { entity_role: 'competitor' } as Partial<Lead>), 'Marked as competitor')}
              >
                Mark rival
              </Button>
              <Button
                variant="danger"
                size="xs"
                icon={<Ban className="size-3" aria-hidden />}
                pending={busy === 'suppress'}
                onClick={() =>
                  void run(
                    'suppress',
                    () => api.leads.patch(selected.entity_id, { entity_role: 'suppressed', suppression_reason: 'map_manual' } as unknown as Partial<Lead>),
                    'Lead suppressed from outreach',
                  )
                }
              >
                Suppress
              </Button>
            </div>
          </aside>
        ) : null}
      </div>
      <p className="text-2xs text-faint">
        Snapshot refreshes every 60 s; live dots arrive over {API_BASE}/stream/map?strict_both={String(strictBoth)}. Query window {q.hours}h · live cap {LIVE_CAP}.
      </p>
    </div>
  );
}
