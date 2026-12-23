'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import maplibregl from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import { Ban, Copy, Crosshair, ExternalLink, LocateFixed, RefreshCcw, RotateCcw, Swords, X } from 'lucide-react';
import { clsx } from 'clsx';
import type { Lead, MapSignal } from '../../../types/api';
import { API_BASE, ApiError, api } from '../../../lib/api';
import { ago, num } from '../../../lib/format';
import { pushToast } from '../../../lib/toast';
import { palette } from '../../../lib/tokens';
import { PageHeader } from '../../../components/page-header';
import { Button } from '../../../components/ui/button';
import {
  INDIA_BOUNDS_LNGLAT,
  INDIA_CENTER,
  declutterPositions,
  resolveSignalPosition,
  type MapViewport,
  type PositionResult,
} from '../../../lib/map-geo';
import { signalPopupHtml, safeHttpUrl, toEpochMs, type MapFilters } from '../../../lib/map-signals';
import { useSignalStream } from '../../../hooks/use-signal-stream';

const STYLE_URL = process.env.NEXT_PUBLIC_KALKI_MAP_STYLE || 'https://tiles.openfreemap.org/styles/dark';
const BORDER_URL =
  process.env.NEXT_PUBLIC_KALKI_BHARATMAP_URL ||
  'https://raw.githubusercontent.com/iam-sarbesrat/bharatmap-data/main/latest.geojson';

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

const CLUSTER_LAYERS = ['signals-cluster', 'signals-cluster-count', 'signals-point', 'signals-hit'];

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/** One resolver for every dot: exact payload coordinates first, city centroid as an honest fallback. */
function dotPosition(dot: MapSignal): PositionResult {
  return resolveSignalPosition({ id: dot.signal_id, lat: dot.lat, lng: dot.lng, city: dot.city ?? null });
}

function toFeature(dot: MapSignal): GeoJSON.Feature<GeoJSON.Point> | null {
  const position = dotPosition(dot);
  if (!position.ok) return null;
  return {
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [position.lng, position.lat] },
    properties: { ...dot, approx: position.approximate ? 1 : 0, position_source: position.source },
  };
}

function viewportOf(map: maplibregl.Map): MapViewport {
  const canvas = map.getCanvas();
  const center = map.getCenter();
  return {
    width: canvas.clientWidth || 800,
    height: canvas.clientHeight || 600,
    center: [center.lng, center.lat],
    zoom: map.getZoom(),
  };
}

/**
 * (Re)builds both dot layers: the clustered WebGL history and the touch-sized hit layer.
 * Cluster mode is a source property in MapLibre, so toggling it means a rebuild, not a repaint.
 */
function rebuildSignalLayers(map: maplibregl.Map, clusters: boolean, data: GeoJSON.FeatureCollection): void {
  for (const id of [...CLUSTER_LAYERS].reverse()) {
    if (map.getLayer(id)) map.removeLayer(id);
  }
  if (map.getSource('signals')) map.removeSource('signals');
  map.addSource('signals', {
    type: 'geojson',
    data,
    cluster: clusters,
    clusterRadius: 44,
    clusterMaxZoom: 9,
  });
  map.addLayer({
    id: 'signals-cluster',
    type: 'circle',
    source: 'signals',
    filter: ['has', 'point_count'],
    paint: {
      'circle-color': ['step', ['get', 'point_count'], '#1B7A78', 8, '#C9A227', 40, '#EF4444'],
      'circle-radius': ['step', ['get', 'point_count'], 14, 8, 19, 40, 26, 120, 33],
      'circle-opacity': 0.85,
      'circle-stroke-color': palette.obsidian900,
      'circle-stroke-width': 2,
    },
  });
  map.addLayer({
    id: 'signals-cluster-count',
    type: 'symbol',
    source: 'signals',
    filter: ['has', 'point_count'],
    layout: {
      'text-field': ['get', 'point_count_abbreviated'],
      'text-font': ['Noto Sans Regular'],
      'text-size': 11,
    },
    paint: { 'text-color': palette.parchment },
  });
  map.addLayer({
    id: 'signals-point',
    type: 'circle',
    source: 'signals',
    filter: ['!', ['has', 'point_count']],
    paint: {
      'circle-color': ['match', ['get', 'signal_type'], 'review', '#EF4444', 'hiring', '#1B7A78', '#C9A227'],
      'circle-radius': ['interpolate', ['linear'], ['zoom'], 3, 3.5, 8, 6, 14, 9],
      'circle-opacity': 0.88,
      'circle-blur': 0.05,
      'circle-stroke-color': ['case', ['==', ['get', 'approx'], 1], palette.warn, palette.obsidian900],
      'circle-stroke-width': ['case', ['==', ['get', 'approx'], 1], 2, 1.25],
    },
  });
  // Invisible, larger target so a 4 px dot is still tappable on a phone.
  map.addLayer({
    id: 'signals-hit',
    type: 'circle',
    source: 'signals',
    filter: ['!', ['has', 'point_count']],
    paint: {
      'circle-radius': ['interpolate', ['linear'], ['zoom'], 3, 10, 10, 14, 16, 18],
      'circle-color': '#FFFFFF',
      'circle-opacity': 0.01,
    },
  });
}

