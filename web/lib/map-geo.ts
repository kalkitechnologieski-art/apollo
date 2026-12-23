/**
 * Pure geography for the live signal map: India bounds, city centroids, the deterministic
 * anti-stacking jitter from the blueprint (§3.5) and a Web-Mercator projection so overlap
 * rules can be reasoned about (and tested) in pixels.
 *
 * No DOM, no MapLibre, no React here: every rule is a pure function.
 */

export const INDIA_CENTER: [number, number] = [78.9, 22.6];

export const INDIA_BOUNDS = {
  minLng: 67.4,
  minLat: 6.2,
  maxLng: 98.5,
  maxLat: 38.0,
} as const;

export const INDIA_BOUNDS_LNGLAT: [[number, number], [number, number]] = [
  [INDIA_BOUNDS.minLng, INDIA_BOUNDS.minLat],
  [INDIA_BOUNDS.maxLng, INDIA_BOUNDS.maxLat],
];

/** Blueprint §3.5: ±0.008° ≈ 0.9 km keeps same-city leads clickable without misplacing the city. */
export const JITTER_MAX_DEG = 0.008;

export interface CityCentroid {
  name: string;
  state: string;
  lat: number;
  lng: number;
}

/**
 * Honest fallback centres used only when a signal carries no usable coordinates.
 * Deliberately a short, hand-checked list of metros: a wrong centroid is worse than
 * an unplotted dot, and the popover always labels these as approximate.
 */
export const CITY_CENTROIDS: readonly CityCentroid[] = [
  { name: 'Delhi', state: 'Delhi', lat: 28.6139, lng: 77.209 },
  { name: 'Mumbai', state: 'Maharashtra', lat: 19.076, lng: 72.8777 },
  { name: 'Indore', state: 'Madhya Pradesh', lat: 22.7196, lng: 75.8577 },
  { name: 'Gwalior', state: 'Madhya Pradesh', lat: 26.2183, lng: 78.1828 },
  { name: 'Bengaluru', state: 'Karnataka', lat: 12.9716, lng: 77.5946 },
  { name: 'Pune', state: 'Maharashtra', lat: 18.5204, lng: 73.8567 },
  { name: 'Jaipur', state: 'Rajasthan', lat: 26.9124, lng: 75.7873 },
  { name: 'Hyderabad', state: 'Telangana', lat: 17.385, lng: 78.4867 },
  { name: 'Chennai', state: 'Tamil Nadu', lat: 13.0827, lng: 80.2707 },
  { name: 'Kolkata', state: 'West Bengal', lat: 22.5726, lng: 88.3639 },
  { name: 'Ahmedabad', state: 'Gujarat', lat: 23.0225, lng: 72.5714 },
  { name: 'Surat', state: 'Gujarat', lat: 21.1702, lng: 72.8311 },
  { name: 'Lucknow', state: 'Uttar Pradesh', lat: 26.8467, lng: 80.9462 },
  { name: 'Kanpur', state: 'Uttar Pradesh', lat: 26.4499, lng: 80.3319 },
  { name: 'Nagpur', state: 'Maharashtra', lat: 21.1458, lng: 79.0882 },
  { name: 'Bhopal', state: 'Madhya Pradesh', lat: 23.2599, lng: 77.4126 },
  { name: 'Patna', state: 'Bihar', lat: 25.5941, lng: 85.1376 },
  { name: 'Varanasi', state: 'Uttar Pradesh', lat: 25.3176, lng: 82.9739 },
  { name: 'Agra', state: 'Uttar Pradesh', lat: 27.1767, lng: 78.0081 },
  { name: 'Noida', state: 'Uttar Pradesh', lat: 28.5355, lng: 77.391 },
  { name: 'Gurugram', state: 'Haryana', lat: 28.4595, lng: 77.0266 },
  { name: 'Chandigarh', state: 'Chandigarh', lat: 30.7333, lng: 76.7794 },
  { name: 'Ludhiana', state: 'Punjab', lat: 30.901, lng: 75.8573 },
  { name: 'Amritsar', state: 'Punjab', lat: 31.634, lng: 74.8723 },
  { name: 'Dehradun', state: 'Uttarakhand', lat: 30.3165, lng: 78.0322 },
  { name: 'Kochi', state: 'Kerala', lat: 9.9312, lng: 76.2673 },
  { name: 'Thiruvananthapuram', state: 'Kerala', lat: 8.5241, lng: 76.9366 },
  { name: 'Coimbatore', state: 'Tamil Nadu', lat: 11.0168, lng: 76.9558 },
  { name: 'Visakhapatnam', state: 'Andhra Pradesh', lat: 17.6868, lng: 83.2185 },
  { name: 'Guwahati', state: 'Assam', lat: 26.1445, lng: 91.7362 },
  { name: 'Bhubaneswar', state: 'Odisha', lat: 20.2961, lng: 85.8245 },
  { name: 'Raipur', state: 'Chhattisgarh', lat: 21.2514, lng: 81.6296 },
  { name: 'Ranchi', state: 'Jharkhand', lat: 23.3441, lng: 85.3096 },
  { name: 'Jodhpur', state: 'Rajasthan', lat: 26.2389, lng: 73.0243 },
  { name: 'Udaipur', state: 'Rajasthan', lat: 24.5854, lng: 73.7125 },
  { name: 'Vadodara', state: 'Gujarat', lat: 22.3072, lng: 73.1812 },
  { name: 'Rajkot', state: 'Gujarat', lat: 22.3039, lng: 70.8022 },
  { name: 'Nashik', state: 'Maharashtra', lat: 19.9975, lng: 73.7898 },
  { name: 'Thane', state: 'Maharashtra', lat: 19.2183, lng: 72.9781 },
  { name: 'Meerut', state: 'Uttar Pradesh', lat: 28.9845, lng: 77.7064 },
  { name: 'Madurai', state: 'Tamil Nadu', lat: 9.9252, lng: 78.1198 },
  { name: 'Mysuru', state: 'Karnataka', lat: 12.2958, lng: 76.6394 },
  { name: 'Mangaluru', state: 'Karnataka', lat: 12.9141, lng: 74.856 },
  { name: 'Jabalpur', state: 'Madhya Pradesh', lat: 23.1815, lng: 79.9864 },
];

