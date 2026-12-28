/**
 * Notification bell: red (band) -> click -> permission -> green (on).
 *
 * - Permission not granted: red bell with "no signal" dot. Clicking opens a
 *   short Hinglish explainer + "Notifications ON karo" button that asks the
 *   browser permission. Allow -> bell turns green instantly + welcome item.
 * - Granted: green bell; unread count badge. Job events are batched into
 *   calm digests (never one popup per job); server prime digests (hourly
 *   LLM-written, /ops/notifications) also fire OS notifications.
 * - One gentle nudge after 20s if permission still untouched (in-app only,
 *   never a forced browser prompt without a user gesture).
 */

'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Bell, BellOff, CheckCheck, Sparkles } from 'lucide-react';

import { getSharedStream } from '../lib/sse';
import {
  JobBatcher,
  NotificationStore,
  browserPermission,
  requestBrowserPermission,
  sessionAlertText,
  tapRequestText,
  type BrowserPermission,
  type NotifItem,
} from '../lib/notifications';
import { request } from '../lib/api';

const NUDGE_KEY = 'kalki-notif-nudge-shown';
const DIGEST_POLL_MS = 60_000;

interface ServerNotification {
  id: string;
  kind: string;
  title_hi: string;
  body_hi: string;
  prime: boolean;
  read: boolean;
  created_at: number;
}

const store = new NotificationStore();
let hydrated = false;

function fmtTime(at: number): string {
  const d = new Date(at);
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const hhmm = d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });
  return sameDay ? hhmm : d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' });
}

