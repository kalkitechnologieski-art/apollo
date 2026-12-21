'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import maplibregl from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import { Copy, Crosshair, ExternalLink, RefreshCcw, Swords, Ban, X } from 'lucide-react';
import { clsx } from 'clsx';
import type { Lead, MapSignal } from '../../../types/api';
import { API_BASE, api } from '../../../lib/api';
import { ago, num } from '../../../lib/format';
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
const TYPE_COLOR: Record<string, string> = { comment: '#C9A227', review: '#EF4444', hiring: '#1B7A78' };

type Feature = { type: 'Feature'; geometry: { type: 'Point'; coordinates: [number, number] }; properties: Record<string, unknown> };

function toFeature(dot: MapSignal): Feature {
  return {
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [dot.lng, dot.lat] },
    properties: { ...dot },
  };
}

function pill(active: boolean): string {
  return clsx(
    'shrink-0 rounded-full border px-2.5 py-1 text-2xs transition-colors',
    active ? 'border-gold-600/70 bg-gold-500/15 text-gold-300' : 'kk-hairline text-muted hover:text-parchment',
  );
}

export default function SignalMapPage() {
  const [platform, setPlatform] = useState('all');
  const [signalType, setSignalType] = useState<'all' | 'comment' | 'review' | 'hiring'>('all');
  const [hours, setHours] = useState(24);
  const [minScore, setMinScore] = useState(0);
  const [autoFly, setAutoFly] = useState(false);
  const [clusters, setClusters] = useState(true);
  const [selected, setSelected] = useState<MapSignal | null>(null);
  const [liveDots, setLiveDots] = useState<MapSignal[]>([]);
  const [ticker, setTicker] = useState<MapSignal[]>([]);
  const [streamState, setStreamState] = useState<'connecting' | 'open' | 'closed'>('connecting');
  const [busy, setBusy] = useState('');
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
      limit: 800,
    }),
    [platform, signalType, hours, minScore],
  );
  const snap = useQuery({ queryKey: ['map', 'signals', query], queryFn: () => api.map.signals(query), refetchInterval: 60_000 });
  const items = useMemo(() => snap.data?.items ?? [], [snap.data]);

  const select = useCallback((dot: MapSignal | null) => setSelected(dot), []);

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
          map.addLayer({ id: 'bharatmap-line', type: 'line', source: 'bharatmap', paint: { 'line-color': '#C9A227', 'line-width': 1, 'line-opacity': 0.5 } });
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

  /* ---- layer A: WebGL snapshot dots (+ any demoted live dots) ---- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || !map.isStyleLoaded()) return;
    const merged = new Map<string, MapSignal>();
    for (const dot of items) merged.set(dot.signal_id, dot);
    for (const dot of liveDots) merged.set(dot.signal_id, dot);
    featuresRef.current = merged;
    const data = { type: 'FeatureCollection', features: Array.from(merged.values(), toFeature) };
    const existing = map.getSource('signals');
    if (existing) {
      (existing as maplibregl.GeoJSONSource).setData(data as never);
      return;
    }
    map.addSource('signals', { type: 'geojson', data: data as never, cluster: clusters, clusterRadius: 42, clusterMaxZoom: 8 });
    map.addLayer({
      id: 'signals-cluster',
      type: 'circle',
      source: 'signals',
      filter: ['has', 'point_count'],
      paint: {
        'circle-color': ['step', ['get', 'point_count'], '#1B7A78', 10, '#C9A227', 50, '#EF4444'],
        'circle-radius': ['step', ['get', 'point_count'], 14, 10, 20, 50, 28],
        'circle-stroke-color': '#0B132B',
        'circle-stroke-width': 2,
      },
    });
    map.addLayer({
      id: 'signals-point',
      type: 'circle',
      source: 'signals',
      filter: ['!', ['has', 'point_count']],
      paint: {
        'circle-radius': 6,
        'circle-color': ['match', ['get', 'signal_type'], 'review', '#EF4444', 'hiring', '#1B7A78', '#C9A227'],
        'circle-stroke-color': '#0B132B',
        'circle-stroke-width': 1.5,
      },
    });
  }, [items, liveDots, mapReady]);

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
    for (const dot of liveDots) merged.set(dot.signal_id, dot);
    const data = { type: 'FeatureCollection', features: Array.from(merged.values(), toFeature) };
    map.addSource('signals', { type: 'geojson', data: data as never, cluster: clusters, clusterRadius: 42, clusterMaxZoom: 8 });
    map.addLayer({
      id: 'signals-cluster',
      type: 'circle',
      source: 'signals',
      filter: ['has', 'point_count'],
      paint: {
        'circle-color': ['step', ['get', 'point_count'], '#1B7A78', 10, '#C9A227', 50, '#EF4444'],
        'circle-radius': ['step', ['get', 'point_count'], 14, 10, 20, 50, 28],
        'circle-stroke-color': '#0B132B',
        'circle-stroke-width': 2,
      },
    });
    map.addLayer({
      id: 'signals-point',
      type: 'circle',
      source: 'signals',
      filter: ['!', ['has', 'point_count']],
      paint: {
        'circle-radius': 6,
        'circle-color': ['match', ['get', 'signal_type'], 'review', '#EF4444', 'hiring', '#1B7A78', '#C9A227'],
        'circle-stroke-color': '#0B132B',
        'circle-stroke-width': 1.5,
      },
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clusters]);

  /* ---- live SSE: the map's own filtered stream ---- */
  useEffect(() => {
    setStreamState('connecting');
    const qs = new URLSearchParams();
    if (platform !== 'all') qs.set('platform', platform);
    if (signalType !== 'all') qs.set('signal_type', signalType);
    if (minScore) qs.set('min_score', String(minScore));
    const source = new EventSource(`${API_BASE}/stream/map?${qs.toString()}`, { withCredentials: true });
    source.onopen = () => setStreamState('open');
    source.onerror = () => setStreamState('closed');
    source.addEventListener('signal_dot', (event) => {
      try {
        const dot = JSON.parse((event as MessageEvent).data) as MapSignal;
        if (!dot || typeof dot.lat !== 'number' || typeof dot.lng !== 'number') return;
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
  }, [platform, signalType, minScore, autoFly]);

  /* ---- layer B: capped CSS-animated blinking markers ---- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    const alive = new Set(liveDots.map((d) => d.signal_id));
    for (const [id, marker] of markersRef.current) {
      if (!alive.has(id)) {
        marker.remove();
        markersRef.current.delete(id);
      }
    }
    for (const dot of liveDots) {
      if (markersRef.current.has(dot.signal_id)) continue;
      const el = document.createElement('div');
      el.className = `kk-live-dot kk-live-${dot.signal_type}`;
      el.title = `${dot.name || dot.platform} · ${dot.signal_type}`;
      el.addEventListener('click', (event) => {
        event.stopPropagation();
        select(dot);
      });
      markersRef.current.set(dot.signal_id, new maplibregl.Marker({ element: el, anchor: 'center' }).setLngLat([dot.lng, dot.lat]).addTo(map));
    }
  }, [liveDots, mapReady, select]);

  const run = async (label: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(label);
    try {
      await fn();
      pushToast({ id: `map-${Date.now()}`, tone: 'good', title: ok });
    } catch {
      pushToast({ id: `map-${Date.now()}`, tone: 'bad', title: 'That action did not go through. Check your role and try again.' });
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

  return (
    <div className="space-y-3">
      <PageHeader
        title="Signal Map"
        blurb="Every geocoded signal for this workspace, live. Colours: gold = comment, red = review pain, teal = hiring."
        meta={
          <span className="flex items-center gap-1.5 text-2xs text-muted">
            <span
              aria-hidden
              className={clsx('size-1.5 rounded-full', streamState === 'open' && 'animate-[var(--animate-breathe)]')}
              style={{ background: streamState === 'open' ? 'var(--color-verdict-yes)' : streamState === 'connecting' ? 'var(--color-verdict-warn)' : 'var(--color-verdict-no)' }}
            />
            {streamState === 'open' ? 'Live' : streamState === 'connecting' ? 'Connecting' : 'Stream closed'} · {num(items.length)} on map · {num(snap.data?.total ?? 0)} in view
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
          <div className="ml-auto flex gap-1.5">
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
        {!snap.isPending && !snap.isError && items.length === 0 && liveDots.length === 0 ? (
          <p className="kk-panel mt-2 p-3 text-sm text-muted">
            No geocoded signals match these filters yet. {snap.data?.note ?? 'Nothing has been collected into this window.'}
          </p>
        ) : null}

        {/* ticker: the newest live dots */}
        {ticker.length > 0 ? (
          <ol className="kk-panel mt-2 max-h-28 space-y-1 overflow-y-auto p-2 text-2xs" aria-label="Live signal ticker">
            {ticker.map((d) => (
              <li key={`${d.signal_id}-${d.captured_at}`} className="flex items-center gap-2 text-muted">
                <span aria-hidden className="size-1.5 shrink-0 rounded-full" style={{ background: TYPE_COLOR[d.signal_type] ?? '#C9A227' }} />
                <span className="truncate">
                  {d.signal_type} · {d.platform} · {d.name || 'Unnamed'} · score {d.score}
                </span>
                <span className="kk-num ml-auto shrink-0 text-faint">{ago(new Date().toISOString())}</span>
              </li>
            ))}
          </ol>
        ) : null}

        {/* popover: bottom sheet on mobile, floating card on desktop */}
        {selected ? (
          <aside
            className="fixed inset-x-0 bottom-0 z-40 max-h-[72dvh] overflow-y-auto rounded-t-2xl border kk-hairline bg-obsidian-900/95 p-4 backdrop-blur-md lg:absolute lg:inset-x-auto lg:bottom-auto lg:right-3 lg:top-3 lg:w-[23rem] lg:rounded-2xl"
            aria-label="Selected signal"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <p className="kk-label">{selected.signal_type} · {selected.platform}</p>
                <h2 className="truncate text-base font-medium text-parchment">{selected.name || selected.company || 'Unnamed lead'}</h2>
                {selected.company ? <p className="truncate text-2xs text-muted">{selected.company}</p> : null}
              </div>
              <Button variant="quiet" size="xs" icon={<X className="size-3.5" aria-hidden />} onClick={() => setSelected(null)}>Close</Button>
            </div>
            <dl className="mt-3 grid grid-cols-2 gap-2 text-2xs">
              <div><dt className="kk-label">Score</dt><dd className="kk-num text-parchment">{selected.score}</dd></div>
              <div><dt className="kk-label">PIN</dt><dd className="kk-num text-parchment">{selected.pin_code ?? '—'}</dd></div>
              <div className="col-span-2"><dt className="kk-label">Coordinates</dt><dd className="kk-num text-parchment">{selected.lat.toFixed(4)}, {selected.lng.toFixed(4)}</dd></div>
              {selected.phone ? <div><dt className="kk-label">Phone</dt><dd className="kk-num text-parchment">{selected.phone}</dd></div> : null}
              {selected.email ? <div className="min-w-0"><dt className="kk-label">Email</dt><dd className="truncate text-parchment">{selected.email}</dd></div> : null}
            </dl>
            {selected.signal_text ? <p className="mt-3 max-h-28 overflow-y-auto rounded-[var(--radius-sm)] bg-obsidian-950/70 p-2 text-xs text-parchment-dim">{selected.signal_text}</p> : null}
            {selected.extracted_summary ? <p className="mt-2 text-2xs text-gold-300">{selected.extracted_summary}</p> : null}
            <div className="mt-3 flex flex-wrap gap-1.5">
              <a
                className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline px-2.5 py-1.5 text-2xs text-parchment hover:border-gold-600"
                href={`/leads?open=${encodeURIComponent(selected.entity_id)}`}
              >
                <ExternalLink className="size-3" aria-hidden /> Open lead
              </a>
              {selected.source_url ? (
                <a className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline px-2.5 py-1.5 text-2xs text-parchment hover:border-gold-600" href={selected.source_url} target="_blank" rel="noreferrer noopener">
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
      <p className="text-2xs text-faint">Snapshot refreshes every 60 s; live dots arrive over the {API_BASE}/stream/map stream. Query window {q.hours}h.</p>
    </div>
  );
}
