import { useEffect, useRef, useState } from 'react';
import { getSharedStream, type KalkiStream, type StreamState } from '../lib/sse';
import { pushToast } from '../lib/toast';
import type { KalkiStreamEvent, StreamEventName } from '../types/api';

export interface UseKalkiSseOptions {
  enabled?: boolean;
  /** Toast live events. Off for screens that render the feed inline. */
  notify?: boolean;
  onEvent?: (event: KalkiStreamEvent) => void;
  stream?: KalkiStream;
}

/**
 * The console's single live channel (§4 GET /stream). Returns connection state plus the last
 * event per name, so a screen can show "last consumer 4 s ago" without owning the socket.
 */
export function useKalkiSse(options: UseKalkiSseOptions = {}) {
  const { enabled = true, notify = true, onEvent, stream } = options;
  const [state, setState] = useState<StreamState>('off');
  const [last, setLast] = useState<Partial<Record<StreamEventName, KalkiStreamEvent>>>({});
  const [counts, setCounts] = useState<Record<StreamEventName, number>>({
    new_consumer: 0,
    job_update: 0,
    session_alert: 0,
    tap_request: 0,
    counter_update: 0,
  });
  const handler = useRef(onEvent);
  handler.current = onEvent;

  useEffect(() => {
    if (!enabled) {
      setState('off');
      return;
    }
    const bus = stream ?? getSharedStream();
    const offState = bus.onState(setState);
    const offEvent = bus.subscribe((event) => {
      setLast((prev) => ({ ...prev, [event.name]: event }));
      setCounts((prev) => ({ ...prev, [event.name]: (prev[event.name] ?? 0) + 1 }));
      if (notify) announce(event);
      handler.current?.(event);
    });
    const release = bus.retain();
    return () => {
      release();
      offState();
      offEvent();
    };
  }, [enabled, notify, stream]);

  return { state, last, counts };
}

function announce(event: KalkiStreamEvent): void {
  const d = event.data as Record<string, unknown>;
  switch (event.name) {
    case 'tap_request':
      pushToast({
        id: `tap-${d.tap_id}`,
        tone: 'tap',
        title: 'Approval waiting',
        body: `${String(d.recipients ?? 1)} recipient${Number(d.recipients ?? 1) === 1 ? '' : 's'} · expires ${String(d.expires_at ?? '')}`,
        ref: String(d.tap_id ?? ''),
        ttlMs: 0,
      });
      break;
    case 'job_update': {
      const ref = String(d.job_id ?? '');
      const status = String(d.status ?? '');
      pushToast({
        // One id per job: each update replaces the previous line instead of leaving a
        // forever-pending "Job running" toast behind when the job finishes.
        id: `job-${ref}`,
        tone: status === 'failed' || status === 'sniped_oom' ? 'bad' : status === 'done' ? 'good' : 'neutral',
        title:
          status === 'done'
            ? 'Job finished'
            : status === 'sniped_oom'
              ? 'Job stopped by the memory guard'
              : status === 'failed'
                ? 'Job failed'
                : 'Job running',
        body: `${String(d.kind ?? 'collection')} · ${String(d.done ?? 0)} of ${String(d.total ?? '?')}`,
        ref,
        ttlMs: status === 'running' || status === 'queued' ? 0 : 5000,
      });
      break;
    }
    case 'session_alert':
      pushToast({
        id: `session-${d.session_id}`,
        tone: d.state === 'needs_verify' ? 'warn' : 'bad',
        title: 'Collection session needs you',
        body: String(d.message ?? ''),
        ttlMs: 8000,
      });
      break;
    case 'new_consumer':
      pushToast({
        id: `consumer-${d.entity_id}`,
        tone: 'neutral',
        title: 'Consumer found',
        body: `${String(d.name ?? 'Unnamed')} · ${String(d.platform ?? '')}`,
        ttlMs: 3500,
      });
      break;
    default:
      break;
  }
}
