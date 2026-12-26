/**
 * The map's own SSE channel (/stream/map): filtered server-side by platform, signal type
 * and score, with one EventSource alive at a time, exponential backoff, an idle watchdog
 * and the dual-layer dot engine. Injectable source factory so all of it is testable in jsdom.
 */

import { API_BASE } from './api';
import type { MapSignal } from '../types/api';
import {
  DEFAULT_MAP_FILTERS,
  EMPTY_LIVE_STATE,
  LIVE_HISTORY_CAP,
  LIVE_MARKER_CAP,
  isRenderableSignal,
  matchesFilters,
  pushLiveDot,
  sameFilters,
  type LiveDotState,
  type MapFilters,
} from './map-signals';

export type SignalStreamState = 'off' | 'connecting' | 'open' | 'idle' | 'closed';

export const EVENT_SOURCE_CONNECTING = 0;
export const EVENT_SOURCE_OPEN = 1;
export const EVENT_SOURCE_CLOSED = 2;

/** The slice of EventSource the stream actually uses; a fake satisfies it in tests. */
export interface EventSourceLike {
  readyState: number;
  onopen: ((event: Event) => void) | null;
  onerror: ((event: Event) => void) | null;
  addEventListener(type: string, listener: (event: MessageEvent) => void): void;
  close(): void;
}

export interface SignalStreamOptions {
  filters?: MapFilters;
  baseUrl?: string;
  sourceFactory?: (url: string) => EventSourceLike;
  /** No event of any kind for this long → "idle"; twice this → tear down and reconnect. */
  idleAfterMs?: number;
  reconnectCapMs?: number;
  markerCap?: number;
  historyCap?: number;
  onState?: (state: SignalStreamState) => void;
  onDots?: (dots: LiveDotState) => void;
}

export const DEFAULT_IDLE_AFTER_MS = 45_000;
export const DEFAULT_RECONNECT_CAP_MS = 30_000;

function defaultSourceFactory(url: string): EventSourceLike {
  const Ctor = (globalThis as { EventSource?: typeof EventSource }).EventSource;
  if (!Ctor) throw new Error('This browser cannot open a live stream.');
  return new Ctor(url, { withCredentials: true }) as unknown as EventSourceLike;
}

export class SignalStream {
  private source: EventSourceLike | null = null;
  private running = false;
  private attempt = 0;
  private lastEventAt = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private watchdog: ReturnType<typeof setInterval> | null = null;
  private filtersState: MapFilters;
  private dotsState: LiveDotState = EMPTY_LIVE_STATE;
  private state: SignalStreamState = 'off';

  private readonly baseUrl: string;
  private readonly factory: (url: string) => EventSourceLike;
  private readonly idleAfterMs: number;
  private readonly reconnectCapMs: number;
  private readonly markerCap: number;
  private readonly historyCap: number;
  private readonly onState?: (state: SignalStreamState) => void;
  private readonly onDots?: (dots: LiveDotState) => void;

  constructor(options: SignalStreamOptions = {}) {
    this.filtersState = options.filters ? { ...options.filters } : { ...DEFAULT_MAP_FILTERS };
    this.baseUrl = (options.baseUrl ?? API_BASE).replace(/\/+$/, '');
    this.factory = options.sourceFactory ?? defaultSourceFactory;
    this.idleAfterMs = options.idleAfterMs ?? DEFAULT_IDLE_AFTER_MS;
    this.reconnectCapMs = options.reconnectCapMs ?? DEFAULT_RECONNECT_CAP_MS;
    this.markerCap = options.markerCap ?? LIVE_MARKER_CAP;
    this.historyCap = options.historyCap ?? LIVE_HISTORY_CAP;
    this.onState = options.onState;
    this.onDots = options.onDots;
  }

  get connectionState(): SignalStreamState {
    return this.state;
  }

  get dots(): LiveDotState {
    return this.dotsState;
  }

  get filters(): MapFilters {
    return { ...this.filtersState };
  }

