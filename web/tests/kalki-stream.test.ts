import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { KalkiStream } from '../lib/sse';

class FakeSource {
  static instances: FakeSource[] = [];
  readonly url: string;
  readyState = 0;
  onopen: ((event: Event) => void) | null = null;
  closeCalls = 0;
  private listeners = new Map<string, Array<(event: MessageEvent) => void>>();

  constructor(url: string) {
    this.url = url;
    FakeSource.instances.push(this);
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

  failClosed(): void {
    this.readyState = 2;
    for (const listener of this.listeners.get('error') ?? []) listener(new MessageEvent('error'));
  }

  emit(type: string, data: string): void {
    for (const listener of this.listeners.get(type) ?? []) listener(new MessageEvent(type, { data }));
  }
}

function makeStream(): KalkiStream {
  return new KalkiStream({ sourceFactory: (url) => new FakeSource(url) as unknown as EventSource });
}

beforeEach(() => {
  FakeSource.instances = [];
});

afterEach(() => {
  vi.useRealTimers();
});

describe('KalkiStream (shared console channel)', () => {
  it('shares one socket across retainers and closes only the last release', () => {
    const stream = makeStream();
    const releaseA = stream.retain();
    const releaseB = stream.retain();
    expect(FakeSource.instances).toHaveLength(1);
    releaseA();
    expect(FakeSource.instances[0]?.closeCalls).toBe(0);
    releaseB();
    expect(FakeSource.instances[0]?.closeCalls).toBe(1);
    expect(stream.connectionState).toBe('off');
  });

  it('fans events out to every subscriber and stops on unsubscribe', () => {
    const stream = makeStream();
    const release = stream.retain();
    const seenA: string[] = [];
    const seenB: string[] = [];
    const offA = stream.subscribe((event) => seenA.push(event.name));
    const offB = stream.subscribe((event) => seenB.push(event.name));
    FakeSource.instances[0]?.emit('new_consumer', JSON.stringify({ entity_id: 'e1' }));
    expect(seenA).toEqual(['new_consumer']);
    expect(seenB).toEqual(['new_consumer']);
    offB();
    FakeSource.instances[0]?.emit('new_consumer', JSON.stringify({ entity_id: 'e2' }));
    expect(seenA).toHaveLength(2);
    expect(seenB).toHaveLength(1);
    offA();
    release();
  });

  it('reconnects with backoff after a closed source, closing the old one', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const stream = makeStream();
    const release = stream.retain();
    const first = FakeSource.instances[0]!;
    first.open();
    expect(stream.connectionState).toBe('open');
    first.failClosed();
    expect(first.closeCalls).toBe(1);
    expect(stream.connectionState).toBe('closed');
    vi.advanceTimersByTime(1_000);
    expect(FakeSource.instances).toHaveLength(2);
    release();
  });

  it('marks the stream stale after silence, then reconnects when silence doubles', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const stream = makeStream();
    const release = stream.retain();
    const first = FakeSource.instances[0]!;
    first.open();
    stream.markIdleFor(50_000);
    vi.advanceTimersByTime(5_000);
    expect(stream.connectionState).toBe('stale');
    stream.markIdleFor(100_000);
    vi.advanceTimersByTime(5_000);
    expect(first.closeCalls).toBe(1);
    vi.advanceTimersByTime(1_000);
    expect(FakeSource.instances).toHaveLength(2);
    release();
  });
});
