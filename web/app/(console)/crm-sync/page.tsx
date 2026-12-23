'use client';

import { useQuery } from '@tanstack/react-query';
import { RefreshCcw } from 'lucide-react';
import type { CrmEventRow, CrmSyncStatus } from '../../../types/api';
import { api } from '../../../lib/api';
import { ago, num, shortId } from '../../../lib/format';
import { ActionButton } from '../../../components/action-button';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState, MissingRead } from '../../../components/empty-state';
import { StatusPill, type PillTone } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { CardSkeleton } from '../../../components/ui/skeleton';

export default function CrmSyncPage() {
  const status = useQuery({
    queryKey: ['crm', 'status'],
    queryFn: () => api.crm.status(),
    refetchInterval: 30_000,
    retry: (count, error) => !isNotFound(error) && count < 2,
  });

  // /crm/status carries the mirror ledger. The dedicated events read only runs when it omits them.
  const eventsFallback = useQuery({
    queryKey: ['crm', 'events'],
    queryFn: () => api.crm.events({ limit: 25 }),
    enabled: Boolean(status.data) && !Array.isArray(status.data?.events),
    retry: false,
  });

  const data = status.data;
  const events: CrmEventRow[] =
    data && Array.isArray(data.events) ? data.events : (eventsFallback.data?.items ?? []);
  const busy = data?.state === 'running';

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="CRM sync"
        blurb="The mirror between your workspace and the CRM. Push writes a lead outward; pull brings a CRM edit back in; reconciliation re-reads both sides instead of trusting the mirror."
        meta={
          data ? (
            <>
              <StatusPill label={crmStateLabel(data.state)} tone={crmStateTone(data.state)} />
              <span className="kk-num text-2xs text-muted">last sync {ago(data.last_sync_at)}</span>
              <span className="kk-num text-2xs text-muted">last reconcile {ago(data.last_reconcile_at)}</span>
            </>
          ) : null
        }
        actions={
          <>
            <ActionButton
              action="crm.sync"
              variant="primary"
              blocked={busy ? 'A sync is already running.' : null}
              invalidate={[['crm']]}
            />
            <ActionButton
              action="crm.reconcile"
              blocked={busy ? 'Wait for the running sync to finish.' : null}
              invalidate={[['crm']]}
            />
          </>
        }
      />

      {status.isPending ? (
        <div className="grid gap-3 md:grid-cols-2">
          <CardSkeleton lines={3} />
          <CardSkeleton lines={3} />
        </div>
      ) : status.isError ? (
        isNotFound(status.error) ? (
          <MissingRead what="The CRM mirror status" gapId="G5" />
        ) : (
          <EmptyState
            title="CRM status could not be loaded"
            nextStep="Retry once. If it keeps failing, check the API lane on the overview screen before running any sync."
            action={
              <Button size="xs" onClick={() => void status.refetch()}>
                Try again
              </Button>
            }
          />
        )
      ) : data ? (
        <>
          <section className="grid grid-cols-2 gap-2 sm:grid-cols-4" aria-label="CRM mirror summary">
            <div className="border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/50 px-3 py-2.5">
              <p className="kk-label">Mirrored</p>
              <p className="kk-num mt-1 text-md text-parchment">{num(data.mirrored)}</p>
            </div>
            <div className="border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/50 px-3 py-2.5">
              <p className="kk-label">Pending</p>
              <p className="kk-num mt-1 text-md text-parchment">{num(data.pending)}</p>
            </div>
            <div className="border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/50 px-3 py-2.5">
              <p className="kk-label">Drift</p>
              <p className={data.drift > 0 ? 'kk-num mt-1 text-md text-verdict-warn' : 'kk-num mt-1 text-md text-parchment'}>
                {num(data.drift)}
              </p>
            </div>
            <div className="border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/50 px-3 py-2.5">
              <p className="kk-label">Webhook</p>
              <p className="mt-1">
                <StatusPill label={webhookLabel(data.webhook.state)} tone={webhookTone(data.webhook.state)} />
              </p>
              {data.webhook.last_status !== null ? (
                <p className="kk-num mt-1 text-2xs text-muted">
                  HTTP {data.webhook.last_status} · {ago(data.webhook.last_at)}
                </p>
              ) : null}
            </div>
          </section>

          {data.drift > 0 ? (
            <div className="kk-panel flex flex-wrap items-center justify-between gap-3 border-l-2 border-l-verdict-warn px-4 py-3">
              <p className="text-sm text-parchment-dim">
                {num(data.drift)} mirrored record{data.drift === 1 ? '' : 's'} no longer match the CRM. Reconcile
                re-reads both sides before anything is overwritten.
              </p>
              <ActionButton action="crm.reconcile" size="xs" blocked={busy ? 'Wait for the running sync.' : null} invalidate={[['crm']]} />
            </div>
          ) : null}

          {data.state === 'error' ? (
            <div className="kk-panel flex flex-wrap items-center justify-between gap-3 border-l-2 border-l-verdict-no px-4 py-3 text-sm text-parchment-dim">
              <span>
                The last mirror run failed. Recent changes below show where it stopped; nothing was retried
                silently.
              </span>
              <ActionButton
                action="crm.sync"
                size="xs"
                variant="outline"
                blocked={busy ? 'Wait for the running sync to finish.' : null}
                invalidate={[['crm']]}
              />
            </div>
          ) : null}

          <Panel
            title="Recent changes"
            hint="Newest first. Push means KALKI wrote to the CRM; pull means the CRM won the last word."
            right={
              <Button
                size="xs"
                variant="quiet"
                icon={<RefreshCcw className="size-3.5" aria-hidden />}
                pending={status.isFetching}
                onClick={() => void status.refetch()}
              >
                Refresh
              </Button>
            }
          >
            {events.length === 0 ? (
              <EmptyState
                size="sm"
                title="No mirror activity yet"
                nextStep="Run a sync to push your first leads into the CRM. Every write and every pulled change lands here with its outcome."
                action={<ActionButton action="crm.sync" invalidate={[['crm']]} />}
              />
            ) : (
              <ul className="divide-y divide-[var(--color-obsidian-800)]">
                {events.map((event) => (
                  <EventLine key={event.event_id} event={event} />
                ))}
              </ul>
            )}
          </Panel>
        </>
      ) : null}
    </div>
  );
}

