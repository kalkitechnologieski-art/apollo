'use client';

import { useQuery } from '@tanstack/react-query';
import Link from 'next/link';
import { ShieldCheck } from 'lucide-react';
import { api } from '../../../lib/api';
import { clock, num } from '../../../lib/format';
import { useKalkiSse } from '../../../hooks/use-kalki-sse';
import { ActionButton } from '../../../components/action-button';
import { TapCard } from '../../../components/tap-card';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Ticker } from '../../../components/ui/ticker';
import { CardSkeleton } from '../../../components/ui/skeleton';

export default function TapsPage() {
  const taps = useQuery({
    queryKey: ['taps'],
    queryFn: () => api.taps.list(),
    refetchInterval: 20_000,
  });

  const items = taps.data?.items ?? [];
  const staged = items.filter((tap) => tap.status === 'staged');
  const history = items.filter((tap) => tap.status !== 'staged');

  // The 60 second window makes a 20 s poll feel slow: refresh the moment the stream
  // announces a new tap, so the card is on screen while it is still actionable.
  useKalkiSse({
    notify: false,
    onEvent: (event) => {
      if (event.name === 'tap_request') void taps.refetch();
    },
  });

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Approvals"
        blurb="Nothing leaves this platform without a human tap. Each card shows the exact body, the hash it is bound to, and the seconds left before the window closes."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">
              <Ticker value={staged.length} /> waiting
            </span>
            <span className="kk-num text-2xs text-muted">
              <Ticker value={history.length} /> decided
            </span>
          </>
        }
        actions={
          <ActionButton
            action="taps.reload"
            icon={<ShieldCheck className="size-3.5" aria-hidden />}
            invalidate={[['taps']]}
          />
        }
      />

      {taps.isPending ? (
        <div className="space-y-3">
          <CardSkeleton lines={3} />
          <CardSkeleton lines={3} />
        </div>
      ) : taps.isError ? (
        <EmptyState
          title="The approval queue could not be loaded"
          nextStep="Reload it once. If it still fails, do not assume the queue is empty: check the API lane on the overview screen first."
          action={<ActionButton action="taps.reload" invalidate={[['taps']]} />}
        />
      ) : items.length === 0 ? (
        <EmptyState
          icon={<ShieldCheck className="size-5" aria-hidden />}
          title="Nothing is waiting for approval"
          nextStep="When an operator stages a send, publish, spend or export, it appears here with the exact body and a 60 second window. Stage one from a lead's drawer."
          action={
            <Link
              href="/leads"
              className="rounded-[var(--radius-md)] border kk-hairline px-3 py-1.5 text-sm hover:bg-obsidian-800"
            >
              Go to leads
            </Link>
          }
        />
      ) : (
        <>
          {staged.length > 0 ? (
            <section className="space-y-3" aria-label="Waiting for approval">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <h2 className="text-sm font-medium text-parchment">Waiting for approval</h2>
                <p className="text-2xs text-muted">
                  Read the body below, then tap. Approving executes it immediately.
                </p>
              </div>
              {staged.map((tap) => (
                <TapCard key={tap.tap_id} tap={tap} onDecision={() => void taps.refetch()} />
              ))}
            </section>
          ) : (
            <EmptyState
              size="sm"
              icon={<ShieldCheck className="size-5" aria-hidden />}
              title="The approval queue is clear"
              nextStep="Nothing is waiting to leave the platform right now. The most recent decisions are below."
            />
          )}

          <Panel
            title="Recent decisions"
            hint="Approved, rejected and expired capabilities. A tap is single-use and can never be replayed."
          >
            {history.length === 0 ? (
              <EmptyState
                size="sm"
                title="No decisions have been made yet"
                nextStep="The first approval or rejection you make will be listed here with its action and recipient count."
              />
            ) : (
              <ul className="divide-y divide-[var(--color-obsidian-800)]">
                {history.slice(0, 20).map((tap) => (
                  <li key={tap.tap_id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 first:pt-0 last:pb-0">
                    <StatusPill value={tap.status} />
                    <span className="text-sm text-parchment">{tap.action.replace(/_/g, ' ')}</span>
                    <span className="kk-num text-2xs text-muted">
                      {num(tap.recipients)} recipient{tap.recipients === 1 ? '' : 's'} · requested{' '}
                      {clock(tap.requested_at)}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>
        </>
      )}
    </div>
  );
}
