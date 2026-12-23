'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Copy, ExternalLink, RefreshCcw } from 'lucide-react';
import type { BrowserSessionRow } from '../../../types/api';
import { api } from '../../../lib/api';
import { ago, clock, num } from '../../../lib/format';
import { pushToast } from '../../../lib/toast';
import { ActionButton } from '../../../components/action-button';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState, MissingRead } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { CardSkeleton } from '../../../components/ui/skeleton';

interface LiveScreen {
  url: string;
  expires_at: string;
  label: string;
}

export default function SessionsPage() {
  const [live, setLive] = useState<LiveScreen | null>(null);

  const sessions = useQuery({
    queryKey: ['sessions'],
    queryFn: () => api.sessions.list(),
    refetchInterval: 60_000,
    retry: (count, error) => !isNotFound(error) && count < 2,
  });

  const items = sessions.data?.items ?? [];
  const active = items.filter((session) => session.state === 'active').length;
  const needsVerify = items.filter((session) => session.state === 'needs_verify').length;
  const paused = items.filter((session) => session.state === 'paused').length;

  return (
    <div className="space-y-4">
      <PageHeader
        title="Collection sessions"
        blurb="One card per signed-in collector browser. A session that needs verification or has expired stops collecting until a human fixes it."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">{num(items.length)} sessions</span>
            <span className="kk-num text-2xs text-muted">{num(active)} active</span>
            <span className="kk-num text-2xs text-muted">{num(needsVerify)} need verification</span>
            <span className="kk-num text-2xs text-muted">{num(paused)} paused</span>
          </>
        }
        actions={
          <Button
            icon={<RefreshCcw className="size-3.5" aria-hidden />}
            pending={sessions.isFetching}
            onClick={() => void sessions.refetch()}
          >
            Reload sessions
          </Button>
        }
      />

      {live ? (
        <Panel
          title="Live screen ready"
          hint={`Opened for ${live.label} · expires ${clock(live.expires_at)} IST`}
          right={
            <Button size="xs" variant="quiet" onClick={() => setLive(null)}>
              Close
            </Button>
          }
        >
          <div className="space-y-2.5">
            <a
              href={live.url}
              target="_blank"
              rel="noreferrer noopener"
              className="inline-flex items-start gap-1.5 break-all text-sm text-gold-300 underline underline-offset-4 hover:text-gold-500"
            >
              <ExternalLink className="mt-0.5 size-3.5 shrink-0" aria-hidden />
              {live.url}
            </a>
            <div className="flex flex-wrap items-center gap-2">
              <Button size="xs" icon={<Copy className="size-3.5" aria-hidden />} onClick={() => void copyText(live.url)}>
                Copy link
              </Button>
              <p className="text-2xs text-muted">
                The link is short-lived and grants control of the signed-in browser. Treat it like the account
                password it is, and close the screen when you are done.
              </p>
            </div>
          </div>
        </Panel>
      ) : null}

      {sessions.isPending ? (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          <CardSkeleton lines={2} />
          <CardSkeleton lines={2} />
          <CardSkeleton lines={2} />
        </div>
      ) : sessions.isError ? (
        isNotFound(sessions.error) ? (
          <MissingRead what="The collection session read" gapId="G13" />
        ) : (
          <EmptyState
            title="Sessions could not be loaded"
            nextStep="Retry once. If it still fails, the gateway or the collector lane is down; the overview screen's health check says which."
            action={
              <Button size="xs" onClick={() => void sessions.refetch()}>
                Try again
              </Button>
            }
          />
        )
      ) : items.length === 0 ? (
        <EmptyState
          title="No collection session is connected"
          nextStep="A session appears here the moment an operator signs a collector browser into a platform account. Until one does, no public signal can be collected for this workspace."
          action={
            <Button size="xs" onClick={() => void sessions.refetch()} pending={sessions.isFetching}>
              Check again
            </Button>
          }
        />
      ) : (
        <div className="ux-stagger grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {items.map((session) => (
            <SessionCard key={session.session_id} session={session} onLive={setLive} />
          ))}
        </div>
      )}
    </div>
  );
}

function SessionCard({ session, onLive }: { session: BrowserSessionRow; onLive: (screen: LiveScreen) => void }) {
  const busy = session.state === 'needs_verify' || session.state === 'expired';

  return (
    <article className="kk-panel ux-lift flex flex-col gap-3 p-4">
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h2 className="truncate text-md text-parchment">{session.account_label}</h2>
          <p className="kk-num text-2xs text-muted">
            {session.platform} · {session.proxy_region ?? 'no proxy region'}
          </p>
        </div>
        <StatusPill value={session.state} />
      </header>

      <dl className="grid grid-cols-2 gap-2 text-2xs">
        <div>
          <dt className="kk-label">Collected 24h</dt>
          <dd className="kk-num text-parchment">{num(session.collected_24h)}</dd>
        </div>
        <div>
          <dt className="kk-label">Last collected</dt>
          <dd className="text-parchment">{ago(session.last_collected_at)}</dd>
        </div>
      </dl>

      {session.state === 'needs_verify' ? (
        <p className="rounded-[var(--radius-sm)] border border-verdict-warn/40 bg-verdict-warn/10 px-2.5 py-1.5 text-2xs text-verdict-warn">
          The platform is asking for a human check. Verify, then open the live screen if the check needs a click.
        </p>
      ) : null}
      {session.state === 'expired' ? (
        <p className="rounded-[var(--radius-sm)] border border-verdict-no/40 bg-verdict-no/10 px-2.5 py-1.5 text-2xs text-verdict-no">
          The sign-in expired. Nothing can be collected until the collector is signed in again.
        </p>
      ) : null}

      <div className="flex flex-wrap items-center gap-2 border-t kk-hairline pt-3">
        <ActionButton
          action="sessions.verify"
          size="xs"
          body={{ session_id: session.session_id }}
          invalidate={[['sessions']]}
        />
        <ActionButton
          action="sessions.pause"
          size="xs"
          variant="quiet"
          params={{ id: session.session_id }}
          blocked={
            session.state === 'paused'
              ? 'This session is already paused.'
              : session.state === 'expired'
                ? 'An expired session must be signed in again.'
                : null
          }
          invalidate={[['sessions']]}
        />
        <ActionButton
          action="sessions.novnc"
          size="xs"
          variant="primary"
          body={{ session_id: session.session_id }}
          blocked={
            !session.novnc_available
              ? 'No live screen is exposed for this session.'
              : busy
                ? 'Fix the session state first.'
                : null
          }
          onDone={(result) => {
            const screen = result as { url: string; expires_at: string };
            onLive({ url: screen.url, expires_at: screen.expires_at, label: session.account_label });
          }}
        />
      </div>
    </article>
  );
}

async function copyText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    pushToast({ id: `copy-${Date.now()}`, tone: 'good', title: 'Copied to the clipboard' });
  } catch {
    pushToast({ id: `copy-${Date.now()}`, tone: 'warn', title: 'The browser refused clipboard access' });
  }
}

function isNotFound(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 404;
}