/**
 * Survey-of-India border, drawn as three stacked line layers: a wide blurred bloom, a mid
 * halo and a crisp core. Static layers on one source, so the glow costs nothing per frame
 * beyond three GPU line draws.
 */
async function applyBorders(map: maplibregl.Map, signal: AbortSignal): Promise<'applied' | 'unavailable'> {
  try {
    const response = await fetch(BORDER_URL, { mode: 'cors', signal });
    if (!response.ok) return 'unavailable';
    const geojson = (await response.json()) as GeoJSON.FeatureCollection;
    if (signal.aborted || map.getSource('bharatmap')) return 'unavailable';
    map.addSource('bharatmap', { type: 'geojson', data: geojson });
    const layers = [
      { id: 'bharatmap-glow-outer', color: palette.gold500, width: 10, opacity: 0.1, blur: 7 },
      { id: 'bharatmap-glow-inner', color: palette.gold400, width: 4.5, opacity: 0.28, blur: 2.5 },
      { id: 'bharatmap-core', color: palette.gold300, width: 1.35, opacity: 0.95, blur: 0 },
    ];
    for (const layer of layers) {
      map.addLayer({
        id: layer.id,
        type: 'line',
        source: 'bharatmap',
        layout: { 'line-cap': 'round', 'line-join': 'round' },
        paint: {
          'line-color': layer.color,
          'line-width': layer.width,
          'line-opacity': layer.opacity,
          'line-blur': layer.blur,
        },
      });
    }
    return 'applied';
  } catch {
    return 'unavailable';
  }
}

/** Opens the escaped popup, closing any previous one so they cannot pile up. */
function openSignalPopup(
  map: maplibregl.Map,
  dot: MapSignal,
  coordinates: [number, number],
  popupRef: { current: maplibregl.Popup | null },
): void {
  popupRef.current?.remove();
  const position = dotPosition(dot);
  const popup = new maplibregl.Popup({ className: 'kk-popup', closeButton: true, maxWidth: '22rem', offset: 14 })
    .setLngLat(coordinates)
    .setHTML(signalPopupHtml(dot, position.ok ? { approximate: position.approximate, label: position.label } : undefined))
    .addTo(map);
  popupRef.current = popup;
}

