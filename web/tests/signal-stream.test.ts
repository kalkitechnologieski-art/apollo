import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EMPTY_LIVE_STATE } from '../lib/map-signals';
import { SignalStream, type EventSourceLike, type SignalStreamOptions } from '../lib/signal-stream';
import type { MapSignal } from '../types/api';

class FakeEventSource implements EventSourceLike {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  readyState = 0;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closeCalls = 0;
  private listeners = new Map<string, Array<(event: MessageEvent) => void>>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    const list = this.listeners.get(type) ?? [];
    list.push(listener);
    this.listeners.set(type, list);
  }

  close(): void {
    this.closeCalls += 1;
    this.readyState = 2;
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.(new Event('open'));
  }

  fail(readyState: number): void {
    this.readyState = readyState;
    this.onerror?.(new Event('error'));
  }

  emit(type: string, data: string): void {
    for (const listener of this.listeners.get(type) ?? []) listener(new MessageEvent(type, { data }));
  }

  get signalDotListeners(): number {
    return this.listeners.get('signal_dot')?.length ?? 0;
  }
}

function makeStream(options: Partial<SignalStreamOptions> = {}): SignalStream {
  return new SignalStream({ sourceFactory: (url) => new FakeEventSource(url), ...options });
}

function dot(overrides: Partial<MapSignal> & { signal_id: string }): MapSignal {
  return {
    entity_id: 'ent-1',
    signal_type: 'comment',
    platform: 'instagram',
    signal_kind: 'comment',
    name: 'Test lead',
    company: null,
    phone: null,
    email: null,
    pin_code: null,
    lat: 22.75,
    lng: 75.89,
    score: 90,
    entity_role: 'consumer',
    crm_stage: null,
    espo_lead_id: null,
    signal_text: '',
    extracted_summary: '',
    source_url: '',
    captured_at: 1_766_000_000,
    rating_stars: null,
    job_title: null,
    salary_band: null,
    ...overrides,
  };
}

const FAKE_TIMER_PARTS = ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] as const;

beforeEach(() => {
  FakeEventSource.instances = [];
});

afterEach(() => {
  vi.useRealTimers();
});

describe('SignalStream connection lifecycle', () => {
  it('builds the filtered stream URL the gateway will see', () => {
    const stream = makeStream({
      baseUrl: '/api/v1/',
      filters: { platform: 'instagram', signalType: 'review', minScore: 75 },
    });
    stream.start();
    expect(FakeEventSource.instances[0]?.url).toBe('/api/v1/stream/map?platform=instagram&signal_type=review&min_score=75');
    stream.stop();
  });

  it('omits the query entirely for the default filter set', () => {
    const stream = makeStream({ baseUrl: '/api/v1' });
    stream.start();
    expect(FakeEventSource.instances[0]?.url).toBe('/api/v1/stream/map');
    stream.stop();
  });

  it('opens exactly one source and closes it on stop', () => {
    const stream = makeStream();
    stream.start();
    stream.start(); // idempotent: no second socket
    expect(FakeEventSource.instances).toHaveLength(1);
    const source = FakeEventSource.instances[0]!;
    stream.stop();
    expect(source.closeCalls).toBe(1);
    expect(stream.connectionState).toBe('off');
  });

  it('reconnects cleanly on filter change: old socket closed first, one listener on the new one', () => {
    const stream = makeStream();
    stream.start();
    const first = FakeEventSource.instances[0]!;
    stream.setFilters({ platform: 'reddit', signalType: 'all', minScore: 0 });
    expect(first.closeCalls).toBe(1);
    expect(first.readyState).toBe(2);
    expect(FakeEventSource.instances).toHaveLength(2);
    const second = FakeEventSource.instances[1]!;
    expect(second.signalDotListeners).toBe(1);
    second.open();
    second.emit('signal_dot', JSON.stringify(dot({ signal_id: 'r-1', platform: 'reddit' })));
    expect(stream.dots.markers.map((marker) => marker.signal_id)).toEqual(['r-1']);
    // Same filters again: no reconnect, no extra socket.
    stream.setFilters({ platform: 'reddit', signalType: 'all', minScore: 0 });
    expect(FakeEventSource.instances).toHaveLength(2);
    stream.stop();
  });

  it('can be restarted after stop', () => {
    const stream = makeStream();
    stream.start();
    stream.stop();
    stream.start();
    expect(FakeEventSource.instances).toHaveLength(2);
    stream.stop();
  });
});

