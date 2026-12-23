'use client';

import { useEffect, useRef, useState } from 'react';
import maplibregl from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import { ArrowDown, ArrowUp, Minus } from 'lucide-react';
import type { MapPin } from '../types/api';
import { num } from '../lib/format';
import { palette } from '../lib/tokens';

const STYLE_URL = process.env.NEXT_PUBLIC_KALKI_MAP_STYLE || 'https://tiles.openfreemap.org/styles/dark';
const BORDER_URL = process.env.NEXT_PUBLIC_KALKI_BHARATMAP_URL || 'https://raw.githubusercontent.com/iam-sarbesrat/bharatmap-data/main/latest.geojson';
const INDIA_CENTER: [number, number] = [78.9, 22.6];
const INDIA_BOUNDS: [[number, number], [number, number]] = [[67.4, 6.2], [98.5, 38.0]];

export interface IndiaLiveRadarProps {
  pins: MapPin[];
  totalLive: number;
  windowMinutes: number;
  generatedAt: string | null;
  onSelect?: (pin: MapPin) => void;
}

/**
 * The signature surface: India at a glance, one circle per PIN code, sized by the consumers we hold
 * and lit by what moved in the last hour. The base style is a dark vector source; a border overlay is
 * painted on top of it because the commercial basemaps draw this boundary wrongly.
 */
