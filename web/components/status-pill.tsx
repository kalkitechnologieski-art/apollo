import { clsx } from 'clsx';

export type PillTone = 'neutral' | 'good' | 'warn' | 'bad' | 'info' | 'gold';

const TONES: Record<PillTone, string> = {
  neutral: 'border-obsidian-600 bg-obsidian-800 text-parchment-dim',
  good: 'border-verdict-yes/45 bg-verdict-yes/10 text-verdict-yes',
  warn: 'border-verdict-warn/45 bg-verdict-warn/10 text-verdict-warn',
  bad: 'border-verdict-no/45 bg-verdict-no/10 text-verdict-no',
  info: 'border-verdict-cool/45 bg-verdict-cool/10 text-verdict-cool',
  gold: 'border-gold-600/60 bg-gold-500/12 text-gold-300',
};

/** One mapping table so a status reads the same in a grid cell, a drawer and a toast. */
const STATE_TONES: Record<string, { tone: PillTone; label: string }> = {
  active: { tone: 'good', label: 'Active' },
  running: { tone: 'info', label: 'Running' },
  queued: { tone: 'neutral', label: 'Queued' },
  pending: { tone: 'warn', label: 'Waiting for approval' },
  done: { tone: 'good', label: 'Done' },
  ok: { tone: 'good', label: 'Healthy' },
  up: { tone: 'good', label: 'Up' },
  live: { tone: 'good', label: 'Live' },
  starting: { tone: 'warn', label: 'Starting' },
  healthy: { tone: 'good', label: 'Healthy' },
  idle: { tone: 'neutral', label: 'Idle' },
  failed: { tone: 'bad', label: 'Failed' },
  sniped_oom: { tone: 'bad', label: 'Stopped by memory guard' },
  degraded: { tone: 'warn', label: 'Degraded' },
  down: { tone: 'bad', label: 'Down' },
  paused: { tone: 'warn', label: 'Paused' },
  needs_verify: { tone: 'warn', label: 'Needs verification' },
  expired: { tone: 'bad', label: 'Expired' },
  cooling: { tone: 'warn', label: 'Cooling down' },
  blocked: { tone: 'bad', label: 'Blocked' },
  suspended: { tone: 'bad', label: 'Suspended' },
  approved: { tone: 'good', label: 'Approved' },
  rejected: { tone: 'neutral', label: 'Rejected' },
  staged: { tone: 'gold', label: 'Awaiting tap' },
  revoked: { tone: 'neutral', label: 'Revoked' },
  invited: { tone: 'info', label: 'Invited' },
  suppressed: { tone: 'neutral', label: 'Suppressed' },
  competitor: { tone: 'warn', label: 'Competitor' },
  bot: { tone: 'bad', label: 'Automated account' },
  consumer: { tone: 'good', label: 'Consumer' },
  denied: { tone: 'warn', label: 'Denied' },
};

/**
 * Human copy for a status token. A payload field can be absent (the gateway's health
 * body is not the shape this screen was written against), so a missing or non-string
 * value reads "Unknown" instead of reaching `.replace` and taking the page down.
 */
export function statusFor(value: string | null | undefined): { tone: PillTone; label: string } {
  const token = value === null || value === undefined ? '' : String(value).trim();
  if (!token) return { tone: 'neutral', label: 'Unknown' };
  return STATE_TONES[token] ?? { tone: 'neutral', label: token.replace(/_/g, ' ') };
}

export function StatusPill({
  value,
  label,
  tone,
  count,
  className,
}: {
  value?: string;
  label?: string;
  tone?: PillTone;
  count?: number;
  className?: string;
}) {
  const resolved = statusFor(value);
  return (
    <span
      className={clsx(
        'inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-2 py-0.5 text-2xs font-medium shadow-[inset_0_1px_0_rgb(255_255_255/0.04)]',
        TONES[tone ?? resolved.tone],
        className,
      )}
    >
      <span aria-hidden className="size-1.5 rounded-full bg-current opacity-80" />
      {label ?? resolved.label}
      {count !== undefined ? <span className="kk-num text-parchment-dim">{count}</span> : null}
    </span>
  );
}

export function StagePill({ stage }: { stage: number }) {
  const labels = ['Raw hit', 'Contactable', 'Firmographic', 'Enriched', 'Ready to work'];
  const label = labels[stage] ?? `Stage ${stage}`;
  return (
    <span className="inline-flex items-center gap-1.5 text-2xs text-parchment-dim">
      <span aria-hidden className="flex gap-0.5">
        {[0, 1, 2, 3, 4].map((i) => (
          <span
            key={i}
            aria-hidden
            className={clsx('h-3 w-1 rounded-[1px]', i <= stage ? 'bg-silver-300' : 'bg-obsidian-600')}
          />
        ))}
      </span>
      {label}
    </span>
  );
}
