import { useEffect, useState } from 'react';
import { Clock3, Hash, Quote } from 'lucide-react';
import { clsx } from 'clsx';
import type { TapAction, TapRow } from '../types/api';
import { countdownLabel, num, secondsLeft, clock } from '../lib/format';
import { dismissToast } from '../lib/toast';
import { ActionButton } from './action-button';
import { StatusPill } from './status-pill';

const ACTION_COPY: Record<TapAction, { subject: string; verb: string }> = {
  send_email: { subject: 'email', verb: 'send' },
  send_whatsapp: { subject: 'WhatsApp message', verb: 'send' },
  publish: { subject: 'post', verb: 'publish' },
  spend: { subject: 'charge', verb: 'charge' },
  export: { subject: 'export file', verb: 'release' },
  crm_write: { subject: 'CRM record', verb: 'write' },
};

/**
 * The Tap Law surface. A card shows the exact outbound body, the hash the capability is bound to,
 * and the seconds left — and the approve control states what will happen, in those words.
 */
export function TapCard({ tap, onDecision }: { tap: TapRow; onDecision?: () => void }) {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (tap.status !== 'staged') return;
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, [tap.status]);

  const remaining = secondsLeft(tap.expires_at, now);
  const expired = tap.status === 'staged' && remaining <= 0;

  // The window closed: pull the sticky "Approval waiting" toast instead of leaving a dead control.
  useEffect(() => {
    if (expired) dismissToast(`tap-${tap.tap_id}`);
  }, [expired, tap.tap_id]);
  const copy = ACTION_COPY[tap.action] ?? { subject: 'action', verb: 'run' };
  const recipientText = `${num(tap.recipients)} recipient${tap.recipients === 1 ? '' : 's'}`;
  const share = Math.max(0, Math.min(1, remaining / 60));

  return (
    <article
      className={clsx(
        'kk-panel overflow-hidden border-l-2',
        expired || tap.status !== 'staged' ? 'border-l-obsidian-600 opacity-80' : 'border-l-gold-500',
      )}
    >
      <header className="flex flex-wrap items-start justify-between gap-3 border-b kk-hairline px-4 py-3">
        <div className="min-w-0">
          <h3 className="text-md text-parchment">
            {copy.verb[0]?.toUpperCase() + copy.verb.slice(1)} {copy.subject} to {recipientText}
          </h3>
          <p className="kk-num mt-0.5 text-2xs text-muted">
            {tap.method} {tap.path} · staged by {tap.requested_by} at {clock(tap.requested_at)} · lane{' '}
            {tap.lane}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {tap.cap_remaining !== undefined && tap.cap_remaining !== null ? (
            <span className="kk-num text-2xs text-muted">{num(tap.cap_remaining)} left today</span>
          ) : null}
          <StatusPill value={expired ? 'expired' : tap.status} />
        </div>
      </header>

      <div className="grid gap-3 px-4 py-3 lg:grid-cols-[minmax(0,1fr)_16rem]">
        <div>
          <div className="kk-label mb-1.5 flex items-center gap-1.5">
            <Quote className="size-3" aria-hidden /> Exact body that will leave the platform
          </div>
          <pre className="kk-num max-h-52 overflow-auto rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 p-3 text-2xs leading-relaxed text-parchment-dim">
            {JSON.stringify(tap.body, null, 2)}
          </pre>
          <p className="mt-1.5 flex flex-wrap items-center gap-1.5 text-2xs text-muted">
            <Hash className="size-3" aria-hidden />
            sha256
            <code className="kk-num break-all text-parchment-dim" title={tap.body_sha256}>
              {tap.body_sha256.slice(0, 24)}
            </code>
            <span className="text-faint">The approval is bound to this hash; a changed body cannot be sent.</span>
          </p>
          {tap.recipients_preview.length > 0 ? (
            <p className="mt-1.5 text-2xs text-muted">
              Goes to: <span className="text-parchment-dim">{tap.recipients_preview.join(', ')}</span>
              {tap.recipients > tap.recipients_preview.length ? ` and ${num(tap.recipients - tap.recipients_preview.length)} more` : ''}
            </p>
          ) : null}
        </div>

        <div className="flex flex-col justify-between gap-3 border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/60 p-3">
          <div>
            <div className="kk-label flex items-center gap-1.5">
              <Clock3 className="size-3" aria-hidden /> Capability window
            </div>
            <p className="kk-num mt-1 text-xl text-gold-500">{countdownLabel(remaining)}</p>
            <div className="mt-2 h-1 overflow-hidden rounded-full bg-obsidian-700" aria-hidden>
              <div
                className={clsx(
                  'h-full origin-left transition-transform duration-500',
                  remaining < 15 ? 'bg-verdict-no' : 'bg-gold-500',
                )}
                style={{ transform: `scaleX(${share})` }}
              />
            </div>
            <p className="mt-2 text-2xs leading-relaxed text-muted">
              {expired
                ? 'This window closed. Nothing was sent. Stage the action again to get a new 60 second approval.'
                : 'Single-use. It expires on its own if nobody taps it.'}
            </p>
          </div>

          {!expired && tap.status === 'staged' ? (
            <div className="flex flex-col gap-2">
              <ActionButton
                action="taps.approve"
                variant="primary"
                params={{ id: tap.tap_id }}
                detail={` to ${recipientText}`}
                invalidate={[['taps'], ['crm'], ['ops']]}
                onDone={onDecision}
              />
              <ActionButton
                action="taps.reject"
                variant="ghost"
                params={{ id: tap.tap_id }}
                invalidate={[['taps']]}
                onDone={onDecision}
              />
            </div>
          ) : null}
        </div>
      </div>
    </article>
  );
}