export function IndiaLiveRadar({ pins, totalLive, windowMinutes, generatedAt, onSelect }: IndiaLiveRadarProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const selectRef = useRef(onSelect);
  selectRef.current = onSelect;
  const [phase, setPhase] = useState<'mounting' | 'ready' | 'failed'>('mounting');
  const [borderState, setBorderState] = useState<'loading' | 'applied' | 'unavailable'>('loading');

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    // A basemap is decoration for this screen; the PIN table beside it carries the same numbers,
    // so a blocked tile host must degrade rather than blank the page.
    let map: maplibregl.Map;
    try {
      map = new maplibregl.Map({
        container: host,
        style: STYLE_URL,
        center: INDIA_CENTER,
        zoom: 4.1,
        minZoom: 3.4,
        maxZoom: 12,
        maxBounds: [...INDIA_BOUNDS[0], ...INDIA_BOUNDS[1]] as [number, number, number, number],
        attributionControl: { compact: true },
        dragRotate: false,
        pitchWithRotate: false,
        renderWorldCopies: false,
        reduceMotion: window.matchMedia('(prefers-reduced-motion: reduce)').matches,
      });
    } catch {
      setPhase('failed');
      return;
    }
    mapRef.current = map;
    let dead = false;
    let loaded = false;
    const controller = new AbortController();
    let activePopup: maplibregl.Popup | null = null;

    map.touchZoomRotate.disableRotation();

    const loadTimer = setTimeout(() => {
      if (!dead && !loaded) setPhase('failed');
    }, 12_000);

    map.on('error', (event) => {
      if (dead || loaded) return;
      if (String((event as { error?: { message?: string } }).error?.message ?? '').includes('Style could not be loaded')) setPhase('failed');
    });

    map.once('load', () => {
      if (dead) return;
      loaded = true;
      clearTimeout(loadTimer);
      map.addSource('kalki-pins', {
        type: 'geojson',
        data: pinsToGeoJson(pins),
        cluster: true,
        clusterMaxZoom: 7,
        clusterRadius: 46,
      });
      map.addLayer({
        id: 'kalki-clusters',
        type: 'circle',
        source: 'kalki-pins',
        filter: ['has', 'point_count'],
        paint: {
          'circle-color': ['step', ['get', 'point_count'], palette.obsidian600, 8, palette.goldDeep, 40, palette.gold600, 160, palette.gold500],
          'circle-radius': ['step', ['get', 'point_count'], 13, 8, 18, 40, 25, 160, 33],
          'circle-stroke-color': palette.obsidian950,
          'circle-stroke-width': 1.5,
        },
      });
      map.addLayer({
        id: 'kalki-cluster-count',
        type: 'symbol',
        source: 'kalki-pins',
        filter: ['has', 'point_count'],
        layout: {
          'text-field': ['get', 'point_count_abbreviated'],
          'text-font': ['Noto Sans Regular'],
          'text-size': 12,
        },
        paint: { 'text-color': palette.parchment },
      });
      map.addLayer({
        id: 'kalki-pins',
        type: 'circle',
        source: 'kalki-pins',
        filter: ['!', ['has', 'point_count']],
        paint: {
          'circle-color': ['match', ['get', 'trend'], 'up', palette.yes, 'down', palette.no, palette.cool],
          'circle-radius': ['interpolate', ['linear'], ['get', 'consumers'], 0, 4, 400, 11, 4000, 20],
          'circle-opacity': 0.82,
          'circle-stroke-color': palette.obsidian950,
          'circle-stroke-width': 1,
        },
      });

      map.on('click', 'kalki-clusters', (event) => {
        const features = map.queryRenderedFeatures(event.point, { layers: ['kalki-clusters'] });
        const picked = features[0];
        if (!picked || picked.id === undefined) return;
        const source = map.getSource('kalki-pins');
        if (!(source instanceof maplibregl.GeoJSONSource)) return;
        const center = (picked.geometry as { coordinates?: [number, number] }).coordinates;
        if (!center) return;
        void source
          .getClusterExpansionZoom(picked.id as number)
          .then((zoom) => {
            if (dead || !mapRef.current) return;
            map.easeTo({ center, zoom, duration: prefersReducedMotion() ? 0 : 520 });
          })
          .catch(() => undefined);
      });

      map.on('click', 'kalki-pins', (event) => {
        const feature = event.features?.[0];
        if (!feature || feature.geometry.type !== 'Point') return;
        const props = feature.properties as unknown as MapPin;
        selectRef.current?.(props);
        // One popup at a time: repeated clicks must not pile DOM onto the map.
        activePopup?.remove();
        activePopup = new maplibregl.Popup({ closeButton: true, maxWidth: '20rem', className: 'kk-popup' })
          .setLngLat(feature.geometry.coordinates as [number, number])
          .setDOMContent(pinCard(props))
          .addTo(map);
      });

      map.on('mouseenter', 'kalki-pins', () => {
        map.getCanvas().style.cursor = 'pointer';
      });
      map.on('mouseleave', 'kalki-pins', () => {
        map.getCanvas().style.cursor = '';
      });
      setPhase('ready');
      void applyBorders(map, controller.signal).then((next) => {
        if (!dead) setBorderState(next);
      });
    });

    return () => {
      dead = true;
      clearTimeout(loadTimer);
      controller.abort();
      activePopup?.remove();
      activePopup = null;
      map.remove();
      mapRef.current = null;
    };
    // The map instance is built once; pins flow in through the data effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || phase !== 'ready') return;
    const source = map.getSource('kalki-pins');
    if (source instanceof maplibregl.GeoJSONSource) source.setData(pinsToGeoJson(pins));
  }, [pins, phase]);

  const ranked = [...pins].sort((a, b) => b.signals_1h - a.signals_1h);
  const hottest = ranked[0];

  return (
    <div className="space-y-3">
      <div className="kk-panel relative overflow-hidden">
        <div
          ref={hostRef}
          className="h-[clamp(20rem,48vh,34rem)] w-full bg-obsidian-950"
          role="img"
          aria-label={mapDescription(pins, totalLive, windowMinutes)}
        />
        {phase === 'mounting' ? (
          <div className="pointer-events-none absolute inset-0 grid place-items-center bg-obsidian-950/70 text-sm text-muted">Loading the basemap…</div>
        ) : null}
        {phase === 'failed' ? (
          <div className="absolute inset-0 grid place-content-center gap-1 bg-obsidian-950/92 px-6 text-center">
            <p className="text-md text-parchment">The basemap did not load</p>
            <p className="max-w-sm text-sm text-muted">
              Nothing is wrong with your data. The counts below are the same numbers the map paints, straight from the
              gateway.
            </p>
          </div>
        ) : null}
        {phase === 'ready' ? (
          <div className="pointer-events-none absolute bottom-9 left-3 flex flex-col gap-1 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/85 px-2.5 py-2 text-2xs text-parchment-dim">
            <LegendRow color={palette.yes} label="Rising this hour" />
            <LegendRow color={palette.cool} label="Steady" />
            <LegendRow color={palette.no} label="Cooling" />
            <span className="pt-1 text-muted">Circle size · consumers held in that PIN</span>
            <span className={borderState === 'applied' ? 'text-muted' : 'text-verdict-caution'}>
              {borderState === 'applied'
                ? 'Borders: bharatmap overlay'
                : borderState === 'loading'
                  ? 'Loading boundary overlay…'
                  : 'Boundary overlay unavailable — basemap borders only'}
            </span>
          </div>
        ) : null}
      </div>

      <ul className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {ranked.slice(0, 4).map((pin) => (
          <li key={pin.pin_code}>
            <button
              type="button"
              onClick={() => onSelect?.(pin)}
              className="kk-inset flex w-full items-center gap-2 px-3 py-2 text-left hover:border-gold-600"
            >
              {pin.trend === 'up' ? (
                <ArrowUp className="size-3.5 shrink-0 text-success" aria-hidden />
              ) : pin.trend === 'down' ? (
                <ArrowDown className="size-3.5 shrink-0 text-danger" aria-hidden />
              ) : (
                <Minus className="size-3.5 shrink-0 text-info" aria-hidden />
              )}
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm text-parchment">{pin.district}</span>
                <span className="kk-num block text-2xs text-muted">
                  {pin.pin_code} · {num(pin.consumers)} consumers
                </span>
              </span>
              <span className="kk-num text-2xs text-gold-300">{num(pin.signals_1h)}/h</span>
            </button>
          </li>
        ))}
        {ranked.length === 0 ? (
          <li className="col-span-full text-sm text-muted">
            No PIN code has activity in the last {windowMinutes} minutes. The table below still lists everything we hold.
          </li>
        ) : null}
      </ul>

      {hottest ? (
        <p className="text-2xs text-muted">
          Busiest right now: {hottest.district}, {hottest.state} · {num(hottest.signals_1h)} signals in the last hour on{' '}
          {hottest.top_platform}.
          {generatedAt ? ` Counts cut at ${new Date(generatedAt).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit' })}.` : ''}
        </p>
      ) : null}
    </div>
  );
}

