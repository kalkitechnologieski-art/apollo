/**
 * Smart notifications: batched, Hinglish, calm.
 *
 * Job events arrive one by one (SSE job_update). Showing one notification per
 * job is spam, so successes accumulate in a batcher and flush as ONE digest
 * ("8 kaam ho gaye ?") either at 8 events or every 60 seconds. Failures and
 * approval requests are prime: they flush immediately but still coalesce
 * (3 failures inside a minute = one message, not three).
 *
 * Server digests (hourly LLM-written prime items from /ops/notifications)
 * arrive through the same store; OS notifications fire only for prime items
 * and digests ? never per job.
 */

export type NotifKind = 'digest' | 'job_done' | 'job_failed' | 'tap_request' | 'session_alert' | 'system';

export interface NotifItem {
  id: string;
  title: string;
  body: string;
  kind: NotifKind;
  prime: boolean;
  at: number;
  read: boolean;
}

export interface JobEventLike {
  kind: string;
  status: string;
  done?: number;
  total?: number;
}

const KIND_LABELS: Record<string, string> = {
  enrich: 'Enrichment',
  verify: 'Verification',
  enrich_website: 'Website check',
  contact: 'Contact dhoondna',
  sync: 'Sync',
};

export function kindLabel(kind: string): string {
  return KIND_LABELS[kind] || kind.replace(/[_-]+/g, ' ');
}

export function jobDoneText(kind: string, done?: number, total?: number): { title: string; body: string } {
  const label = kindLabel(kind);
  if (typeof done === 'number' && typeof total === 'number' && total > 0) {
    return { title: 'Kaam chal raha hai', body: `${label}: ${done}/${total} ho gaya` };
  }
  return { title: 'Ho gaya ?', body: `${label} complete ho gaya.` };
}

export function jobFailedText(kind: string, count = 1): { title: string; body: string } {
  const label = kindLabel(kind);
  if (count > 1) {
    return { title: 'Kuch kaam atke hain', body: `${count} ${label} wale kaam fail hue ? hum dekh rahe hain.` };
  }
  return { title: 'Ek kaam atka hai', body: `${label} fail hua ? hum dekh rahe hain.` };
}

export function digestText(doneByKind: Record<string, number>): { title: string; body: string } {
  const parts = Object.entries(doneByKind).map(([k, n]) => `${n} ${kindLabel(k)}`);
  const total = Object.values(doneByKind).reduce((a, b) => a + b, 0);
  return {
    title: 'Ho gaya ?',
    body: `${total} kaam ho gaye (${parts.join(', ')}). Sab set hai.`,
  };
}

export function tapRequestText(): { title: string; body: string } {
  return { title: 'Approval chahiye', body: 'Ek action aapke tap ka wait kar raha hai.' };
}

export function sessionAlertText(platform: string, state: string): { title: string; body: string } {
  return { title: 'Session dhyaan maangta hai', body: `${platform}: ${state}` };
}

export interface BatcherOptions {
  batchSize?: number;
  flushIntervalMs?: number;
  now?: () => number;
  onFlush: (items: Omit<NotifItem, 'id' | 'at' | 'read'>[]) => void;
}

/** Coalesces job events into calm digests. Failures flush fast, successes batch. */
export class JobBatcher {
  private done = new Map<string, number>();
  private failures = new Map<string, number>();
  private lastFlushAt: number;
  private readonly batchSize: number;
  private readonly flushIntervalMs: number;
  private readonly now: () => number;
  private readonly onFlush: BatcherOptions['onFlush'];

  constructor(opts: BatcherOptions) {
    this.batchSize = opts.batchSize ?? 25;
    this.flushIntervalMs = opts.flushIntervalMs ?? 600_000;
    this.now = opts.now ?? (() => Date.now());
    this.onFlush = opts.onFlush;
    this.lastFlushAt = this.now();
  }

