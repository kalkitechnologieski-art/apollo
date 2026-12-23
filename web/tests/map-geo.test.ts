import { describe, expect, it } from 'vitest';
import {
  CITY_CENTROIDS,
  INDIA_BOUNDS,
  JITTER_MAX_DEG,
  cityCentroid,
  declutterPositions,
  insideIndia,
  jitterFor,
  projectToPixel,
  resolveSignalPosition,
  unprojectFromPixel,
  type MapViewport,
} from '../lib/map-geo';

/** The default radar framing: whole India in a 1024×768 canvas. */
const INDIA_VIEW: MapViewport = { width: 1024, height: 768, center: [78.9, 22.6], zoom: 4.2 };
/** Street-level framing used for collision checks. */
const CITY_VIEW: MapViewport = { width: 1024, height: 768, center: [75.8577, 22.7196], zoom: 11 };

describe('Web-Mercator projection', () => {
  it('pins known city centres to their expected pixels at the India view', () => {
    // Expected values from the standard 512-px-tile Web Mercator formula, computed independently.
    const expected: Array<[name: string, x: number, y: number]> = [
      ['Delhi', 467.8, 209.56],
      ['Mumbai', 354.58, 482.58],
      ['Indore', 432.48, 380.61],
      ['Gwalior', 493.25, 280.11],
      ['Bengaluru', 477.88, 648.69],
      ['Pune', 380.17, 497.92],
      ['Jaipur', 430.64, 259.83],
    ];
    for (const [name, x, y] of expected) {
      const city = CITY_CENTROIDS.find((candidate) => candidate.name === name);
      expect(city, name).toBeDefined();
      if (!city) continue;
      const pixel = projectToPixel(city.lng, city.lat, INDIA_VIEW);
      expect(Math.abs(pixel.x - x), `${name} x`).toBeLessThanOrEqual(2);
      expect(Math.abs(pixel.y - y), `${name} y`).toBeLessThanOrEqual(2);
    }
  });

  it('keeps real-world ordering: Delhi north of Mumbai, Mumbai west of Bengaluru, Pune south-east of Mumbai', () => {
    const delhi = projectToPixel(77.209, 28.6139, INDIA_VIEW);
    const mumbai = projectToPixel(72.8777, 19.076, INDIA_VIEW);
    const bengaluru = projectToPixel(77.5946, 12.9716, INDIA_VIEW);
    const pune = projectToPixel(73.8567, 18.5204, INDIA_VIEW);
    expect(delhi.y).toBeLessThan(mumbai.y); // north = smaller y
    expect(mumbai.x).toBeLessThan(bengaluru.x); // west = smaller x
    expect(pune.y).toBeGreaterThan(mumbai.y); // Pune is south of Mumbai
    expect(pune.x).toBeGreaterThan(mumbai.x); // and east of it
  });

  it('projects the map centre onto the canvas centre and round-trips every known city', () => {
    const centre = projectToPixel(INDIA_VIEW.center[0], INDIA_VIEW.center[1], INDIA_VIEW);
    expect(centre.x).toBeCloseTo(INDIA_VIEW.width / 2, 6);
    expect(centre.y).toBeCloseTo(INDIA_VIEW.height / 2, 6);
    for (const city of CITY_CENTROIDS) {
      const pixel = projectToPixel(city.lng, city.lat, INDIA_VIEW);
      const [lng, lat] = unprojectFromPixel(pixel, INDIA_VIEW);
      expect(lng).toBeCloseTo(city.lng, 9);
      expect(lat).toBeCloseTo(city.lat, 9);
    }
  });
});

describe('deterministic anti-stacking jitter', () => {
  it('is stable across calls: the same id can never drift on reload', () => {
    for (const id of ['sig-1', 'ent-88c1a9f2', '984210']) {
      expect(jitterFor(id)).toEqual(jitterFor(id));
    }
  });

  it('is bounded by ±0.008° on each axis for any id', () => {
    for (let i = 0; i < 500; i += 1) {
      const jitter = jitterFor(`signal-${i}`);
      expect(Math.abs(jitter.dLat)).toBeLessThanOrEqual(JITTER_MAX_DEG);
      expect(Math.abs(jitter.dLng)).toBeLessThanOrEqual(JITTER_MAX_DEG);
    }
  });

  it('gives distinct offsets to distinct ids in the same city', () => {
    const ids = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h'];
    const offsets = ids.map((id) => {
      const jitter = jitterFor(id);
      return `${jitter.dLat.toFixed(6)}:${jitter.dLng.toFixed(6)}`;
    });
    expect(new Set(offsets).size).toBe(ids.length);
  });

  it('keeps same-city markers on distinct pixels at city zoom (no silent stacking)', () => {
    const indore = cityCentroid('Indore');
    expect(indore).not.toBeNull();
    if (!indore) return;
    const ids = Array.from({ length: 30 }, (_, i) => `sig-indore-${i}`);
    const points = ids.map((id) => {
      const jitter = jitterFor(id);
      return { id, lat: indore.lat + jitter.dLat, lng: indore.lng + jitter.dLng };
    });
    // Raw jitter never yields two identical pixels for different ids…
    const pixelKeys = new Set(points.map((point) => {
      const pixel = projectToPixel(point.lng, point.lat, CITY_VIEW);
      return `${pixel.x.toFixed(4)}:${pixel.y.toFixed(4)}`;
    }));
    expect(pixelKeys.size).toBe(ids.length);
    // …and the marker layer's declutter pass guarantees every marker is separately clickable.
    const spread = declutterPositions(points, CITY_VIEW, 20);
    for (let i = 0; i < spread.length; i += 1) {
      for (let k = i + 1; k < spread.length; k += 1) {
        const a = spread[i];
        const b = spread[k];
        if (!a || !b) continue;
        const pa = projectToPixel(a.lng, a.lat, CITY_VIEW);
        const pb = projectToPixel(b.lng, b.lat, CITY_VIEW);
        expect(Math.hypot(pa.x - pb.x, pa.y - pb.y)).toBeGreaterThanOrEqual(19.9);
      }
    }
  });
});

