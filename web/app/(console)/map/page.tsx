'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import maplibregl from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import {
  Activity,
  Ban,
  Building2,
  CheckCircle2,
  Copy,
  Crosshair,
  ExternalLink,
  Flame,
  Layers,
  LocateFixed,
  Mail,
  MessageCircle,
  Radar,
  RefreshCcw,
  RotateCcw,
  Search,
  ShieldCheck,
  Sparkles,
  Swords,
  X,
} from 'lucide-react';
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
  { key: 'all', label: 'All platforms' },
  { key: 'instagram', label: 'Instagram' },
  { key: 'facebook', label: 'Facebook' },
  { key: 'x', label: 'X' },
  { key: 'reddit', label: 'Reddit' },
  { key: 'quora', label: 'Quora' },
  { key: 'telegram', label: 'Telegram' },
  { key: 'youtube', label: 'YouTube' },
  { key: 'gbp', label: 'Google Maps' },
  { key: 'maharera', label: 'MahaRERA' },
  { key: 'osm', label: 'OSM' },
  { key: 'trustpilot', label: 'Trustpilot' },
  { key: 'naukri', label: 'Naukri' },
  { key: 'indeed', label: 'Indeed' },
  { key: 'linkedin', label: 'LinkedIn' },
  { key: 'greenhouse', label: 'Greenhouse' },
  { key: 'lever', label: 'Lever' },
  { key: 'ashby', label: 'Ashby' },
];
const TYPES: { key: 'all' | 'comment' | 'review' | 'hiring'; label: string }[] = [
  { key: 'all', label: 'All signals' },
  { key: 'comment', label: 'Buyers / Comments' },
  { key: 'review', label: 'Pain & RERA' },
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

const CLUSTER_LAYERS = ['signals-cluster', 'signals-cluster-count', 'signals-point', 'signals-hit'];
const HEAT_LAYER_ID = 'signals-heat';
const HEAT_SOURCE_ID = 'signals-heat-src';

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function isVastuOrRera(dot: MapSignal): boolean {
  if (dot.signal_kind === 'rera_project' || dot.signal_kind === 'osm_construction') return true;
  if (dot.family && /vastu|real_estate|rera|construction/i.test(dot.family)) return true;
  return false;
}

function derivePulseTier(dot: MapSignal): 'sonar' | 'pulse' | 'static' {
  if (dot.pulse_tier === 'sonar' || dot.pulse_tier === 'pulse' || dot.pulse_tier === 'static') {
    return dot.pulse_tier;
  }
  const ms = toEpochMs(dot.captured_at);
  if (!ms) return 'static';
  const ageMs = Math.max(0, Date.now() - ms);
  if (ageMs <= 15 * 60_000) return 'sonar';
  if (ageMs <= 4 * 60 * 60_000) return 'pulse';
  return 'static';
}

function dotAccentColor(dot: MapSignal): string {
  if (isVastuOrRera(dot)) return '#14B8A6';
  if (dot.signal_type === 'review' || dot.signal_kind === 'gbp_pain_review') return '#EF4444';
  if (dot.signal_type === 'hiring' || dot.signal_kind === 'ats_hiring') return '#38BDF8';
  return '#E5B84B';
}

function plainSourceLabel(dot: MapSignal): string {
  if (dot.source_label) return dot.source_label;
  if (dot.signal_kind === 'rera_project') return 'RERA New Project';
  if (dot.signal_kind === 'company_launch') return 'New Company Launch';
  if (dot.signal_kind === 'osm_construction') return 'Active Construction Site';
  if (dot.signal_kind === 'gbp_pain_review') return 'Low-Rating Pain Lead';
  if (dot.signal_kind === 'ats_hiring') return 'Active Company Hiring';
  if (dot.signal_type === 'review') return 'Pain Review';
  if (dot.signal_type === 'hiring') return 'Hiring Signal';
  return 'Buyer Comment';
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
    properties: {
      signal_id: dot.signal_id,
      signal_type: dot.signal_type,
      signal_kind: dot.signal_kind || '',
      is_vastu: isVastuOrRera(dot) ? 1 : 0,
      is_dual_gold: dot.contact_tier === 'DUAL_GOLD' ? 1 : 0,
      is_hot: dot.urgency === 'HOT' ? 1 : 0,
      score: dot.score,
      approx: position.approximate ? 1 : 0,
      position_source: position.source,
    },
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
 * (Re)builds the WebGL heatmap layer independently so Heatmap & Clusters can be combined cleanly.
 */
function syncHeatmapLayer(map: maplibregl.Map, visible: boolean, data: GeoJSON.FeatureCollection): void {
  const existingSource = map.getSource(HEAT_SOURCE_ID);
  if (existingSource instanceof maplibregl.GeoJSONSource) {
    existingSource.setData(data);
  } else {
    map.addSource(HEAT_SOURCE_ID, { type: 'geojson', data });
  }
  const hasLayer = Boolean(map.getLayer(HEAT_LAYER_ID));
  if (!visible) {
    if (hasLayer) map.setLayoutProperty(HEAT_LAYER_ID, 'visibility', 'none');
    return;
  }
  if (hasLayer) {
    map.setLayoutProperty(HEAT_LAYER_ID, 'visibility', 'visible');
    return;
  }
  const beforeId = map.getLayer('signals-cluster') ? 'signals-cluster' : undefined;
  map.addLayer(
    {
      id: HEAT_LAYER_ID,
      type: 'heatmap',
      source: HEAT_SOURCE_ID,
      maxzoom: 12,
      paint: {
        'heatmap-weight': [
          'interpolate',
          ['linear'],
          ['coalesce', ['get', 'score'], 50],
          0,
          0.2,
          60,
          0.55,
          90,
          1.0,
        ],
        'heatmap-intensity': ['interpolate', ['linear'], ['zoom'], 3, 0.85, 8, 1.5, 11, 2.0],
        'heatmap-color': [
          'interpolate',
          ['linear'],
          ['heatmap-density'],
          0,
          'rgba(2, 4, 10, 0)',
          0.2,
          'rgba(20, 184, 166, 0.32)',
          0.48,
          'rgba(229, 184, 75, 0.58)',
          0.75,
          'rgba(245, 158, 11, 0.78)',
          1,
          'rgba(239, 68, 68, 0.92)',
        ],
        'heatmap-radius': ['interpolate', ['linear'], ['zoom'], 3, 18, 7, 30, 11, 42],
        'heatmap-opacity': ['interpolate', ['linear'], ['zoom'], 3, 0.82, 10, 0.55, 12, 0.0],
      },
    },
    beforeId,
  );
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
    clusterRadius: 46,
    clusterMaxZoom: 9,
  });
  map.addLayer({
    id: 'signals-cluster',
    type: 'circle',
    source: 'signals',
    filter: ['has', 'point_count'],
    paint: {
      'circle-color': ['step', ['get', 'point_count'], '#14B8A6', 8, '#E5B84B', 40, '#EF4444'],
      'circle-radius': ['step', ['get', 'point_count'], 14, 8, 20, 40, 27, 120, 34],
      'circle-opacity': 0.86,
      'circle-stroke-color': 'rgba(255, 243, 196, 0.45)',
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
    paint: { 'text-color': palette.obsidian950 },
  });
  map.addLayer({
    id: 'signals-point',
    type: 'circle',
    source: 'signals',
    filter: ['!', ['has', 'point_count']],
    paint: {
      'circle-color': [
        'case',
        ['==', ['get', 'is_vastu'], 1],
        '#14B8A6',
        ['match', ['get', 'signal_type'], 'review', '#EF4444', 'hiring', '#38BDF8', '#E5B84B'],
      ],
      'circle-radius': [
        'interpolate',
        ['linear'],
        ['zoom'],
        3,
        ['case', ['==', ['get', 'is_dual_gold'], 1], 5.0, 3.5],
        8,
        ['case', ['==', ['get', 'is_dual_gold'], 1], 7.5, 5.5],
        14,
        ['case', ['==', ['get', 'is_dual_gold'], 1], 11.0, 8.5],
      ],
      'circle-opacity': 0.9,
      'circle-blur': 0.05,
      'circle-stroke-color': [
        'case',
        ['==', ['get', 'approx'], 1],
        palette.warn,
        ['==', ['get', 'is_dual_gold'], 1],
        '#FFF3C4',
        palette.obsidian950,
      ],
      'circle-stroke-width': [
        'case',
        ['==', ['get', 'approx'], 1],
        2,
        ['==', ['get', 'is_dual_gold'], 1],
        1.8,
        1.1,
      ],
    },
  });
  // Invisible, larger target so a 4 px dot is still tappable on a phone.
  map.addLayer({
    id: 'signals-hit',
    type: 'circle',
    source: 'signals',
    filter: ['!', ['has', 'point_count']],
    paint: {
      'circle-radius': ['interpolate', ['linear'], ['zoom'], 3, 11, 10, 15, 16, 19],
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
      { id: 'bharatmap-glow-outer', color: '#E5B84B', width: 10, opacity: 0.11, blur: 7 },
      { id: 'bharatmap-glow-inner', color: '#E5B84B', width: 4.5, opacity: 0.28, blur: 2.5 },
      { id: 'bharatmap-core', color: '#F6E2A1', width: 1.35, opacity: 0.92, blur: 0 },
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

function pill(active: boolean, tone: 'gold' | 'teal' = 'gold'): string {
  return clsx(
    'ux-tap ux-press shrink-0 rounded-full border px-3 py-1.5 text-2xs transition-colors min-h-9 inline-flex items-center gap-1',
    active
      ? tone === 'teal'
        ? 'border-[#14B8A6]/70 bg-[#14B8A6]/15 text-[#5EEAD4]'
        : 'border-gold-600/80 bg-gold-500/18 text-gold-300'
      : 'kk-hairline text-muted hover:text-parchment',
  );
}

interface KpiCardProps {
  label: string;
  value: number;
  hint: string;
  accent?: 'gold' | 'teal' | 'red' | 'blue' | 'default';
  icon: React.ReactNode;
}

function KpiCard({ label, value, hint, accent = 'default', icon }: KpiCardProps) {
  const accentClass =
    accent === 'gold'
      ? 'text-[#F6D365] border-[#E5B84B]/30 bg-[#E5B84B]/[0.06]'
      : accent === 'teal'
        ? 'text-[#5EEAD4] border-[#14B8A6]/30 bg-[#14B8A6]/[0.06]'
        : accent === 'red'
          ? 'text-[#FCA5A5] border-[#EF4444]/30 bg-[#EF4444]/[0.06]'
          : accent === 'blue'
            ? 'text-[#7DD3FC] border-[#38BDF8]/30 bg-[#38BDF8]/[0.06]'
            : 'text-parchment border-obsidian-700 bg-obsidian-900/70';
  return (
    <div className={clsx('rounded-[var(--radius-md)] border px-2.5 py-2 transition-colors', accentClass)}>
      <div className="flex items-center justify-between gap-1">
        <span className="text-[10px] font-semibold uppercase tracking-[0.08em] text-muted truncate">{label}</span>
        <span className="shrink-0 opacity-85" aria-hidden>
          {icon}
        </span>
      </div>
      <p className="kk-num mt-0.5 text-lg font-semibold leading-tight">{num(value)}</p>
      <p className="truncate text-[10px] text-faint">{hint}</p>
    </div>
  );
}

export default function SignalMapPage() {
  const [platform, setPlatform] = useState('all');
  const [signalType, setSignalType] = useState<'all' | 'comment' | 'review' | 'hiring'>('all');
  const [hours, setHours] = useState(24);
  const [minScore, setMinScore] = useState(0);
  const [strictBoth, setStrictBoth] = useState(false);
  const [searchText, setSearchText] = useState('');
  const [autoFly, setAutoFly] = useState(false);
  const [clusters, setClusters] = useState(true);
  const [heatmap, setHeatmap] = useState(false);
  const [radarSweep, setRadarSweep] = useState(true);
  const [legendOpen, setLegendOpen] = useState(true);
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

  const filters = useMemo<MapFilters>(
    () => ({ platform, signalType, minScore, strictBoth }),
    [platform, signalType, minScore, strictBoth],
  );
  const filtersKey = `${filters.platform}|${filters.signalType}|${filters.minScore}|${Boolean(filters.strictBoth)}`;

  const snapshotQuery = useMemo(
    () => ({
      platform: platform === 'all' ? undefined : platform,
      signal_type: signalType === 'all' ? undefined : signalType,
      hours,
      min_score: minScore || undefined,
      strict_both: strictBoth || undefined,
      limit: 800,
    }),
    [platform, signalType, hours, minScore, strictBoth],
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

  const normalizedQuery = searchText.trim().toLowerCase();
  const matchesSearch = useCallback(
    (dot: MapSignal): boolean => {
      if (!normalizedQuery) return true;
      const haystack = [
        dot.name,
        dot.company,
        dot.city,
        dot.state,
        dot.pin_code,
        dot.source_label,
        dot.scenario_id,
        dot.scenario_label,
        dot.platform,
        dot.signal_text,
      ]
        .filter(Boolean)
        .join(' ')
        .toLowerCase();
      return haystack.includes(normalizedQuery);
    },
    [normalizedQuery],
  );

  /* Every dot that should be painted, deduped by signal id across snapshot + live layers. */
  const merged = useMemo(() => {
    const byId = new Map<string, MapSignal>();
    for (const dot of history) byId.set(dot.signal_id, dot);
    for (const dot of markers) byId.set(dot.signal_id, dot);
    for (const dot of items) byId.set(dot.signal_id, dot);
    const list = Array.from(byId.values());
    return normalizedQuery ? list.filter(matchesSearch) : list;
  }, [items, markers, history, normalizedQuery, matchesSearch]);

  const visibleMarkers = useMemo(
    () => (normalizedQuery ? markers.filter(matchesSearch) : markers),
    [markers, normalizedQuery, matchesSearch],
  );

  /* Live ticker sorted newest first (capped to 30 interactive items). */
  const feedItems = useMemo(() => {
    return [...merged]
      .sort((a, b) => (toEpochMs(b.captured_at) ?? 0) - (toEpochMs(a.captured_at) ?? 0))
      .slice(0, 30);
  }, [merged]);

  /* Telemetry KPIs: merge snapshot stats with any newer live dots arriving via SSE. */
  const telemetry = useMemo(() => {
    const s = snap.data?.stats;
    if (s && markers.length === 0 && !normalizedQuery) {
      return {
        dualGold: s.dual_gold ?? 0,
        singleReady: s.single_ready ?? 0,
        hot: s.hot ?? 0,
        active15m: s.active_15m ?? 0,
        reraLaunches: (s.rera ?? 0) + (s.launches ?? 0),
        deepEnriched: s.deep_enriched ?? 0,
      };
    }
    let dualGold = 0;
    let singleReady = 0;
    let hot = 0;
    let active15m = 0;
    let reraLaunches = 0;
    let deepEnriched = 0;
    for (const dot of merged) {
      if (dot.contact_tier === 'DUAL_GOLD') dualGold += 1;
      else if (dot.contact_tier === 'SINGLE_READY') singleReady += 1;
      if (dot.urgency === 'HOT') hot += 1;
      if (derivePulseTier(dot) === 'sonar') active15m += 1;
      if (dot.signal_kind === 'rera_project' || dot.signal_kind === 'company_launch') reraLaunches += 1;
      if ((dot.enrichment_stage ?? 0) >= 3) deepEnriched += 1;
    }
    return { dualGold, singleReady, hot, active15m, reraLaunches, deepEnriched };
  }, [snap.data?.stats, markers.length, normalizedQuery, merged]);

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

  /* ---- Layer A + clusters + heatmap: one effect owns the sources so toggles never race ---- */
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
    syncHeatmapLayer(map, heatmap, featureCollection);
  }, [featureCollection, clusters, heatmap, mapPhase]);

  /* ---- Layer B: ≤50 HTML markers, decluttered in pixel space ---- */
  const layoutMarkers = useCallback(() => {
    const map = mapRef.current;
    if (!map) return;
    const candidates: { id: string; lat: number; lng: number; dot: MapSignal; approximate: boolean }[] = [];
    for (const dot of visibleMarkers) {
      const position = dotPosition(dot);
      if (!position.ok) continue;
      candidates.push({ id: dot.signal_id, lat: position.lat, lng: position.lng, dot, approximate: position.approximate });
    }
    const spread = declutterPositions(candidates, viewportOf(map), 22);
    const spreadById = new Map(spread.map((point) => [point.id, point]));
    const alive = new Set<string>();

    for (const candidate of candidates) {
      alive.add(candidate.id);
      const placed = spreadById.get(candidate.id);
      if (!placed) continue;
      markerDotsRef.current.set(candidate.id, candidate.dot);
      const d = candidate.dot;
      const isDual = d.contact_tier === 'DUAL_GOLD';
      const pulse = derivePulseTier(d);
      const variantClass = isVastuOrRera(d)
        ? 'kk-live-vastu'
        : d.signal_type === 'review' || d.signal_kind === 'gbp_pain_review'
          ? 'kk-live-review'
          : d.signal_type === 'hiring' || d.signal_kind === 'ats_hiring'
            ? 'kk-live-hiring'
            : '';
      const className = [
        'kk-live-dot',
        isDual ? 'kk-live-dot--dual-gold' : '',
        variantClass,
        `kk-pulse-${pulse}`,
        candidate.approximate ? 'kk-live-dot--approx' : '',
      ]
        .filter(Boolean)
        .join(' ');
      const label = `${plainSourceLabel(d)} · ${d.contact_badge ?? d.contact_tier ?? 'Contactable'}${candidate.approximate ? ' (approximate location)' : ''}`;

      let marker = markersRef.current.get(candidate.id);
      if (!marker) {
        const el = document.createElement('button');
        el.type = 'button';
        el.className = `${className} kk-live-dot--enter`;
        el.setAttribute('aria-label', label);
        el.addEventListener('click', (event) => {
          event.stopPropagation();
          const current = markerDotsRef.current.get(candidate.id);
          if (!current) return;
          select(current);
          const pos = dotPosition(current);
          if (pos.ok && mapRef.current) {
            openSignalPopup(mapRef.current, current, [pos.lng, pos.lat], popupRef);
          }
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
  }, [visibleMarkers, select]);

  useEffect(() => {
    layoutMarkersRef.current = layoutMarkers;
    if (mapPhase === 'ready') layoutMarkers();
  }, [layoutMarkers, mapPhase]);

  /* ---- auto-fly: reacts to the newest dot without ever reconnecting the stream ---- */
  const lastFlownRef = useRef<string | null>(null);
  useEffect(() => {
    const newest = visibleMarkers[0];
    const map = mapRef.current;
    if (!autoFly || !newest || !map || mapPhase !== 'ready') return;
    if (lastFlownRef.current === newest.signal_id) return;
    lastFlownRef.current = newest.signal_id;
    const position = dotPosition(newest);
    if (!position.ok) return;
    map.flyTo({
      center: [position.lng, position.lat],
      zoom: Math.max(map.getZoom(), 6.8),
      duration: prefersReducedMotion() ? 0 : 900,
      essential: true,
    });
  }, [autoFly, visibleMarkers, mapPhase]);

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

  const flyToDot = useCallback(
    (dot: MapSignal) => {
      select(dot);
      const map = mapRef.current;
      const position = dotPosition(dot);
      if (!map || !position.ok) return;
      map.flyTo({
        center: [position.lng, position.lat],
        zoom: Math.max(map.getZoom(), 9.2),
        duration: prefersReducedMotion() ? 0 : 750,
        essential: true,
      });
      if (mapPhase === 'ready') {
        openSignalPopup(map, dot, [position.lng, position.lat], popupRef);
      }
    },
    [mapPhase, select],
  );

  const focusLatest = useCallback(() => {
    const newest = visibleMarkers[0] ?? feedItems[0];
    if (!newest) {
      resetView();
      return;
    }
    flyToDot(newest);
  }, [visibleMarkers, feedItems, resetView, flyToDot]);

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

  const copyText = async (text: string, title: string) => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      pushToast({ id: `map-copy-${Date.now()}`, tone: 'good', title });
    } catch {
      pushToast({ id: `map-copy-${Date.now()}`, tone: 'warn', title: 'Clipboard is unavailable in this browser' });
    }
  };

  const copyContact = async () => {
    if (!selected) return;
    const text = [selected.phone, selected.email].filter(Boolean).join(' · ');
    await copyText(text, 'Contact copied');
  };

  const selectedPosition = selected ? dotPosition(selected) : null;
  const selectedSourceUrl = selected ? safeHttpUrl(selected.source_url) : null;
  const selectedWaReady = Boolean(selected?.wa_ready && selected?.phone);
  const selectedEmailReady = Boolean(selected?.email_ready && selected?.email);
  const selectedPulse = selected ? derivePulseTier(selected) : 'static';
  const streamLabel =
    stream.state === 'open'
      ? 'LIVE'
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
        blurb="Live contactable buyer demand across India. Only verified Email and/or WhatsApp leads ever blink on this radar."
        meta={
          <span className="inline-flex items-center gap-1.5 rounded-full border border-obsidian-700 bg-obsidian-900/80 px-2.5 py-1 text-2xs text-parchment-dim">
            <span
              aria-hidden
              className={clsx('size-2 rounded-full', stream.state === 'open' && 'animate-[var(--animate-breathe)]')}
              style={{ background: streamColor }}
            />
            <span className="font-semibold tracking-wider" style={{ color: streamColor }}>
              {streamLabel}
            </span>
            <span className="text-faint">·</span>
            <span className="kk-num">{num(merged.length)}</span>
            <span className="text-muted">on map</span>
          </span>
        }
      />

      {/* Telemetry KPI strip */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6" role="region" aria-label="Live map telemetry">
        <KpiCard
          label="Dual Gold"
          value={telemetry.dualGold}
          hint="Email + WA verified"
          accent="gold"
          icon={<ShieldCheck className="size-3.5" />}
        />
        <KpiCard
          label="Single Ready"
          value={telemetry.singleReady}
          hint="Email OR WA ready"
          accent="teal"
          icon={<CheckCircle2 className="size-3.5" />}
        />
        <KpiCard
          label="Hot Demand"
          value={telemetry.hot}
          hint="High buyer intent"
          accent="red"
          icon={<Flame className="size-3.5" />}
        />
        <KpiCard
          label="Active <15m"
          value={telemetry.active15m}
          hint="Sonar pulse wave"
          accent="gold"
          icon={<Activity className="size-3.5" />}
        />
        <KpiCard
          label="RERA / New"
          value={telemetry.reraLaunches}
          hint="Projects & launches"
          accent="teal"
          icon={<Building2 className="size-3.5" />}
        />
        <KpiCard
          label="8-Hop Proof"
          value={telemetry.deepEnriched}
          hint="Deep enriched leads"
          accent="blue"
          icon={<Sparkles className="size-3.5" />}
        />
      </div>

      {/* Filters & visual layer controls */}
      <div className="kk-panel space-y-2 p-2.5">
        <div className="-mx-1 flex gap-1.5 overflow-x-auto px-1 pb-0.5" role="group" aria-label="Platform">
          {PLATFORMS.map((p) => (
            <button key={p.key} type="button" className={pill(platform === p.key)} aria-pressed={platform === p.key} onClick={() => setPlatform(p.key)}>
              {p.label}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="Signal type">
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
        </div>

        <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
          <label className="relative min-w-[12rem] flex-1 sm:max-w-xs">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-faint" aria-hidden />
            <input
              type="search"
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              placeholder="Search city, name, scenario…"
              className="min-h-9 w-full rounded-full border kk-hairline bg-obsidian-950/75 pl-8 pr-3 text-2xs text-parchment placeholder:text-faint focus:border-gold-600 focus:outline-none"
              aria-label="Filter visible signals by city, name, or scenario"
            />
          </label>

          <button
            type="button"
            className={pill(strictBoth, 'gold')}
            aria-pressed={strictBoth}
            onClick={() => setStrictBoth((v) => !v)}
            title="Show only leads with both verified Email and WhatsApp"
          >
            <ShieldCheck className="size-3" aria-hidden /> Strict: Email + WA Both
          </button>

          <div className="ml-auto flex flex-wrap gap-1.5">
            <button type="button" className={pill(clusters, 'teal')} aria-pressed={clusters} onClick={() => setClusters((v) => !v)}>
              <Layers className="size-3" aria-hidden /> Clusters
            </button>
            <button type="button" className={pill(heatmap, 'gold')} aria-pressed={heatmap} onClick={() => setHeatmap((v) => !v)}>
              <Flame className="size-3" aria-hidden /> Heatmap
            </button>
            <button type="button" className={pill(radarSweep, 'gold')} aria-pressed={radarSweep} onClick={() => setRadarSweep((v) => !v)}>
              <Radar className="size-3" aria-hidden /> Sweep
            </button>
            <button type="button" className={pill(autoFly, 'teal')} aria-pressed={autoFly} onClick={() => setAutoFly((v) => !v)}>
              <Crosshair className="size-3" aria-hidden /> Auto-fly
            </button>
          </div>
        </div>
      </div>

      {/* Main split layout: animated radar map + interactive live signal rail */}
      <div className="grid gap-3 lg:grid-cols-[minmax(0,1fr)_21rem]">
        <div className="relative min-w-0">
          <div className="kk-map-frame">
            <div
              ref={containerRef}
              className="h-[64dvh] min-h-[360px] w-full overflow-hidden bg-obsidian-950 lg:h-[72dvh]"
              role="region"
              aria-label="Live signal map of India"
            />
            {mapPhase === 'ready' && radarSweep ? <div className="kk-radar-sweep" aria-hidden /> : null}
            <div className="kk-map-vignette" aria-hidden />
          </div>

          {/* Floating controls */}
          <div className="absolute left-3 top-3 z-10 flex items-center gap-1.5">
            <button type="button" className="kk-map-control" onClick={resetView} aria-label="Reset to the India view" title="Reset view">
              <RotateCcw className="size-4" aria-hidden />
            </button>
            <button type="button" className="kk-map-control" onClick={focusLatest} aria-label="Focus the latest signal" title="Focus latest">
              <LocateFixed className="size-4" aria-hidden />
            </button>
            <span className="hidden rounded-[var(--radius-md)] border border-obsidian-700/80 bg-obsidian-950/85 px-2.5 py-2 text-[10px] font-medium uppercase tracking-[0.08em] text-parchment-dim backdrop-blur-md sm:inline-flex sm:items-center sm:gap-1.5">
              <span className="size-1.5 rounded-full" style={{ background: streamColor }} aria-hidden />
              {strictBoth ? 'Gold-Only Mode' : 'All Contactable'}
            </span>
          </div>

          {/* Plain-English legend (toggleable so mobile stays clean) */}
          {mapPhase === 'ready' ? (
            <div className="absolute bottom-3 left-3 z-10 max-w-[18rem] rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/88 text-2xs text-parchment-dim backdrop-blur-md">
              <button
                type="button"
                onClick={() => setLegendOpen((v) => !v)}
                className="flex w-full items-center justify-between gap-3 px-2.5 py-1.5 text-[10px] font-semibold uppercase tracking-[0.08em] text-gold-300"
                aria-expanded={legendOpen}
              >
                <span>Map Key</span>
                <span className="text-faint">{legendOpen ? 'Hide' : 'Show'}</span>
              </button>
              {legendOpen ? (
                <div className="space-y-1.5 border-t kk-hairline px-2.5 py-2">
                  <div className="flex items-center gap-2">
                    <span className="size-3 shrink-0 rounded-full border-2 border-[#FFF3C4] bg-[#E5B84B] shadow-[0_0_8px_rgba(229,184,75,0.8)]" aria-hidden />
                    <span>Double-ring gold: Email + WA ready</span>
                  </div>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span className="inline-flex items-center gap-1.5">
                      <span className="size-2.5 rounded-full bg-[#14B8A6]" aria-hidden /> Vastu / RERA / Site
                    </span>
                    <span className="inline-flex items-center gap-1.5">
                      <span className="size-2.5 rounded-full bg-[#EF4444]" aria-hidden /> 1–3★ Pain Review
                    </span>
                    <span className="inline-flex items-center gap-1.5">
                      <span className="size-2.5 rounded-[3px] bg-[#38BDF8]" aria-hidden /> Active Hiring
                    </span>
                  </div>
                  <div className="flex items-center gap-2 text-faint">
                    <span className="size-2.5 shrink-0 rounded-full border border-[#E5B84B] bg-[#E5B84B]/20" aria-hidden />
                    <span>Fast wave = Last 15 min · Slow = Last 4 hrs</span>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="size-2.5 shrink-0 rounded-full border-2 border-dashed border-verdict-warn" aria-hidden />
                    <span className="text-muted">Dashed border = City-center approximate</span>
                  </div>
                  <p className={borderState === 'applied' ? 'text-faint' : 'text-verdict-warn'}>
                    {borderState === 'applied'
                      ? 'Borders: bharatmap Survey of India overlay'
                      : borderState === 'loading'
                        ? 'Loading India boundary overlay…'
                        : 'Boundary overlay unavailable — basemap borders only'}
                  </p>
                </div>
              ) : null}
            </div>
          ) : null}

          {mapPhase === 'mounting' ? (
            <div className="pointer-events-none absolute inset-0 z-10 grid place-items-center rounded-[var(--radius-lg)] bg-obsidian-950/75 text-sm text-muted">
              Loading live radar basemap…
            </div>
          ) : null}
          {mapPhase === 'failed' ? (
            <div className="absolute inset-0 z-10 grid place-content-center justify-items-center gap-2 rounded-[var(--radius-lg)] bg-obsidian-950/92 px-6 text-center">
              <p className="text-md text-parchment">The basemap did not load</p>
              <p className="max-w-sm text-sm text-muted">
                Nothing is wrong with your data: the live signals in the feed panel come straight from the gateway.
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
                  ? 'Stream idle: no events for 45 s. Dots already on the map stay; reconnecting automatically.'
                  : 'Stream closed: reconnecting with backoff…'}
              </span>
              <Button variant="outline" size="xs" onClick={stream.restart}>
                Reconnect
              </Button>
            </div>
          ) : null}
          {!snap.isPending && !snap.isError && merged.length === 0 ? (
            <div className="kk-panel mt-2 flex flex-wrap items-center justify-between gap-2 p-3 text-sm text-muted">
              <p className="min-w-0 flex-1">
                No contactable geocoded signals match these filters yet. {snap.data?.note ?? 'Try widening the time window or turning off Strict mode.'}
              </p>
              <Button
                variant="outline"
                size="xs"
                onClick={() => {
                  setPlatform('all');
                  setSignalType('all');
                  setMinScore(0);
                  setHours(24);
                  setStrictBoth(false);
                  setSearchText('');
                }}
              >
                Reset filters
              </Button>
            </div>
          ) : null}

          {/* Dossier drawer: bottom sheet on mobile, floating card on desktop */}
          {selected ? (
            <aside
              ref={sheetRef}
              tabIndex={-1}
              className="kk-sheet fixed inset-x-0 bottom-0 z-40 max-h-[78dvh] overflow-y-auto rounded-t-2xl border border-[#E5B84B]/30 bg-obsidian-900/97 p-4 pb-[max(1rem,env(safe-area-inset-bottom))] shadow-[0_24px_70px_-16px_rgba(0,0,0,0.95)] backdrop-blur-md lg:absolute lg:inset-x-auto lg:bottom-auto lg:right-3 lg:top-3 lg:max-h-[calc(72dvh-1.5rem)] lg:w-[24rem] lg:rounded-2xl lg:pb-4"
              role="dialog"
              aria-modal="false"
              aria-label="Selected signal dossier"
            >
              <div className="mb-2 flex items-start justify-between gap-2">
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-1">
                    {selected.contact_badge || selected.contact_tier ? (
                      <span
                        className={clsx(
                          'rounded-full border px-2 py-0.5 text-[9px] font-bold tracking-[0.06em]',
                          selected.contact_tier === 'DUAL_GOLD'
                            ? 'border-[#E5B84B]/60 bg-[#E5B84B]/16 text-[#F6D365]'
                            : 'border-[#14B8A6]/50 bg-[#14B8A6]/14 text-[#5EEAD4]',
                        )}
                      >
                        {selected.contact_badge ?? selected.contact_tier}
                      </span>
                    ) : null}
                    {selected.urgency ? (
                      <span
                        className={clsx(
                          'rounded-full border px-2 py-0.5 text-[9px] font-bold tracking-[0.06em]',
                          selected.urgency === 'HOT'
                            ? 'border-[#EF4444]/60 bg-[#EF4444]/18 text-[#FCA5A5]'
                            : selected.urgency === 'WARM'
                              ? 'border-[#E5B84B]/40 bg-[#E5B84B]/10 text-[#F6E2A1]'
                              : 'border-obsidian-600 bg-obsidian-800 text-muted',
                        )}
                      >
                        {selected.urgency}
                      </span>
                    ) : null}
                    {selectedPulse === 'sonar' ? (
                      <span className="rounded-full border border-[#14B8A6]/50 bg-[#14B8A6]/15 px-2 py-0.5 text-[9px] font-bold tracking-[0.06em] text-[#5EEAD4]">
                        &lt;15M LIVE
                      </span>
                    ) : null}
                  </div>
                  <p className="kk-label text-gold-300">
                    {plainSourceLabel(selected)} · {selected.platform}
                  </p>
                  <h2 className="truncate text-base font-semibold text-parchment">{selected.name || selected.company || 'Unnamed lead'}</h2>
                  {selected.company && selected.company !== selected.name ? (
                    <p className="truncate text-2xs text-muted">{selected.company}</p>
                  ) : null}
                  {selected.city || selected.state ? (
                    <p className="truncate text-2xs text-muted">{[selected.city, selected.state].filter(Boolean).join(', ')}</p>
                  ) : null}
                </div>
                <Button
                  variant="quiet"
                  size="xs"
                  icon={<X className="size-3.5" aria-hidden />}
                  onClick={() => setSelected(null)}
                  className="min-h-11 min-w-11 justify-center lg:min-h-0 lg:min-w-0"
                >
                  Close
                </Button>
              </div>

              {/* Scenario card */}
              {selected.scenario_label || selected.scenario_id ? (
                <div className="mt-2 rounded-[var(--radius-md)] border border-[#38BDF8]/30 bg-[#38BDF8]/[0.07] px-2.5 py-2 text-2xs">
                  <p className="text-[9px] font-semibold uppercase tracking-[0.08em] text-[#7DD3FC]">
                    Detected Scenario{selected.family ? ` · ${selected.family}` : ''}
                  </p>
                  <p className="mt-0.5 font-medium text-parchment">
                    {selected.scenario_id ? `${selected.scenario_id} · ` : ''}
                    {selected.scenario_label ?? 'Buyer intent matched'}
                  </p>
                </div>
              ) : null}

              <dl className="mt-3 grid grid-cols-2 gap-2 text-2xs">
                <div>
                  <dt className="kk-label">Score</dt>
                  <dd className="kk-num text-parchment">{selected.score}/100</dd>
                </div>
                <div>
                  <dt className="kk-label">PIN</dt>
                  <dd className="kk-num text-parchment">{selected.pin_code ?? '—'}</dd>
                </div>
                {selected.phone ? (
                  <div className="min-w-0">
                    <dt className="kk-label">WhatsApp / Phone</dt>
                    <dd className="kk-num truncate text-parchment">{selected.phone}</dd>
                  </div>
                ) : null}
                {selected.email ? (
                  <div className="min-w-0">
                    <dt className="kk-label">Email</dt>
                    <dd className="truncate text-parchment">{selected.email}</dd>
                  </div>
                ) : null}
                {selectedPosition?.ok ? (
                  <div className="col-span-2">
                    <dt className="kk-label">Coordinates</dt>
                    <dd className="kk-num text-muted">
                      {selectedPosition.lat.toFixed(4)}, {selectedPosition.lng.toFixed(4)}
                    </dd>
                  </div>
                ) : null}
              </dl>

              {/* 8-Hop verification proof chips */}
              {(selected.dns_mx !== undefined && selected.dns_mx !== null) ||
              (selected.holehe_hits ?? 0) > 0 ||
              selected.carrier ||
              (selected.identity_score ?? 0) > 0 ||
              (selected.enrichment_stage ?? 0) > 0 ? (
                <div className="mt-2.5 flex flex-wrap gap-1.5" aria-label="Verification proofs">
                  {selected.dns_mx !== undefined && selected.dns_mx !== null ? (
                    <span
                      className={clsx(
                        'rounded-full border px-2 py-0.5 text-[10px] font-medium',
                        selected.dns_mx
                          ? 'border-[#14B8A6]/45 bg-[#14B8A6]/12 text-[#5EEAD4]'
                          : 'border-obsidian-600 bg-obsidian-800 text-muted',
                      )}
                    >
                      {selected.dns_mx ? 'DNS MX OK' : 'No MX'}
                    </span>
                  ) : null}
                  {(selected.holehe_hits ?? 0) > 0 ? (
                    <span className="rounded-full border border-[#E5B84B]/45 bg-[#E5B84B]/12 px-2 py-0.5 text-[10px] font-medium text-[#F6D365]">
                      Holehe {selected.holehe_hits}x
                    </span>
                  ) : null}
                  {selected.carrier ? (
                    <span className="rounded-full border border-[#38BDF8]/40 bg-[#38BDF8]/12 px-2 py-0.5 text-[10px] font-medium text-[#7DD3FC]">
                      {selected.carrier}
                    </span>
                  ) : null}
                  {(selected.identity_score ?? 0) > 0 ? (
                    <span className="rounded-full border border-obsidian-600 bg-obsidian-800 px-2 py-0.5 text-[10px] font-medium text-parchment-dim">
                      ID {selected.identity_score}/100
                    </span>
                  ) : null}
                  {(selected.enrichment_stage ?? 0) > 0 ? (
                    <span className="rounded-full border border-obsidian-600 bg-obsidian-800 px-2 py-0.5 text-[10px] font-medium text-muted">
                      Stage {selected.enrichment_stage}
                    </span>
                  ) : null}
                </div>
              ) : null}

              {selectedPosition?.ok && selectedPosition.approximate ? (
                <p className="mt-2 text-2xs text-verdict-warn">
                  Approximate · pinned to {selectedPosition.label ?? 'the city centre'}; exact street pin was unavailable.
                </p>
              ) : null}
              {selectedPosition && !selectedPosition.ok ? (
                <p className="mt-2 text-2xs text-verdict-no">No mappable location ({selectedPosition.reason.replaceAll('-', ' ')}).</p>
              ) : null}

              {selected.signal_text ? (
                <p className="mt-2.5 max-h-24 overflow-y-auto rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950/80 p-2 text-xs leading-relaxed text-parchment-dim">
                  {selected.signal_text}
                </p>
              ) : null}
              {selected.extracted_summary ? <p className="mt-2 text-2xs text-gold-300">{selected.extracted_summary}</p> : null}

              {/* AI-suggested opener */}
              {selected.ai_opener ? (
                <div className="mt-2.5 rounded-[var(--radius-md)] border border-[#E5B84B]/35 bg-[#E5B84B]/[0.07] p-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1 text-[9px] font-semibold uppercase tracking-[0.08em] text-[#F6D365]">
                      <Sparkles className="size-3" aria-hidden /> AI Suggested Opener
                    </span>
                    <button
                      type="button"
                      onClick={() => void copyText(selected.ai_opener ?? '', 'AI opener copied')}
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium text-[#F6E2A1] hover:bg-[#E5B84B]/15"
                    >
                      <Copy className="size-3" aria-hidden /> Copy
                    </button>
                  </div>
                  <p className="mt-1 text-xs leading-relaxed text-parchment">{selected.ai_opener}</p>
                </div>
              ) : null}

              {/* Direct outreach row */}
              <div className="mt-3 grid grid-cols-2 gap-1.5">
                {selectedWaReady ? (
                  <a
                    href="/whatsapp"
                    onClick={() => {
                      if (selected.phone) {
                        void copyText(selected.phone, 'WhatsApp number copied for Zernio');
                      }
                    }}
                    className="ux-tap inline-flex min-h-9 items-center justify-center gap-1.5 rounded-[var(--radius-md)] border border-[#14B8A6]/55 bg-[#14B8A6]/15 px-2.5 py-1.5 text-2xs font-medium text-[#5EEAD4] hover:bg-[#14B8A6]/25"
                  >
                    <MessageCircle className="size-3.5" aria-hidden /> WhatsApp
                  </a>
                ) : (
                  <span
                    className="inline-flex min-h-9 items-center justify-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/40 px-2.5 py-1.5 text-2xs text-faint"
                    aria-disabled="true"
                  >
                    <MessageCircle className="size-3.5" aria-hidden /> No WA
                  </span>
                )}
                {selectedEmailReady ? (
                  <a
                    href={`mailto:${encodeURIComponent(selected.email ?? '')}`}
                    className="ux-tap inline-flex min-h-9 items-center justify-center gap-1.5 rounded-[var(--radius-md)] border border-[#E5B84B]/55 bg-[#E5B84B]/15 px-2.5 py-1.5 text-2xs font-medium text-[#F6D365] hover:bg-[#E5B84B]/25"
                  >
                    <Mail className="size-3.5" aria-hidden /> Email
                  </a>
                ) : (
                  <span
                    className="inline-flex min-h-9 items-center justify-center gap-1.5 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/40 px-2.5 py-1.5 text-2xs text-faint"
                    aria-disabled="true"
                  >
                    <Mail className="size-3.5" aria-hidden /> No Email
                  </span>
                )}
              </div>

              <div className="mt-2 flex flex-wrap gap-1.5">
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

        {/* Right rail on desktop (below map on mobile): interactive live signal feed */}
        <aside className="kk-panel flex max-h-[30rem] flex-col overflow-hidden lg:h-[72dvh] lg:max-h-none" aria-label="Live signal feed">
          <div className="flex items-center justify-between gap-2 border-b kk-hairline px-3 py-2.5">
            <div className="min-w-0">
              <p className="flex items-center gap-1.5 text-xs font-semibold text-parchment">
                <span
                  aria-hidden
                  className={clsx('size-2 rounded-full', stream.state === 'open' && 'animate-[var(--animate-breathe)]')}
                  style={{ background: streamColor }}
                />
                Live Signal Feed
              </p>
              <p className="text-[10px] text-faint">Click any lead to fly the map & open dossier</p>
            </div>
            <span className="kk-num shrink-0 rounded-full border kk-hairline bg-obsidian-950/70 px-2 py-0.5 text-[10px] text-muted">
              {feedItems.length}
            </span>
          </div>

          {feedItems.length === 0 ? (
            <div className="grid flex-1 place-items-center p-5 text-center text-xs text-muted">
              Waiting for contactable signals in this view…
            </div>
          ) : (
            <ol className="flex-1 divide-y divide-white/[0.05] overflow-y-auto">
              {feedItems.map((dot) => {
                const capturedAt = toEpochMs(dot.captured_at);
                const isSelected = selected?.signal_id === dot.signal_id;
                const isDual = dot.contact_tier === 'DUAL_GOLD';
                const pulse = derivePulseTier(dot);
                const accent = dotAccentColor(dot);
                const loc = [dot.city, dot.state].filter(Boolean).join(', ') || (dot.pin_code ? `PIN ${dot.pin_code}` : 'India');
                return (
                  <li key={dot.signal_id}>
                    <button
                      type="button"
                      onClick={() => flyToDot(dot)}
                      className={clsx(
                        'w-full px-3 py-2.5 text-left transition-colors hover:bg-white/[0.04]',
                        isSelected && 'bg-[#E5B84B]/[0.1] ring-1 ring-inset ring-[#E5B84B]/40',
                      )}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-1.5">
                          <span
                            aria-hidden
                            className={clsx(
                              'size-2 shrink-0 rounded-full',
                              pulse === 'sonar' && 'animate-[var(--animate-breathe)]',
                            )}
                            style={{ background: accent, boxShadow: isDual ? '0 0 8px rgba(229,184,75,0.85)' : undefined }}
                          />
                          <span
                            className={clsx(
                              'shrink-0 rounded-full border px-1.5 py-px text-[9px] font-bold tracking-[0.05em]',
                              isDual
                                ? 'border-[#E5B84B]/55 bg-[#E5B84B]/14 text-[#F6D365]'
                                : 'border-[#14B8A6]/45 bg-[#14B8A6]/12 text-[#5EEAD4]',
                            )}
                          >
                            {dot.contact_badge ?? (isDual ? 'DUAL GOLD' : 'READY')}
                          </span>
                          {dot.urgency === 'HOT' ? (
                            <span className="shrink-0 rounded-full border border-[#EF4444]/50 bg-[#EF4444]/15 px-1.5 py-px text-[9px] font-bold text-[#FCA5A5]">
                              HOT
                            </span>
                          ) : null}
                        </div>
                        <span className="kk-num shrink-0 text-[10px] text-faint">
                          {capturedAt ? ago(new Date(capturedAt).toISOString()) : 'now'}
                        </span>
                      </div>
                      <p className="mt-1 truncate text-xs font-medium text-parchment">{dot.name || dot.company || 'Unnamed lead'}</p>
                      <p className="truncate text-[10px] text-gold-300/90">{plainSourceLabel(dot)}</p>
                      {dot.scenario_label ? (
                        <p className="mt-0.5 truncate text-[10px] text-[#7DD3FC]">
                          {dot.scenario_id ? `${dot.scenario_id} · ` : ''}
                          {dot.scenario_label}
                        </p>
                      ) : null}
                      <div className="mt-1 flex items-center justify-between gap-2 text-[10px] text-muted">
                        <span className="truncate">{loc}</span>
                        <span className="kk-num shrink-0 text-parchment-dim">Score {dot.score}</span>
                      </div>
                    </button>
                  </li>
                );
              })}
            </ol>
          )}
        </aside>
      </div>

      <p className="text-2xs text-faint">
        Snapshot refreshes every 60 s; live dots stream over {API_BASE}/stream/map (cap 50 animated markers, overflow stays on the WebGL layer).
        Query window {hours}h. Same-city dots are deterministically offset by ≤0.008° so pins stay clickable.
      </p>
    </div>
  );
}