function LegendRow({ color, label }: { color: string; label: string }) {
  return (
    <span className="flex items-center gap-1.5">
      <span className="size-2.5 rounded-full" style={{ backgroundColor: color }} aria-hidden />
      {label}
    </span>
  );
}

/** A screen-reader sentence instead of an unlabeled canvas. */
function mapDescription(pins: MapPin[], totalLive: number, windowMinutes: number): string {
  if (pins.length === 0) return `Map of India with no activity in the last ${windowMinutes} minutes`;
  const top = [...pins].sort((a, b) => b.signals_1h - a.signals_1h).slice(0, 3);
  return `Map of India, ${num(pins.length)} PIN codes with activity in the last ${windowMinutes} minutes, ${num(
    totalLive,
  )} consumers live. Busiest: ${top.map((p) => `${p.district} ${num(p.signals_1h)} signals`).join(', ')}.`;
}

/** The popup is DOM so its links are tabbable; textContent means lead text can never become markup. */
function pinCard(pin: MapPin): HTMLElement {
  const wrap = document.createElement('div');
  wrap.className = 'kk-popup-card';
  const title = document.createElement('p');
  title.className = 'kk-popup-title';
  title.textContent = `${pin.district}, ${pin.state}`;
  const stats = document.createElement('p');
  stats.className = 'kk-num kk-popup-meta';
  stats.textContent = `${num(pin.consumers)} consumers · ${num(pin.signals_1h)} signals this hour · ${pin.top_platform}`;
  const link = document.createElement('a');
  link.className = 'kk-popup-link';
  link.href = `/leads?q=&pin_code=${encodeURIComponent(pin.pin_code)}`;
  link.textContent = `Open ${num(pin.consumers)} leads in ${pin.pin_code}`;
  wrap.append(title, stats, link);
  return wrap;
}

function pinsToGeoJson(pins: MapPin[]): GeoJSON.FeatureCollection {
  return {
    type: 'FeatureCollection',
    features: pins
      .filter((pin) => Number.isFinite(pin.lat) && Number.isFinite(pin.lng))
      .map((pin) => ({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [pin.lng, pin.lat] },
        properties: { ...pin },
      })),
  } as GeoJSON.FeatureCollection;
}

/**
 * The basemap draws the eastern boundary as a soft claim line. The overlay restates it as surveyed,
 * which is the line this product uses everywhere. Failure is expected sometimes (it is one static
 * file on a third-party host), so the map keeps working without it.
 */
async function applyBorders(map: maplibregl.Map, signal: AbortSignal): Promise<'applied' | 'unavailable'> {
  try {
    const response = await fetch(BORDER_URL, { mode: 'cors', signal });
    if (!response.ok) return 'unavailable';
    const geojson = (await response.json()) as GeoJSON.FeatureCollection;
    if (signal.aborted || map.getSource('bharatmap')) return 'unavailable';
    map.addSource('bharatmap', { type: 'geojson', data: geojson });
    const layers = [
      { id: 'bharatmap-glow-outer', color: palette.gold500, width: 9, opacity: 0.1, blur: 6 },
      { id: 'bharatmap-glow-inner', color: palette.gold400, width: 4, opacity: 0.26, blur: 2 },
      { id: 'bharatmap-boundary', color: palette.gold300, width: 1.3, opacity: 0.95, blur: 0 },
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
    map.addLayer({
      id: 'bharatmap-lod',
      type: 'line',
      source: 'bharatmap',
      filter: ['==', ['get', 'kind'], 'lod'],
      layout: { 'line-cap': 'butt' },
      paint: { 'line-color': palette.gold600, 'line-width': 0.9, 'line-dasharray': [2, 2], 'line-opacity': 0.7 },
    });
    return 'applied';
  } catch {
    return 'unavailable';
  }
}

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}
