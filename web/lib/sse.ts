import type { KalkiStreamEvent, StreamEventName } from '../types/api';
import { API_BASE } from './api';

/** §4 names exactly these four events. counter_update is our wish (gap G9), not a subscription. */
export const DOCUMENTED_EVENTS: StreamEventName[] = ['new_consumer', 'job_update', 'session_alert', 'tap_request'];

export type StreamState = 'off' | 'connecting' | 'open' | 'stale' | 'closed';

export interface StreamOptions {
  /** Injectable for tests; defaults to the browser EventSource. */
  sourceFactory?: (url: string, init: { withCredentials: boolean }) => EventSource;
  /** Silence after this long means the proxy dropped us while TCP stayed open. */
  staleAfterMs?: number;
  reconnectCapMs?: number;
}

type Handler = (event: KalkiStreamEvent) => void;
type StateHandler = (state: StreamState) => void;

/**
 * One stream per tab, reference counted. The gateway sends a comment heartbeat every 15 s,
 * and comments do not reach EventSource listeners — so liveness is judged by "no event of any
 * kind for staleAfterMs", which is the only signal a browser actually gets.
 */
export class KalkiStream {
  private source: EventSource | null = null;
  private refs = 0;
  private attempt = 0;
  private lastEventAt = 0;
  private watchdog: ReturnType<typeof setInterval> | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private handlers = new Set<Handler>();
  private stateHandlers = new Set<StateHandler>();
  private state: StreamState = 'off';
  private readonly staleAfterMs: number;
  private readonly reconnectCapMs: number;
  private readonly factory: NonNullable<StreamOptions['sourceFactory']>;

  constructor(opts: StreamOptions = {}) {
    this.staleAfterMs = opts.staleAfterMs ?? 45_000;
    this.reconnectCapMs = opts.reconnectCapMs ?? 30_000;
    this.factory =
      opts.sourceFactory ??
      ((url, init) => {
        const Ctor = (globalThis as { EventSource?: typeof EventSource }).EventSource;
        if (!Ctor) throw new Error('This browser cannot open a live stream.');
        return new Ctor(url, init);
      });
  }

  get connectionState(): StreamState {
    return this.state;
  }

  subscribe(handler: Handler): () => void {
    this.handlers.add(handler);
    return () => this.handlers.delete(handler);
  }

  onState(handler: StateHandler): () => void {
    this.stateHandlers.add(handler);
    handler(this.state);
    return () => this.stateHandlers.delete(handler);
  }

  retain(): () => void {
    this.refs += 1;
    this.connect();
    return () => {
      this.refs -= 1;
      if (this.refs <= 0) this.close();
    };
  }

  private setState(next: StreamState): void {
    if (this.state === next) return;
    this.state = next;
    for (const fn of this.stateHandlers) fn(next);
  }

  private connect(): void {
    if (this.source || this.reconnectTimer) return;
    this.setState('connecting');
    try {
      this.source = this.factory(`${API_BASE}/stream`, { withCredentials: true });
    } catch {
      this.scheduleReconnect();
      return;
    }

    this.source.onopen = () => {
      this.attempt = 0;
      this.lastEventAt = Date.now();
      this.setState('open');
    };

    for (const name of DOCUMENTED_EVENTS) {
      this.source.addEventListener(name, (raw: MessageEvent) => this.dispatch(name, raw));
    }
    this.source.addEventListener('heartbeat', () => {
      this.lastEventAt = Date.now();
      if (this.state !== 'open') this.setState('open');
    });
    this.source.addEventListener('error', () => {
      // EventSource reconnects on its own while the socket is alive; only a closed
      // source needs our backoff, otherwise the header dot flickers for no reason.
      if (this.source?.readyState === 2) {
        this.teardown();
        this.scheduleReconnect();
      } else {
        this.setState('stale');
      }
    });

    this.watchdog = setInterval(() => {
      if (Date.now() - this.lastEventAt > this.staleAfterMs) {
        if (this.state === 'open') this.setState('stale');
        if (Date.now() - this.lastEventAt > this.staleAfterMs * 2) {
          this.teardown();
          this.scheduleReconnect();
        }
      }
    }, 5_000);
  }

  private dispatch(name: StreamEventName, raw: MessageEvent): void {
    this.lastEventAt = Date.now();
    if (this.state !== 'open') this.setState('open');
    let data: unknown = raw.data;
    try {
      data = JSON.parse(String(raw.data));
    } catch {
      // A non-JSON payload still proves the stream is alive.
    }
    const event = { name, data, received_at: Date.now() } as KalkiStreamEvent;
    for (const handler of this.handlers) handler(event);
  }

  private scheduleReconnect(): void {
    const delay = Math.min(this.reconnectCapMs, 1_000 * 2 ** this.attempt);
    this.attempt += 1;
    this.setState('closed');
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.refs > 0) this.connect();
    }, delay);
  }

  private teardown(): void {
    if (this.watchdog) clearInterval(this.watchdog);
    this.watchdog = null;
    this.source?.close();
    this.source = null;
  }

  close(): void {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.teardown();
    this.setState('off');
  }

  /** Test seam: force the liveness judgement. */
  markIdleFor(ms: number): void {
    this.lastEventAt = Date.now() - ms;
  }
}

let shared: KalkiStream | null = null;

export function getSharedStream(opts?: StreamOptions): KalkiStream {
  if (!shared) shared = new KalkiStream(opts);
  return shared;
}