describe('SignalStream filtering and dot engine', () => {
  it('applies platform, type and score filters client-side as well', () => {
    const stream = makeStream({ filters: { platform: 'instagram', signalType: 'comment', minScore: 60 } });
    stream.start();
    const source = FakeEventSource.instances[0]!;
    source.open();
    source.emit('signal_dot', JSON.stringify(dot({ signal_id: 'match' })));
    source.emit('signal_dot', JSON.stringify(dot({ signal_id: 'wrong-platform', platform: 'x' })));
    source.emit('signal_dot', JSON.stringify(dot({ signal_id: 'wrong-type', signal_type: 'review' })));
    source.emit('signal_dot', JSON.stringify(dot({ signal_id: 'low-score', score: 10 })));
    expect(stream.dots.markers.map((marker) => marker.signal_id)).toEqual(['match']);
    stream.stop();
  });

  it('caps blinking markers at 50 and keeps the overflow on the history layer', () => {
    const stream = makeStream();
    stream.start();
    const source = FakeEventSource.instances[0]!;
    source.open();
    for (let i = 0; i < 55; i += 1) source.emit('signal_dot', JSON.stringify(dot({ signal_id: `s-${i}` })));
    expect(stream.dots.markers).toHaveLength(50);
    expect(stream.dots.history).toHaveLength(5);
    stream.stop();
  });

  it('ignores malformed frames and non-JSON payloads', () => {
    const stream = makeStream();
    stream.start();
    const source = FakeEventSource.instances[0]!;
    source.open();
    source.emit('signal_dot', 'not json');
    source.emit('signal_dot', JSON.stringify({ signal_id: '' }));
    source.emit('signal_dot', JSON.stringify(null));
    expect(stream.dots).toEqual(EMPTY_LIVE_STATE);
    stream.stop();
  });

  it('returns to open when a frame arrives after an idle stretch', () => {
    vi.useFakeTimers({ toFake: [...FAKE_TIMER_PARTS] });
    const stream = makeStream({ idleAfterMs: 10_000 });
    stream.start();
    const source = FakeEventSource.instances[0]!;
    source.open();
    vi.advanceTimersByTime(15_000);
    expect(stream.connectionState).toBe('idle');
    source.emit('signal_dot', JSON.stringify(dot({ signal_id: 'back' })));
    expect(stream.connectionState).toBe('open');
    stream.stop();
  });
});

describe('SignalStream idle watchdog and backoff', () => {
  it('degrades to idle when silent, then tears down and reconnects', () => {
    vi.useFakeTimers({ toFake: [...FAKE_TIMER_PARTS] });
    const states: string[] = [];
    const stream = makeStream({ idleAfterMs: 10_000, reconnectCapMs: 1_000, onState: (state) => states.push(state) });
    stream.start();
    const first = FakeEventSource.instances[0]!;
    first.open();
    vi.advanceTimersByTime(15_000);
    expect(stream.connectionState).toBe('idle');
    expect(states).toContain('idle');
    vi.advanceTimersByTime(11_000);
    expect(first.closeCalls).toBe(1);
    expect(FakeEventSource.instances).toHaveLength(2);
    stream.stop();
  });

  it('shows idle, not closed, while the browser is retrying on its own', () => {
    const stream = makeStream();
    stream.start();
    const source = FakeEventSource.instances[0]!;
    source.open();
    source.fail(0); // CONNECTING: EventSource will retry
    expect(stream.connectionState).toBe('idle');
    stream.stop();
  });

  it('schedules a reconnect when the source is fully closed, and stop cancels it', () => {
    vi.useFakeTimers({ toFake: [...FAKE_TIMER_PARTS] });
    const stream = makeStream({ reconnectCapMs: 1_000 });
    stream.start();
    const first = FakeEventSource.instances[0]!;
    first.open();
    first.fail(2); // CLOSED
    expect(first.closeCalls).toBe(1);
    expect(stream.connectionState).toBe('closed');
    stream.stop();
    vi.advanceTimersByTime(60_000);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(stream.connectionState).toBe('off');
  });

  it('backs off exponentially and resets the attempt counter on a successful open', () => {
    vi.useFakeTimers({ toFake: [...FAKE_TIMER_PARTS] });
    const stream = makeStream({ reconnectCapMs: 30_000 });
    stream.start();
    const first = FakeEventSource.instances[0]!;
    first.open();
    first.fail(2);
    vi.advanceTimersByTime(1_000); // attempt 0 → 1 s
    expect(FakeEventSource.instances).toHaveLength(2);
    const second = FakeEventSource.instances[1]!;
    second.open(); // success resets backoff
    second.fail(2);
    vi.advanceTimersByTime(1_000);
    expect(FakeEventSource.instances).toHaveLength(3);
    stream.stop();
  });
});
