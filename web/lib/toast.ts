import { useSyncExternalStore } from 'react';

export type ToastTone = 'neutral' | 'good' | 'bad' | 'warn' | 'tap';

export interface Toast {
  id: string;
  tone: ToastTone;
  title: string;
  body?: string;
  /** Set while a job is in flight: the SSE job_update settles the same toast. */
  pending?: boolean;
  /** Correlation to a gateway job or tap, shown so a client can quote it. */
  ref?: string;
  /** 0 keeps a toast until dismissed — used for expired approvals. */
  ttlMs?: number;
  createdAt: number;
}

type Listener = () => void;

let toasts: Toast[] = [];
const listeners = new Set<Listener>();
const timers = new Map<string, ReturnType<typeof setTimeout>>();

function emit(): void {
  for (const fn of listeners) fn();
}

function subscribe(fn: Listener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

function id(): string {
  return typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `t-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

export function pushToast(input: Omit<Toast, 'createdAt'> & { createdAt?: number }): Toast {
  const toast: Toast = { ...input, createdAt: input.createdAt ?? Date.now() };
  // Same id = same fact: replace instead of stacking a duplicate line.
  const existingTimer = timers.get(toast.id);
  if (existingTimer) clearTimeout(existingTimer);
  toasts = [toast, ...toasts.filter((t) => t.id !== toast.id)].slice(0, 5);
  scheduleExpiry(toast);
  emit();
  return toast;
}

function scheduleExpiry(toast: Toast): void {
  const ttl = toast.ttlMs ?? (toast.pending ? 0 : toast.tone === 'bad' ? 7000 : 4500);
  if (!ttl) return;
  const existing = timers.get(toast.id);
  if (existing) clearTimeout(existing);
  timers.set(
    toast.id,
    setTimeout(() => dismissToast(toast.id), ttl),
  );
}

export function updateToast(idValue: string, patch: Partial<Omit<Toast, 'id'>>): void {
  if (!toasts.some((t) => t.id === idValue)) return;
  toasts = toasts.map((t) => (t.id === idValue ? { ...t, ...patch } : t));
  const next = toasts.find((t) => t.id === idValue);
  if (next) scheduleExpiry(next);
  emit();
}

export function dismissToast(idValue: string): void {
  const timer = timers.get(idValue);
  if (timer) clearTimeout(timer);
  timers.delete(idValue);
  const before = toasts.length;
  toasts = toasts.filter((t) => t.id !== idValue);
  if (toasts.length !== before) emit();
}

export function clearToasts(): void {
  for (const timer of timers.values()) clearTimeout(timer);
  timers.clear();
  toasts = [];
  emit();
}

export function getToasts(): Toast[] {
  return toasts;
}

export function useToastStore(): Toast[] {
  return useSyncExternalStore(subscribe, getToasts, getToasts);
}