function pill(active: boolean): string {
  return clsx(
    'ux-tap ux-press shrink-0 rounded-full border px-3 py-1.5 text-2xs transition-colors min-h-9',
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
  const [busy, setBusy] = useState('');
  const [mapPhase, setMapPhase] = useState<'mounting' | 'ready' | 'failed'>('mounting');
  const [mapAttempt, setMapAttempt] = useState(0);
  const [borderState, setBorderState] = useState<'loading' | 'applied' | 'unavailable'>('loading');

  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const markersRef = useRef<Map<string, maplibregl.Marker>>(new Map());
  const markerDotsRef = useRef<Map<string, MapSignal>>(new Map());
  const featuresRef = useRef<Map<string, MapSignal>>(new Map());
  const popupRef = useRef<maplibregl.Popup | null>(null);
  const layoutMarkersRef = useRef<() => void>(() => undefined);
  const clusterModeRef = useRef<boolean | null>(null);
  const sheetRef = useRef<HTMLElement | null>(null);
  const sheetOpen = Boolean(selected);

  const filters = useMemo<MapFilters>(() => ({ platform, signalType, minScore }), [platform, signalType, minScore]);
  const filtersKey = `${filters.platform}|${filters.signalType}|${filters.minScore}`;

  const snapshotQuery = useMemo(
    () => ({
      platform: platform === 'all' ? undefined : platform,
      signal_type: signalType === 'all' ? undefined : signalType,
      hours,
      min_score: minScore || undefined,
      limit: 800,
    }),
    [platform, signalType, hours, minScore],
  );
  const snap = useQuery({
    queryKey: ['map', 'signals', snapshotQuery],
    queryFn: () => api.map.signals(snapshotQuery),
    refetchInterval: 60_000,
  });
  const items = useMemo(() => snap.data?.items ?? [], [snap.data]);

  const stream = useSignalStream(filters);
  const { markers, history } = stream;

  const select = useCallback((dot: MapSignal | null) => setSelected(dot), []);

  /* Every dot that should be painted, deduped by signal id across snapshot + live layers. */
  const merged = useMemo(() => {
    const byId = new Map<string, MapSignal>();
    for (const dot of history) byId.set(dot.signal_id, dot);
    for (const dot of markers) byId.set(dot.signal_id, dot);
    for (const dot of items) byId.set(dot.signal_id, dot);
    return Array.from(byId.values());
  }, [items, markers, history]);

  const featureCollection = useMemo<GeoJSON.FeatureCollection>(() => {
    const features: GeoJSON.Feature<GeoJSON.Point>[] = [];
    for (const dot of merged) {
      const feature = toFeature(dot);
      if (feature) features.push(feature);
    }
    return { type: 'FeatureCollection', features };
  }, [merged]);

  useEffect(() => {
    featuresRef.current = new Map(merged.map((dot) => [dot.signal_id, dot]));
  }, [merged]);

  /* Filters changed: the old selection and popup must not outlive the dots they describe. */
  useEffect(() => {
    setSelected(null);
    popupRef.current?.remove();
    popupRef.current = null;
  }, [filtersKey]);

  /* ---- map bootstrap: one map, one set of listeners, stripped basemap ---- */
  useEffect(() => {
    const host = containerRef.current;
    if (!host) return;
    const reducedMotion = prefersReducedMotion();
    let map: maplibregl.Map;
    try {
      map = new maplibregl.Map({
        container: host,
        style: STYLE_URL,
        center: INDIA_CENTER,
        zoom: 4.2,
        minZoom: 3.2,
        maxZoom: 16,
        maxBounds: [
          [INDIA_BOUNDS_LNGLAT[0][0] - 2, INDIA_BOUNDS_LNGLAT[0][1] - 1],
          [INDIA_BOUNDS_LNGLAT[1][0] + 2, INDIA_BOUNDS_LNGLAT[1][1] + 1],
        ],
        attributionControl: { compact: true },
        dragRotate: false,
        pitchWithRotate: false,
        renderWorldCopies: false,
        reduceMotion: reducedMotion,
        fadeDuration: reducedMotion ? 0 : 250,
      });
    } catch {
      setMapPhase('failed');
      return;
    }
    mapRef.current = map;
    let dead = false;
    let loaded = false;
    const controller = new AbortController();

    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'bottom-right');
    map.addControl(new maplibregl.ScaleControl({ maxWidth: 110, unit: 'metric' }), 'top-right');
    map.touchZoomRotate.disableRotation();
    map.doubleClickZoom.enable();
    map.keyboard.enable();

    const loadTimer = setTimeout(() => {
      if (!dead && !loaded) setMapPhase('failed');
    }, 12_000);

    map.on('error', (event) => {
      if (loaded || dead) return;
      const message = String((event as { error?: { message?: string } }).error?.message ?? '');
      if (/style|sprite|glyphs/i.test(message)) setMapPhase('failed');
    });

    map.on('load', () => {
      if (dead) return;
      loaded = true;
      clearTimeout(loadTimer);

      // Keep only the graphical skeleton: background, water, boundaries, place labels.
      const keep = /^(background|water|waterway|boundary|place)/i;
      for (const layer of map.getStyle().layers ?? []) {
        if (layer.type !== 'background' && !keep.test(layer.id)) {
          try {
            map.removeLayer(layer.id);
          } catch {
            /* layer already gone */
          }
        }
      }

      map.on('click', (event) => {
        const layerIds = ['signals-cluster', 'signals-hit', 'signals-point'].filter((id) => map.getLayer(id) !== undefined);
        if (layerIds.length === 0) return;
        const hits = map.queryRenderedFeatures(event.point, { layers: layerIds });
        if (hits.length === 0) return;

        const cluster = hits.find((hit) => hit.layer.id === 'signals-cluster');
        if (cluster) {
          const source = map.getSource('signals');
          const clusterId = Number(cluster.properties?.cluster_id ?? cluster.id);
          if (!(source instanceof maplibregl.GeoJSONSource) || !Number.isFinite(clusterId)) return;
          const coordinates = (cluster.geometry as GeoJSON.Point).coordinates as [number, number];
          void source
            .getClusterExpansionZoom(clusterId)
            .then((zoom) => {
              if (dead || !mapRef.current) return;
              map.easeTo({ center: coordinates, zoom: Math.min(zoom, 16), duration: prefersReducedMotion() ? 0 : 520 });
            })
            .catch(() => undefined);
          return;
        }

        const point = hits.find((hit) => hit.layer.id === 'signals-hit' || hit.layer.id === 'signals-point');
        if (!point) return;
        const signalId = typeof point.properties?.signal_id === 'string' ? point.properties.signal_id : null;
        const dot = signalId ? featuresRef.current.get(signalId) : undefined;
        if (!dot) return;
        const coordinates = (point.geometry as GeoJSON.Point).coordinates as [number, number];
        select(dot);
        openSignalPopup(map, dot, coordinates, popupRef);
      });

      for (const layerId of ['signals-point', 'signals-cluster']) {
        map.on('mouseenter', layerId, () => {
          map.getCanvas().style.cursor = 'pointer';
        });
        map.on('mouseleave', layerId, () => {
          map.getCanvas().style.cursor = '';
        });
      }

      // Markers are laid out in pixel space; zoom changes the spacing, so re-place them.
      map.on('zoomend', () => layoutMarkersRef.current());

      setMapPhase('ready');
      void applyBorders(map, controller.signal).then((next) => {
        if (!dead) setBorderState(next);
      });
    });

    return () => {
      dead = true;
      clearTimeout(loadTimer);
      controller.abort();
      popupRef.current?.remove();
      popupRef.current = null;
      for (const marker of markersRef.current.values()) {
        try {
          marker.remove();
        } catch {
          /* map already gone */
        }
      }
      markersRef.current.clear();
      markerDotsRef.current.clear();
      clusterModeRef.current = null;
      map.remove();
      mapRef.current = null;
    };
    // The map is created once per attempt; dots and filters flow in through the effects below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mapAttempt]);

  /* ---- Layer A + clusters: one effect owns the source so data and cluster mode never race ---- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || mapPhase !== 'ready') return;
    if (clusterModeRef.current !== clusters) {
      rebuildSignalLayers(map, clusters, featureCollection);
      clusterModeRef.current = clusters;
    } else {
      const source = map.getSource('signals');
      if (source instanceof maplibregl.GeoJSONSource) source.setData(featureCollection);
    }
  }, [featureCollection, clusters, mapPhase]);

  /* ---- Layer B: ≤50 HTML markers, decluttered in pixel space ---- */
  const layoutMarkers = useCallback(() => {
    const map = mapRef.current;
    if (!map) return;
    const candidates: { id: string; lat: number; lng: number; dot: MapSignal; approximate: boolean }[] = [];
    for (const dot of markers) {
      const position = dotPosition(dot);
      if (!position.ok) continue;
      candidates.push({ id: dot.signal_id, lat: position.lat, lng: position.lng, dot, approximate: position.approximate });
    }
    const spread = declutterPositions(candidates, viewportOf(map), 20);
    const spreadById = new Map(spread.map((point) => [point.id, point]));
    const alive = new Set<string>();

    for (const candidate of candidates) {
      alive.add(candidate.id);
      const placed = spreadById.get(candidate.id);
      if (!placed) continue;
      markerDotsRef.current.set(candidate.id, candidate.dot);
      const className = `kk-live-dot kk-live-${candidate.dot.signal_type}${candidate.approximate ? ' kk-live-dot--approx' : ''}`;
      const label = `${candidate.dot.signal_type} from ${candidate.dot.platform}${candidate.approximate ? ' (approximate location)' : ''}`;

      let marker = markersRef.current.get(candidate.id);
      if (!marker) {
        const el = document.createElement('button');
        el.type = 'button';
        el.className = `${className} kk-live-dot--enter`;
        el.setAttribute('aria-label', label);
        el.addEventListener('click', (event) => {
          event.stopPropagation();
          const current = markerDotsRef.current.get(candidate.id);
          if (current) select(current);
        });
        marker = new maplibregl.Marker({ element: el, anchor: 'center' }).setLngLat([placed.lng, placed.lat]).addTo(map);
        markersRef.current.set(candidate.id, marker);
      } else {
        marker.setLngLat([placed.lng, placed.lat]);
        const el = marker.getElement();
        if (el.className !== className) el.className = className;
        if (el.getAttribute('aria-label') !== label) el.setAttribute('aria-label', label);
      }
    }

    for (const [id, marker] of markersRef.current) {
      if (alive.has(id)) continue;
      marker.remove();
      markersRef.current.delete(id);
      markerDotsRef.current.delete(id);
    }
  }, [markers, select]);

  useEffect(() => {
    layoutMarkersRef.current = layoutMarkers;
    if (mapPhase === 'ready') layoutMarkers();
  }, [layoutMarkers, mapPhase]);

  /* ---- auto-fly: reacts to the newest dot without ever reconnecting the stream ---- */
  const lastFlownRef = useRef<string | null>(null);
  useEffect(() => {
    const newest = markers[0];
    const map = mapRef.current;
    if (!autoFly || !newest || !map || mapPhase !== 'ready') return;
    if (lastFlownRef.current === newest.signal_id) return;
    lastFlownRef.current = newest.signal_id;
    const position = dotPosition(newest);
    if (!position.ok) return;
    map.flyTo({
      center: [position.lng, position.lat],
      zoom: Math.max(map.getZoom(), 6.5),
      duration: prefersReducedMotion() ? 0 : 900,
      essential: true,
    });
  }, [autoFly, markers, mapPhase]);

  /* ---- popover lifecycle: Escape closes the sheet, focus follows it in and back ---- */
  useEffect(() => {
    if (!selected) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setSelected(null);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selected]);

  useEffect(() => {
    if (!sheetOpen) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    sheetRef.current?.focus({ preventScroll: true });
    return () => previous?.focus({ preventScroll: true });
  }, [sheetOpen]);

  const resetView = useCallback(() => {
    const map = mapRef.current;
    if (!map) return;
    map.fitBounds(INDIA_BOUNDS_LNGLAT, { padding: 24, duration: prefersReducedMotion() ? 0 : 600 });
  }, []);

  const focusLatest = useCallback(() => {
    const map = mapRef.current;
    if (!map) return;
    const newest = markers[0] ?? history[0];
    if (!newest) {
      resetView();
      return;
    }
    const position = dotPosition(newest);
    if (!position.ok) return;
    map.flyTo({
      center: [position.lng, position.lat],
      zoom: Math.max(map.getZoom(), 9),
      duration: prefersReducedMotion() ? 0 : 900,
      essential: true,
    });
  }, [markers, history, resetView]);

  const run = async (label: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(label);
    try {
      await fn();
      pushToast({ id: `map-${Date.now()}`, tone: 'good', title: ok });
    } catch (error) {
      pushToast({
        id: `map-${Date.now()}`,
        tone: 'bad',
        title: 'That action did not go through',
        body: error instanceof ApiError ? error.plain : 'Check your role, then try again.',
      });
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

  const selectedPosition = selected ? dotPosition(selected) : null;
  const selectedSourceUrl = selected ? safeHttpUrl(selected.source_url) : null;
  const ticker = markers.slice(0, 12);
  const streamLabel =
    stream.state === 'open'
      ? 'Live'
      : stream.state === 'connecting'
        ? 'Connecting'
        : stream.state === 'idle'
          ? 'Stream idle'
          : stream.state === 'closed'
            ? 'Reconnecting'
            : 'Stream off';
  const streamColor =
    stream.state === 'open'
      ? 'var(--color-verdict-yes)'
      : stream.state === 'connecting' || stream.state === 'idle'
        ? 'var(--color-verdict-warn)'
        : stream.state === 'closed'
          ? 'var(--color-verdict-no)'
          : 'var(--color-faint)';

  return (
    <div className="space-y-3">
      <PageHeader
        title="Signal Map"
        blurb="Every geocoded signal for this workspace, live. Colours: gold = comment, red = review pain, teal = hiring."
        meta={
          <span className="flex items-center gap-1.5 text-2xs text-muted">
            <span
              aria-hidden
              className={clsx('size-1.5 rounded-full', stream.state === 'open' && 'animate-[var(--animate-breathe)]')}
              style={{ background: streamColor }}
            />
            {streamLabel} · {num(items.length + markers.length)} on map · {num(snap.data?.total ?? 0)} in view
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
        <div
          ref={containerRef}
          className="kk-panel h-[68dvh] min-h-[340px] w-full overflow-hidden lg:h-[72dvh]"
          role="region"
          aria-label="Live signal map of India"
        />

        {/* map overlays: reset / focus latest, legend, border honesty */}
        <div className="absolute left-3 top-3 z-10 flex gap-1.5">
          <button type="button" className="kk-map-control" onClick={resetView} aria-label="Reset to the India view" title="Reset view">
            <RotateCcw className="size-4" aria-hidden />
          </button>
          <button type="button" className="kk-map-control" onClick={focusLatest} aria-label="Focus the latest signal" title="Focus latest">
            <LocateFixed className="size-4" aria-hidden />
          </button>
        </div>

        {mapPhase === 'ready' ? (
          <div className="pointer-events-none absolute bottom-3 left-3 z-10 flex flex-col gap-1 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/85 px-2.5 py-2 text-2xs text-parchment-dim">
            <span className="flex items-center gap-1.5">
              <span className="size-2.5 rounded-full bg-gold-500" aria-hidden /> Comment
              <span className="ml-2 size-2.5 rounded-full bg-verdict-no" aria-hidden /> Review
              <span className="ml-2 size-2.5 rounded-full bg-[#1B7A78]" aria-hidden /> Hiring
            </span>
            <span className="flex items-center gap-1.5">
              <span className="size-2.5 rounded-full border-2 border-dashed border-verdict-warn" aria-hidden /> Approximate (city centroid)
            </span>
            <span className={borderState === 'applied' ? 'text-muted' : 'text-verdict-warn'}>
              {borderState === 'applied'
                ? 'Borders: bharatmap Survey of India overlay'
                : borderState === 'loading'
                  ? 'Loading boundary overlay…'
                  : 'Boundary overlay unavailable — basemap borders only'}
            </span>
          </div>
        ) : null}

        {mapPhase === 'mounting' ? (
          <div className="pointer-events-none absolute inset-0 z-10 grid place-items-center bg-obsidian-950/70 text-sm text-muted">Loading the basemap…</div>
        ) : null}
        {mapPhase === 'failed' ? (
          <div className="absolute inset-0 z-10 grid place-content-center justify-items-center gap-2 bg-obsidian-950/92 px-6 text-center">
            <p className="text-md text-parchment">The basemap did not load</p>
            <p className="max-w-sm text-sm text-muted">
              Nothing is wrong with your data: the signals below are the same numbers the map paints, straight from the gateway.
            </p>
            <Button
              variant="outline"
              size="xs"
              onClick={() => {
                setBorderState('loading');
                setMapPhase('mounting');
                setMapAttempt((attempt) => attempt + 1);
              }}
            >
              Try the basemap again
            </Button>
          </div>
        ) : null}

        {snap.isError ? (
          <div className="kk-panel mt-2 flex items-center justify-between gap-2 p-3 text-sm text-verdict-no">
            The map snapshot could not be loaded. Sign in again and retry.
            <Button variant="outline" size="xs" onClick={() => void snap.refetch()}>
              Retry
            </Button>
          </div>
        ) : null}
        {stream.state === 'idle' || stream.state === 'closed' ? (
          <div className="kk-panel mt-2 flex items-center justify-between gap-2 p-2.5 text-2xs text-verdict-warn">
            <span>
              {stream.state === 'idle'
                ? 'Stream idle: no events for 45 s. Dots already on the map stay; a silent socket is reconnected automatically.'
                : 'Stream closed: reconnecting with backoff…'}
            </span>
            <Button variant="outline" size="xs" onClick={stream.restart}>
              Reconnect
            </Button>
          </div>
        ) : null}
        {!snap.isPending && !snap.isError && items.length === 0 && markers.length === 0 ? (
          <div className="kk-panel mt-2 flex flex-wrap items-center justify-between gap-2 p-3 text-sm text-muted">
            <p className="min-w-0 flex-1">
              No geocoded signals match these filters yet. {snap.data?.note ?? 'Nothing has been collected into this window.'}
            </p>
            <Button
              variant="outline"
              size="xs"
              onClick={() => {
                setPlatform('all');
                setSignalType('all');
                setMinScore(0);
                setHours(24);
              }}
            >
              Reset filters
            </Button>
          </div>
        ) : null}

        {/* ticker: the newest live dots */}
        {ticker.length > 0 ? (
          <ol className="kk-panel mt-2 max-h-28 space-y-1 overflow-y-auto p-2 text-2xs" aria-label="Live signal ticker">
            {ticker.map((dot) => {
              const capturedAt = toEpochMs(dot.captured_at);
              return (
                <li key={dot.signal_id} className="flex items-center gap-2 text-muted">
                  <span aria-hidden className="size-1.5 shrink-0 rounded-full" style={{ background: TYPE_COLOR[dot.signal_type] ?? '#C9A227' }} />
                  <span className="truncate">
                    {dot.signal_type} · {dot.platform} · {dot.name || 'Unnamed'} · score {dot.score}
                  </span>
                  <span className="kk-num ml-auto shrink-0 text-faint">{capturedAt ? ago(new Date(capturedAt).toISOString()) : 'just now'}</span>
                </li>
              );
            })}
          </ol>
        ) : null}

        {/* popover: bottom sheet on mobile, floating card on desktop */}
        {selected ? (
          <aside
            ref={sheetRef}
            tabIndex={-1}
            className="kk-sheet fixed inset-x-0 bottom-0 z-40 max-h-[72dvh] overflow-y-auto rounded-t-2xl border kk-hairline bg-obsidian-900/95 p-4 pb-[max(1rem,env(safe-area-inset-bottom))] backdrop-blur-md lg:absolute lg:inset-x-auto lg:bottom-auto lg:right-3 lg:top-3 lg:w-[23rem] lg:rounded-2xl lg:pb-4"
            role="dialog"
            aria-modal="false"
            aria-label="Selected signal"
          >
            <div className="mb-2 flex items-start justify-between gap-2">
              <div className="min-w-0">
                <p className="kk-label">
                  {selected.signal_type} · {selected.platform}
                </p>
                <h2 className="truncate text-base font-medium text-parchment">{selected.name || selected.company || 'Unnamed lead'}</h2>
                {selected.company ? <p className="truncate text-2xs text-muted">{selected.company}</p> : null}
                {selected.city || selected.state ? (
                  <p className="truncate text-2xs text-muted">{[selected.city, selected.state].filter(Boolean).join(', ')}</p>
                ) : null}
              </div>
              <Button variant="quiet" size="xs" icon={<X className="size-3.5" aria-hidden />} onClick={() => setSelected(null)} className="min-h-11 min-w-11 justify-center lg:min-h-0 lg:min-w-0">
                Close
              </Button>
            </div>
            <dl className="mt-3 grid grid-cols-2 gap-2 text-2xs">
              <div>
                <dt className="kk-label">Score</dt>
                <dd className="kk-num text-parchment">{selected.score}</dd>
              </div>
              <div>
                <dt className="kk-label">PIN</dt>
                <dd className="kk-num text-parchment">{selected.pin_code ?? '—'}</dd>
              </div>
              {selectedPosition?.ok ? (
                <div className="col-span-2">
                  <dt className="kk-label">Coordinates</dt>
                  <dd className="kk-num text-parchment">
                    {selectedPosition.lat.toFixed(4)}, {selectedPosition.lng.toFixed(4)}
                  </dd>
                </div>
              ) : null}
              {selected.phone ? (
                <div>
                  <dt className="kk-label">Phone</dt>
                  <dd className="kk-num text-parchment">{selected.phone}</dd>
                </div>
              ) : null}
              {selected.email ? (
                <div className="min-w-0">
                  <dt className="kk-label">Email</dt>
                  <dd className="truncate text-parchment">{selected.email}</dd>
                </div>
              ) : null}
            </dl>
            {selectedPosition?.ok && selectedPosition.approximate ? (
              <p className="mt-2 text-2xs text-verdict-warn">
                Approximate · pinned to {selectedPosition.label ?? 'the city centre'}; the platform record carried no usable coordinates.
              </p>
            ) : null}
            {selectedPosition && !selectedPosition.ok ? (
              <p className="mt-2 text-2xs text-verdict-no">No mappable location for this signal ({selectedPosition.reason.replaceAll('-', ' ')}).</p>
            ) : null}
            {selected.signal_text ? (
              <p className="mt-3 max-h-28 overflow-y-auto rounded-[var(--radius-sm)] bg-obsidian-950/70 p-2 text-xs text-parchment-dim">{selected.signal_text}</p>
            ) : null}
            {selected.extracted_summary ? <p className="mt-2 text-2xs text-gold-300">{selected.extracted_summary}</p> : null}
            <div className="mt-3 flex flex-wrap gap-1.5">
              <a
                className="ux-tap inline-flex min-h-9 items-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline px-2.5 py-1.5 text-2xs text-parchment hover:border-gold-600"
                href={`/leads?open=${encodeURIComponent(selected.entity_id)}`}
              >
                <ExternalLink className="size-3" aria-hidden /> Open lead
              </a>
              {selectedSourceUrl ? (
                <a
                  className="ux-tap inline-flex min-h-9 items-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline px-2.5 py-1.5 text-2xs text-parchment hover:border-gold-600"
                  href={selectedSourceUrl}
                  target="_blank"
                  rel="noreferrer noopener"
                >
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
        Snapshot refreshes every 60 s; live dots arrive over the {API_BASE}/stream/map stream (cap 50 blinking markers, older dots stay on the WebGL
        layer). Query window {hours}h. Same-city dots are offset deterministically by ≤0.008° so they never stack on one pixel.
      </p>
    </div>
  );
}
