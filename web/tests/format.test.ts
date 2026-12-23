import { describe, expect, it } from 'vitest';
import { duration } from '../lib/format';

describe('duration', () => {
  it('formats seconds, minutes, hours and days', () => {
    expect(duration(0)).toBe('0s');
    expect(duration(59)).toBe('59s');
    expect(duration(90)).toBe('1m 30s');
    expect(duration(3700)).toBe('1h 1m');
    expect(duration(90_061)).toBe('1d 1h');
  });

  it('reads a missing or impossible value as a dash', () => {
    expect(duration(undefined)).toBe('—');
    expect(duration(null)).toBe('—');
    expect(duration(Number.NaN)).toBe('—');
    expect(duration(-5)).toBe('—');
  });
});