describe('coordinate validation and city fallback', () => {
  it('accepts exact in-India coordinates and marks them exact', () => {
    const result = resolveSignalPosition({ id: 'sig-1', lat: 22.7533, lng: 75.8937, city: 'Indore' });
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.source).toBe('exact');
    expect(result.approximate).toBe(false);
    expect(Math.abs(result.lat - 22.7533)).toBeLessThanOrEqual(JITTER_MAX_DEG);
    expect(Math.abs(result.lng - 75.8937)).toBeLessThanOrEqual(JITTER_MAX_DEG);
  });

  it('rejects impossible coordinates instead of plotting them at 0,0', () => {
    const cases: Array<[number, number]> = [
      [95, 10],
      [28, 190],
      [Number.NaN, 77],
      [28, Number.POSITIVE_INFINITY],
    ];
    for (const [lat, lng] of cases) {
      expect(resolveSignalPosition({ id: 'x', lat, lng }).ok).toBe(false);
    }
  });

  it('marks a city-centroid fallback as approximate', () => {
    const result = resolveSignalPosition({ id: 'sig-9', city: 'Indore' });
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.source).toBe('city');
    expect(result.approximate).toBe(true);
    expect(result.label).toBe('Indore, Madhya Pradesh');
    const indore = cityCentroid('Indore');
    expect(indore).not.toBeNull();
    if (!indore) return;
    expect(Math.abs(result.lat - indore.lat)).toBeLessThanOrEqual(JITTER_MAX_DEG);
    expect(Math.abs(result.lng - indore.lng)).toBeLessThanOrEqual(JITTER_MAX_DEG);
  });

  it('falls back to the city when coordinates are outside India, still approximate', () => {
    const result = resolveSignalPosition({ id: 'sig-11', lat: 40.7128, lng: -74.006, city: 'Mumbai' });
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.source).toBe('city');
    expect(result.approximate).toBe(true);
  });

  it('reports outside-India coordinates honestly when no city can rescue them', () => {
    expect(resolveSignalPosition({ id: 'x', lat: 40.7128, lng: -74.006 })).toEqual({ ok: false, reason: 'outside-india' });
  });

  it('reports missing coordinates rather than inventing a location', () => {
    expect(resolveSignalPosition({ id: 'x' })).toEqual({ ok: false, reason: 'missing-coordinates' });
  });

  it('resolves common spellings through aliases', () => {
    expect(cityCentroid('Bangalore')?.name).toBe('Bengaluru');
    expect(cityCentroid('new delhi')?.name).toBe('Delhi');
    expect(cityCentroid('Gurgaon')?.name).toBe('Gurugram');
    expect(cityCentroid('Atlantis')).toBeNull();
  });

  it('knows the India bounds', () => {
    expect(insideIndia(22.7, 75.8)).toBe(true);
    expect(insideIndia(51.5, -0.1)).toBe(false);
    expect(INDIA_BOUNDS.minLat).toBeLessThan(INDIA_BOUNDS.maxLat);
    expect(INDIA_BOUNDS.minLng).toBeLessThan(INDIA_BOUNDS.maxLng);
  });
});

describe('pixel-space declutter', () => {
  it('separates coincident markers without dropping any', () => {
    const points = Array.from({ length: 12 }, (_, i) => ({ id: `p-${i}`, lat: 22.7196, lng: 75.8577 }));
    const spread = declutterPositions(points, CITY_VIEW, 20);
    expect(spread).toHaveLength(points.length);
    for (let i = 0; i < spread.length; i += 1) {
      for (let k = i + 1; k < spread.length; k += 1) {
        const a = spread[i];
        const b = spread[k];
        if (!a || !b) continue;
        const pa = projectToPixel(a.lng, a.lat, CITY_VIEW);
        const pb = projectToPixel(b.lng, b.lat, CITY_VIEW);
        expect(Math.hypot(pa.x - pb.x, pa.y - pb.y)).toBeGreaterThanOrEqual(19.9);
      }
    }
  });

  it('is deterministic across runs', () => {
    const points = [
      { id: 'b', lat: 19.076, lng: 72.8777 },
      { id: 'a', lat: 19.076, lng: 72.8777 },
      { id: 'c', lat: 19.076, lng: 72.8777 },
    ];
    expect(declutterPositions(points, CITY_VIEW, 20)).toEqual(declutterPositions(points, CITY_VIEW, 20));
  });

  it('leaves already-separated markers untouched', () => {
    const points = [
      { id: 'delhi', lat: 28.6139, lng: 77.209 },
      { id: 'mumbai', lat: 19.076, lng: 72.8777 },
      { id: 'bengaluru', lat: 12.9716, lng: 77.5946 },
    ];
    const byId = (a: { id: string }, b: { id: string }) => a.id.localeCompare(b.id);
    expect(declutterPositions(points, INDIA_VIEW, 20).sort(byId)).toEqual([...points].sort(byId));
  });
});