  push(event: JobEventLike): void {
    const kind = event.kind || 'job';
    if (event.status === 'done' || event.status === 'completed') {
      this.done.set(kind, (this.done.get(kind) ?? 0) + 1);
      const total = [...this.done.values()].reduce((a, b) => a + b, 0);
      if (total >= this.batchSize) this.flush();
      return;
    }
    if (event.status === 'failed' || event.status === 'error') {
      this.failures.set(kind, (this.failures.get(kind) ?? 0) + 1);
      const ftotal = [...this.failures.values()].reduce((a, b) => a + b, 0);
      if (ftotal >= 3) this.flush();
    }
  }

  /** Call periodically (e.g. every 15s): flush successes older than the interval. */
  tick(): void {
    if (this.now() - this.lastFlushAt >= this.flushIntervalMs) this.flush();
  }

  flush(): void {
    const items: Omit<NotifItem, 'id' | 'at' | 'read'>[] = [];
    if (this.done.size > 0) {
      const { title, body } = digestText(Object.fromEntries(this.done));
      items.push({ title, body, kind: 'digest', prime: false });
    }
    for (const [kind, count] of this.failures) {
      const { title, body } = jobFailedText(kind, count);
      items.push({ title, body, kind: 'job_failed', prime: true });
    }
    this.done.clear();
    this.failures.clear();
    this.lastFlushAt = this.now();
    if (items.length) this.onFlush(items);
  }

  get pendingCount(): number {
    return [...this.done.values()].reduce((a, b) => a + b, 0)
      + [...this.failures.values()].reduce((a, b) => a + b, 0);
  }
}

const STORAGE_KEY = 'kalki-notifications-v1';
const MAX_ITEMS = 30;

type Listener = (items: NotifItem[]) => void;

export class NotificationStore {
  items: NotifItem[] = [];
  private listeners = new Set<Listener>();

  hydrate(): void {
    try {
      const raw = globalThis.localStorage?.getItem(STORAGE_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw) as NotifItem[];
      if (Array.isArray(parsed)) this.items = parsed.slice(0, MAX_ITEMS);
    } catch {
      this.items = [];
    }
  }

  private persist(): void {
    try {
      globalThis.localStorage?.setItem(STORAGE_KEY, JSON.stringify(this.items.slice(0, MAX_ITEMS)));
    } catch {
      // storage full/blocked: notifications still work in-memory
    }
  }

  subscribe(fn: Listener): () => void {
    this.listeners.add(fn);
    return () => { this.listeners.delete(fn); };
  }

  get unreadCount(): number {
    return this.items.filter((i) => !i.read).length;
  }

  push(item: Omit<NotifItem, 'id' | 'at' | 'read'> & { id?: string; at?: number; read?: boolean }): NotifItem {
    const full: NotifItem = {
      id: item.id ?? `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      at: item.at ?? Date.now(),
      read: false,
      ...item,
    };
    this.items = [full, ...this.items.filter((i) => i.id !== full.id)].slice(0, MAX_ITEMS);
    this.persist();
    this.emit();
    return full;
  }

  markAllRead(): void {
    this.items = this.items.map((i) => (i.read ? i : { ...i, read: true }));
    this.persist();
    this.emit();
  }

  private emit(): void {
    for (const fn of this.listeners) fn(this.items);
  }
}

export type BrowserPermission = 'granted' | 'denied' | 'default' | 'unsupported';

export function browserPermission(): BrowserPermission {
  const Ctor = (globalThis as { Notification?: typeof Notification }).Notification;
  if (!Ctor) return 'unsupported';
  return Ctor.permission as BrowserPermission;
}

export async function requestBrowserPermission(): Promise<boolean> {
  const Ctor = (globalThis as { Notification?: typeof Notification }).Notification;
  if (!Ctor) return false;
  try {
    const result = await Ctor.requestPermission();
    return result === 'granted';
  } catch {
    return false;
  }
}

export function fireOsNotification(title: string, body: string, prime: boolean): boolean {
  const Ctor = (globalThis as { Notification?: typeof Notification }).Notification;
  if (!Ctor || Ctor.permission !== 'granted') return false;
  try {
    new Ctor(title, { body, tag: prime ? 'kalki-prime' : 'kalki-digest', silent: false });
    return true;
  } catch {
    return false;
  }
}