export function NotificationBell() {
  const [permission, setPermission] = useState<BrowserPermission>('unsupported');
  const [items, setItems] = useState<NotifItem[]>([]);
  const [open, setOpen] = useState(false);
  const [aiLoading, setAiLoading] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const seenServerIds = useRef<Set<string>>(new Set());

  const unread = items.filter((i) => !i.read).length;
  const granted = permission === 'granted';

  const pushAndMaybeFire = useCallback(
    (item: Omit<NotifItem, 'id' | 'at' | 'read'> & { id?: string; at?: number; read?: boolean }) => {
    // Dropdown is the ONLY surface: nothing pops outside the bell, ever.
    // (Permission state still drives the bell colour; OS firing removed.)
    return store.push(item);
  }, []);

  useEffect(() => {
    if (!hydrated) {
      store.hydrate();
      hydrated = true;
    }
    setItems([...store.items]);
    setPermission(browserPermission());
    const unsub = store.subscribe((next) => setItems([...next]));

    // Live job events -> batched digests (never per-job spam).
    const batcher = new JobBatcher({
      onFlush: (flushItems) => {
        // Routine success digests land pre-read (list only, no badge, no
        // popup); failure digests stay prime/unread.
        for (const it of flushItems) {
          pushAndMaybeFire({ ...it, read: it.kind !== 'job_failed' });
        }
      },
    });
    const stream = getSharedStream();
    const release = stream.retain();
    const unsubStream = stream.subscribe((event) => {
      const data = event.data as unknown as Record<string, unknown>;
      if (event.name === 'job_update') {
        batcher.push({
          kind: String(data.kind ?? 'job'),
          status: String(data.status ?? ''),
          done: typeof data.done === 'number' ? data.done : undefined,
          total: typeof data.total === 'number' ? data.total : undefined,
        });
      } else if (event.name === 'tap_request') {
        const t = tapRequestText();
        pushAndMaybeFire({ title: t.title, body: t.body, kind: 'tap_request', prime: true, at: Date.now() });
      } else if (event.name === 'session_alert') {
        const t = sessionAlertText(String(data.platform ?? ''), String(data.state ?? ''));
        pushAndMaybeFire({ title: t.title, body: t.body, kind: 'session_alert', prime: true, at: Date.now() });
      }
    });
    const ticker = setInterval(() => batcher.tick(), 15_000);

    // Server prime digests (hourly LLM writer) -> poll + merge unseen.
    let cancelled = false;
    const poll = async () => {
      try {
        const page = await request<{ items: ServerNotification[]; unread: number }>('GET', '/ops/notifications?limit=10');
        if (cancelled || !page?.items) return;
        for (const srv of page.items) {
          if (seenServerIds.current.has(srv.id)) continue;
          seenServerIds.current.add(srv.id);
          if (store.items.some((i) => i.id === srv.id)) continue;
          pushAndMaybeFire({
            id: srv.id,
            title: srv.title_hi,
            body: srv.body_hi,
            kind: 'digest',
            prime: srv.prime,
            at: srv.created_at * 1000,
          });
        }
      } catch {
        // bell still works from stream/local items when the API is unreachable
      }
    };
    void poll();
    const pollTimer = setInterval(() => void poll(), DIGEST_POLL_MS);

    // One gentle nudge if permission untouched after 20s on the site.
    let nudgeTimer: ReturnType<typeof setTimeout> | undefined;
    try {
      if (browserPermission() === 'default' && !globalThis.sessionStorage?.getItem(NUDGE_KEY)) {
        nudgeTimer = setTimeout(() => {
          try { globalThis.sessionStorage?.setItem(NUDGE_KEY, '1'); } catch { /* private mode */ }
          pushAndMaybeFire({
            title: 'Upar bell dabao',
            body: 'Notifications ON karo ? kaam khatam hote hi yahin khabar milegi. Spam bilkul nahi.',
            kind: 'system',
            prime: false,
            at: Date.now(),
          });
        }, 20_000);
      }
    } catch {
      // nudge is best-effort only
    }

    const onDocClick = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDocClick);
    document.addEventListener('keydown', onKey);

    return () => {
      cancelled = true;
      unsub();
      unsubStream();
      release();
      clearInterval(ticker);
      clearInterval(pollTimer);
      if (nudgeTimer) clearTimeout(nudgeTimer);
      document.removeEventListener('mousedown', onDocClick);
      document.removeEventListener('keydown', onKey);
    };
  }, [pushAndMaybeFire]);

  const toggle = useCallback(() => {
    setPermission(browserPermission());
    setOpen((v) => !v);
  }, []);

  const enable = useCallback(async () => {
    const ok = await requestBrowserPermission();
    setPermission(browserPermission());
    if (ok) {
      pushAndMaybeFire({
        title: 'Notifications ON ho gaye ?',
        body: 'Ab kaam ki khabar yahin milegi ? batch me, pareshaani nahi.',
        kind: 'system',
        prime: false,
        at: Date.now(),
      });
    }
  }, [pushAndMaybeFire]);

  const askAiStatus = useCallback(async () => {
    setAiLoading(true);
    try {
      const r = await request<{ id: string; title_hi: string; body_hi: string }>(
        'POST', '/ops/notifications/ai-status', { body: {} });
      store.push({ id: r.id, title: r.title_hi, body: r.body_hi, kind: 'digest', prime: false, at: Date.now() });
    } catch {
      pushAndMaybeFire({
        title: 'AI status abhi nahi mila',
        body: 'Thodi der me phir try karo.',
        kind: 'system',
        prime: false,
        at: Date.now(),
      });
    } finally {
      setAiLoading(false);
    }
  }, [pushAndMaybeFire]);

  const markAll = useCallback(() => {
    store.markAllRead();
    void request('POST', '/ops/notifications/read', { body: { all: true } }).catch(() => undefined);
  }, []);

  return (
    <div ref={rootRef} className="relative">
      <button
        type="button"
        onClick={toggle}
        aria-label={granted ? 'Notifications' : 'Notifications band hain ? ON karo'}
        aria-expanded={open}
        title={granted ? 'Notifications' : 'Notifications band hain'}
        className="ux-tap ux-press relative inline-flex min-h-9 min-w-9 items-center justify-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 p-2 transition-colors hover:border-obsidian-600"
      >
        {granted
          ? <Bell className="size-4 text-emerald-400" aria-hidden />
          : <BellOff className="size-4 text-red-400" aria-hidden />}
        {!granted && (
          <span className="absolute right-1 top-1 size-2 rounded-full bg-red-500" aria-hidden />
        )}
        {granted && unread > 0 && (
          <span className="kk-num absolute -right-1 -top-1 inline-flex min-h-4 min-w-4 items-center justify-center rounded-full bg-emerald-500 px-1 text-[10px] font-semibold text-black">
            {unread > 9 ? '9+' : unread}
          </span>
        )}
      </button>

      {open && (
        <div
          role="menu"
          className="absolute right-0 top-[calc(100%+8px)] z-50 w-[min(20rem,calc(100vw-2rem))] overflow-hidden rounded-[var(--radius-lg)] border kk-hairline bg-obsidian-900 shadow-2xl"
        >
          <div className="border-b kk-hairline px-4 py-3">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-sm font-medium text-parchment">
                <Sparkles className="size-4 text-emerald-300" aria-hidden /> AI Status
              </span>
              <button
                type="button"
                onClick={() => void askAiStatus()}
                disabled={aiLoading}
                className="ux-tap rounded-[var(--radius-md)] bg-emerald-500 px-2.5 py-1.5 text-xs font-semibold text-black transition-colors hover:bg-emerald-400 disabled:opacity-60"
              >
                {aiLoading ? 'AI soch raha hai?' : 'Abhi status lo'}
              </button>
            </div>
            <p className="mt-1 text-xs leading-snug text-faint">
              Poora haal ek click me ? ho gaya kaam, chal raha kaam, exact numbers ke saath.
            </p>
          </div>
          {!granted ? (
            <div className="space-y-3 p-4">
              <p className="text-sm font-medium text-parchment">Kaam khatam? Khabar yahin milegi.</p>
              <p className="text-sm leading-snug text-muted">
                Spam bilkul nahi ? saare kaam ek saath gin ke batayenge. Sirf zaroori khabar, wo bhi Hinglish me.
              </p>
              {permission === 'denied' ? (
                <p className="text-xs leading-snug text-red-300">
                  Browser ne mana kar diya hai. Address bar ke lock icon par click karke Notifications allow kar do, phir ye bell hari ho jayegi.
                </p>
              ) : (
                <button
                  type="button"
                  onClick={() => void enable()}
                  className="ux-tap w-full rounded-[var(--radius-md)] bg-emerald-500 px-3 py-2 text-sm font-semibold text-black transition-colors hover:bg-emerald-400"
                >
                  Notifications ON karo
                </button>
              )}
            </div>
          ) : (
            <>
              <div className="flex items-center justify-between border-b kk-hairline px-4 py-2.5">
                <span className="text-sm font-medium text-parchment">Notifications</span>
                {unread > 0 && (
                  <button
                    type="button"
                    onClick={markAll}
                    className="inline-flex items-center gap-1 text-xs text-emerald-300 hover:text-emerald-200"
                  >
                    <CheckCheck className="size-3.5" aria-hidden /> Sab padh liya
                  </button>
                )}
              </div>
              {items.length === 0 ? (
                <p className="px-4 py-6 text-center text-sm text-muted">
                  Abhi koi khabar nahi hai.<br />Kaam hote hi yahin batayenge.
                </p>
              ) : (
                <ul className="max-h-80 overflow-y-auto">
                  {items.map((it) => (
                    <li key={it.id} className="flex gap-2.5 border-b kk-hairline px-4 py-2.5 last:border-0">
                      <span className={`mt-1.5 size-2 shrink-0 rounded-full ${it.read ? 'bg-transparent' : it.prime ? 'bg-emerald-400' : 'bg-emerald-600'}`} aria-hidden />
                      <div className="min-w-0 flex-1">
                        <p className="text-sm font-medium leading-snug text-parchment">{it.title}</p>
                        <p className="whitespace-pre-line text-sm leading-snug text-muted">{it.body}</p>
                        <p className="kk-num mt-0.5 text-[11px] text-faint">{fmtTime(it.at)}</p>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