  /** The filtered stream URL. Exposed so a test can assert the query the server will see. */
  url(): string {
    const qs = new URLSearchParams();
    if (this.filtersState.platform !== 'all') qs.set('platform', this.filtersState.platform);
    if (this.filtersState.signalType !== 'all') qs.set('signal_type', this.filtersState.signalType);
    if (this.filtersState.minScore > 0) qs.set('min_score', String(this.filtersState.minScore));
    if (this.filtersState.strictBoth) qs.set('strict_both', 'true');
    const query = qs.toString();
    return `${this.baseUrl}/stream/map${query ? `?${query}` : ''}`;
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    this.attempt = 0;
    this.open();
  }

  /** Closes the socket and every timer; the instance can be started again. */
  stop(): void {
    this.running = false;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.closeSource();
    this.setState('off');
  }

  /**
   * Applying new filters reconnects exactly once, and only when the query actually changed.
   * open() closes the previous source before creating the next one, so two sockets never overlap.
   */
  setFilters(next: MapFilters): void {
    const normalized: MapFilters = {
      platform: next.platform || 'all',
      signalType: next.signalType,
      minScore: Number.isFinite(next.minScore) ? next.minScore : 0,
      strictBoth: Boolean(next.strictBoth),
    };
    if (sameFilters(this.filtersState, normalized)) return;
    const previousUrl = this.url();
    this.filtersState = normalized;
    if (this.running && this.url() !== previousUrl) {
      this.attempt = 0;
      this.open();
    }
  }

  /** Test seam: pretend the stream has been silent for `ms`. */
  markIdleFor(ms: number): void {
    this.lastEventAt = Date.now() - ms;
  }

  private open(): void {
    this.closeSource();
    this.setState('connecting');
    let source: EventSourceLike;
    try {
      source = this.factory(this.url());
    } catch {
      this.scheduleReconnect();
      return;
    }
    this.source = source;
    this.lastEventAt = Date.now();

    source.onopen = () => {
      if (source !== this.source) return;
      this.attempt = 0;
      this.lastEventAt = Date.now();
      this.setState('open');
    };
    source.onerror = () => {
      if (source !== this.source) return;
      if (source.readyState === EVENT_SOURCE_CLOSED) {
        this.closeSource();
        this.scheduleReconnect();
      } else {
        // The browser is reconnecting by itself; say so instead of pretending it is live.
        this.setState('idle');
      }
    };
    source.addEventListener('signal_dot', (raw) => {
      if (source !== this.source) return;
      this.handleFrame(raw);
    });
    source.addEventListener('heartbeat', () => {
      if (source !== this.source) return;
      this.lastEventAt = Date.now();
      if (this.state !== 'open') this.setState('open');
    });
    this.startWatchdog();
  }

  private handleFrame(raw: MessageEvent): void {
    this.lastEventAt = Date.now();
    if (this.state !== 'open') this.setState('open');
    let parsed: unknown;
    try {
      parsed = JSON.parse(String(raw.data));
    } catch {
      return; // a malformed frame is dropped, never rendered
    }
    if (!isRenderableSignal(parsed)) return;
    if (!matchesFilters(parsed, this.filtersState)) return;
    this.dotsState = pushLiveDot(this.dotsState, parsed, this.markerCap, this.historyCap);
    this.onDots?.(this.dotsState);
  }

  private startWatchdog(): void {
    this.stopWatchdog();
    this.watchdog = setInterval(() => {
      const silentFor = Date.now() - this.lastEventAt;
      if (silentFor <= this.idleAfterMs) return;
      if (this.state === 'open') this.setState('idle');
      if (silentFor > this.idleAfterMs * 2) {
        this.closeSource();
        this.scheduleReconnect();
      }
    }, 5_000);
  }

  private stopWatchdog(): void {
    if (this.watchdog) clearInterval(this.watchdog);
    this.watchdog = null;
  }

  private closeSource(): void {
    this.stopWatchdog();
    if (this.source) {
      const source = this.source;
      this.source = null;
      source.onopen = null;
      source.onerror = null;
      source.close();
    }
  }

  private scheduleReconnect(): void {
    if (!this.running || this.reconnectTimer) return;
    const delay = Math.min(this.reconnectCapMs, 1_000 * 2 ** this.attempt);
    this.attempt += 1;
    this.setState('closed');
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.running) this.open();
    }, delay);
  }

  private setState(next: SignalStreamState): void {
    if (this.state === next) return;
    this.state = next;
    this.onState?.(next);
  }
}