/** Common spellings people actually type, mapped onto the canonical centroid name. */
const CITY_ALIASES: Readonly<Record<string, string>> = {
  bangalore: 'bengaluru',
  bombay: 'mumbai',
  gurgaon: 'gurugram',
  mysore: 'mysuru',
  cochin: 'kochi',
  baroda: 'vadodara',
  calcutta: 'kolkata',
  madras: 'chennai',
  trivandrum: 'thiruvananthapuram',
  vizag: 'visakhapatnam',
  poona: 'pune',
  mangalore: 'mangaluru',
  jubbulpore: 'jabalpur',
  'new delhi': 'delhi',
};

const CITY_INDEX: ReadonlyMap<string, CityCentroid> = new Map(
  CITY_CENTROIDS.map((city) => [normalizeCity(city.name), city]),
);

function normalizeCity(value: string): string {
  return value.trim().toLowerCase().replace(/[.\s]+/g, ' ').replace(/^the /, '');
}

export function cityCentroid(city: string | null | undefined): CityCentroid | null {
  if (!city) return null;
  const key = normalizeCity(city);
  return CITY_INDEX.get(CITY_ALIASES[key] ?? key) ?? null;
}

/* ---------------------------------------------------------------- hashing */

/** FNV-1a, 32 bit. Same string, same number, on every machine and every reload. */
export function hash32(input: string): number {
  let hash = 0x811c9dc5;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

function unitFromHash(input: string): number {
  return hash32(input) / 0x100000000;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

/**
 * Deterministic micro-offset inside a ±JITTER_MAX_DEG disc, derived from the signal id only.
 * Same id → same offset on every reload; different ids in the same city → different offsets.
 */
export function jitterFor(id: string): { dLat: number; dLng: number } {
  const angle = unitFromHash(`${id}:angle`) * Math.PI * 2;
  const radius = Math.sqrt(unitFromHash(`${id}:radius`)) * JITTER_MAX_DEG;
  return {
    dLat: clamp(Math.sin(angle) * radius, -JITTER_MAX_DEG, JITTER_MAX_DEG),
    dLng: clamp(Math.cos(angle) * radius, -JITTER_MAX_DEG, JITTER_MAX_DEG),
  };
}

/* ---------------------------------------------------------------- coordinates */

export function validLatLng(lat: unknown, lng: unknown): boolean {
  return (
    typeof lat === 'number' &&
    Number.isFinite(lat) &&
    lat >= -90 &&
    lat <= 90 &&
    typeof lng === 'number' &&
    Number.isFinite(lng) &&
    lng >= -180 &&
    lng <= 180
  );
}

export function insideIndia(lat: number, lng: number): boolean {
  return lat >= INDIA_BOUNDS.minLat && lat <= INDIA_BOUNDS.maxLat && lng >= INDIA_BOUNDS.minLng && lng <= INDIA_BOUNDS.maxLng;
}

export type PositionSource = 'exact' | 'city';

export type PositionResult =
  | {
      ok: true;
      lat: number;
      lng: number;
      source: PositionSource;
      approximate: boolean;
      label: string | null;
    }
  | {
      ok: false;
      reason: 'invalid-coordinates' | 'outside-india' | 'missing-coordinates' | 'no-city-fallback';
    };

export interface PositionInput {
  /** Stable id used for the jitter (signal id or entity id). */
  id: string;
  lat?: number | null;
  lng?: number | null;
  city?: string | null;
}

/**
 * The one place a signal becomes a point on the map.
 * Exact in-India coordinates always win; a city centroid is the honest fallback and is
 * always flagged approximate; anything else is rejected instead of silently piled at 0,0.
 */
export function resolveSignalPosition(input: PositionInput): PositionResult {
  const lat = input.lat;
  const lng = input.lng;
  const hasLat = typeof lat === 'number' && Number.isFinite(lat);
  const hasLng = typeof lng === 'number' && Number.isFinite(lng);
  const city = cityCentroid(input.city);

  if (hasLat && hasLng && validLatLng(lat, lng)) {
    if (insideIndia(lat, lng)) {
      const jitter = jitterFor(input.id);
      return {
        ok: true,
        lat: clampLat(lat + jitter.dLat),
        lng: lng + jitter.dLng,
        source: 'exact',
        approximate: false,
        label: input.city?.trim() || null,
      };
    }
    if (city) return cityFallback(city, input.id);
    return { ok: false, reason: 'outside-india' };
  }

  if (city) return cityFallback(city, input.id);
  if (hasLat || hasLng) return { ok: false, reason: 'invalid-coordinates' };
  return { ok: false, reason: 'missing-coordinates' };
}

function cityFallback(city: CityCentroid, id: string): PositionResult {
  const jitter = jitterFor(id);
  return {
    ok: true,
    lat: city.lat + jitter.dLat,
    lng: city.lng + jitter.dLng,
    source: 'city',
    approximate: true,
    label: `${city.name}, ${city.state}`,
  };
}

const MAX_MERCATOR_LAT = 85.051129;

function clampLat(lat: number): number {
  return clamp(lat, -MAX_MERCATOR_LAT, MAX_MERCATOR_LAT);
}

/* ---------------------------------------------------------------- projection */

export interface MapViewport {
  width: number;
  height: number;
  /** [lng, lat] of the map centre. */
  center: [number, number];
  zoom: number;
}

export interface PixelPoint {
  x: number;
  y: number;
}

/** MapLibre uses 512 px tiles; the projection below matches its Web Mercator exactly. */
const TILE_SIZE = 512;

function worldSize(zoom: number): number {
  return TILE_SIZE * 2 ** zoom;
}

function mercatorX(lng: number, world: number): number {
  return ((lng + 180) / 360) * world;
}

function mercatorY(lat: number, world: number): number {
  const radians = (clampLat(lat) * Math.PI) / 180;
  return (0.5 - Math.log(Math.tan(Math.PI / 4 + radians / 2)) / (2 * Math.PI)) * world;
}

/** Geographic point → canvas pixel for a given viewport. */
export function projectToPixel(lng: number, lat: number, viewport: MapViewport): PixelPoint {
  const world = worldSize(viewport.zoom);
  const [centerLng, centerLat] = viewport.center;
  return {
    x: mercatorX(lng, world) - mercatorX(centerLng, world) + viewport.width / 2,
    y: mercatorY(lat, world) - mercatorY(centerLat, world) + viewport.height / 2,
  };
}

/** Canvas pixel → geographic point. Exact inverse of projectToPixel. */
export function unprojectFromPixel(point: PixelPoint, viewport: MapViewport): [number, number] {
  const world = worldSize(viewport.zoom);
  const [centerLng, centerLat] = viewport.center;
  const x = point.x - viewport.width / 2 + mercatorX(centerLng, world);
  const y = point.y - viewport.height / 2 + mercatorY(centerLat, world);
  const lng = (x / world) * 360 - 180;
  const lat = (2 * Math.atan(Math.exp((0.5 - y / world) * 2 * Math.PI)) - Math.PI / 2) * (180 / Math.PI);
  return [lng, lat];
}

export interface PositionedPoint {
  id: string;
  lat: number;
  lng: number;
}

/**
 * Greedy, deterministic pixel-space declutter for the HTML marker layer (which, unlike the
 * WebGL layer, cannot cluster). Points closer than `minPx` are pushed outwards on a hashed
 * spiral until they are individually clickable. Ordering is by id so a reload reproduces
 * the same layout.
 */
export function declutterPositions(
  points: readonly PositionedPoint[],
  viewport: MapViewport,
  minPx = 16,
): PositionedPoint[] {
  const sorted = [...points].sort((a, b) => a.id.localeCompare(b.id));
  const cellSize = Math.max(1, minPx);
  const cells = new Map<string, number[]>();
  const placed: PixelPoint[] = [];
  const out: PositionedPoint[] = [];

  for (const point of sorted) {
    let { lat, lng } = point;
    let placedOk = false;
    for (let attempt = 0; attempt < 24 && !placedOk; attempt += 1) {
      const px = projectToPixel(lng, lat, viewport);
      const cellX = Math.floor(px.x / cellSize);
      const cellY = Math.floor(px.y / cellSize);
      let collides = false;
      for (let dx = -1; dx <= 1 && !collides; dx += 1) {
        for (let dy = -1; dy <= 1 && !collides; dy += 1) {
          for (const index of cells.get(`${cellX + dx}:${cellY + dy}`) ?? []) {
            const other = placed[index];
            if (other && Math.hypot(other.x - px.x, other.y - px.y) < minPx) {
              collides = true;
              break;
            }
          }
        }
      }
      if (!collides) {
        placed.push(px);
        const key = `${cellX}:${cellY}`;
        const bucket = cells.get(key) ?? [];
        bucket.push(placed.length - 1);
        cells.set(key, bucket);
        out.push({ id: point.id, lat, lng });
        placedOk = true;
      } else {
        const angle = unitFromHash(`${point.id}:spread:${attempt}`) * Math.PI * 2;
        const radius = minPx * (1 + Math.floor(attempt / 6));
        const [nextLng, nextLat] = unprojectFromPixel(
          { x: px.x + Math.cos(angle) * radius, y: px.y + Math.sin(angle) * radius },
          viewport,
        );
        lat = nextLat;
        lng = nextLng;
      }
    }
    if (!placedOk) {
      // Last resort: keep the real signal on the map rather than dropping it.
      const px = projectToPixel(lng, lat, viewport);
      placed.push(px);
      const key = `${Math.floor(px.x / cellSize)}:${Math.floor(px.y / cellSize)}`;
      const bucket = cells.get(key) ?? [];
      bucket.push(placed.length - 1);
      cells.set(key, bucket);
      out.push({ id: point.id, lat, lng });
    }
  }
  return out;
}