function EventLine({ event }: { event: CrmEventRow }) {
  return (
    <li className="flex flex-wrap items-start gap-x-3 gap-y-1 py-2.5 first:pt-0 last:pb-0">
      <StatusPill value={event.state} />
      <span className="text-2xs uppercase tracking-wide text-muted">{event.direction}</span>
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm text-parchment">{event.kind}</p>
        <p className="kk-num truncate text-2xs text-muted">
          {event.entity_id ? shortId(event.entity_id) : 'no lead'} · {ago(event.at)}
          {event.detail ? ` · ${event.detail}` : ''}
        </p>
      </div>
    </li>
  );
}

function crmStateLabel(state: CrmSyncStatus['state']): string {
  if (state === 'running') return 'Sync running';
  if (state === 'error') return 'Last run failed';
  return 'Idle';
}

function crmStateTone(state: CrmSyncStatus['state']): PillTone {
  if (state === 'running') return 'info';
  if (state === 'error') return 'bad';
  return 'neutral';
}

function webhookLabel(state: CrmSyncStatus['webhook']['state']): string {
  if (state === 'healthy') return 'Webhook healthy';
  if (state === 'failing') return 'Webhook failing';
  return 'Webhook not reported';
}

function webhookTone(state: CrmSyncStatus['webhook']['state']): PillTone {
  if (state === 'healthy') return 'good';
  if (state === 'failing') return 'bad';
  return 'neutral';
}

function isNotFound(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 404;
}
