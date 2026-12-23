'use client';

import { useQuery } from '@tanstack/react-query';
import Link from 'next/link';
import { ArrowUpRight, CircleDashed, ShieldCheck, Zap } from 'lucide-react';
import { api } from '../../lib/api';
import { ago, clock, num } from '../../lib/format';
import { useKalkiSse } from '../../hooks/use-kalki-sse';
import { usePermission, useSession } from '../../hooks/use-permission';
import { ActionButton } from '../../components/action-button';
import { PageHeader, Panel } from '../../components/page-header';
import { EmptyState, MissingRead } from '../../components/empty-state';
import { StatusPill, statusFor } from '../../components/status-pill';
import { Button } from '../../components/ui/button';
import { CardSkeleton } from '../../components/ui/skeleton';
import { Ticker } from '../../components/ui/ticker';
import { clsx } from 'clsx';

const FUNNEL = [
  { key: 'consumers_found', label: 'Found', href: '/leads', note: 'new consumers today' },
  { key: 'enriched', label: 'Enriched', href: '/leads', note: 'firmographics attached' },
  { key: 'verified', label: 'Verified', href: '/leads', note: 'contact route confirmed' },
  { key: 'taps_approved', label: 'Approved', href: '/taps', note: 'tapped by a human' },
  { key: 'sent', label: 'Sent', href: '/crm-sync', note: 'actually left the platform' },
] as const;

export default function OverviewPage() {
  const { brand, me } = useSession();
  const { can } = usePermission();
  const { counts, state } = useKalkiSse({ enabled: true });

  const counters = useQuery({
    queryKey: ['ops', 'counters'],
    queryFn: () => api.ops.counters({ days: 1 }),
    refetchInterval: 30_000,
  });
  const health = useQuery({ queryKey: ['ops', 'health'], queryFn: () => api.ops.health(), refetchInterval: 60_000 });
  const taps = useQuery({ queryKey: ['taps'], queryFn: () => api.taps.list(), refetchInterval: 20_000 });
  const jobs = useQuery({ queryKey: ['enrich', 'jobs'], queryFn: () => api.enrich.jobs({ limit: 8 }) });

  const today = counters.data?.items?.[0];
  const staged = (taps.data?.items ?? []).filter((tap) => tap.status === 'staged');
  const running = (jobs.data?.items ?? []).filter((job) => job.status === 'running' || job.status === 'queued');
  const max = Math.max(1, today?.consumers_found ?? 1);

  return (
    <div className="ux-stagger space-y-5">
      <PageHeader
        title={`${brand?.org_name ?? me?.org8 ?? 'Your'} workspace`}
        blurb="What the pipeline did today, what is running now, and what is waiting for your approval."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">counters {clock(new Date().toISOString())} IST</span>
            <span className="text-2xs text-muted">
              live events: {num(counts.new_consumer)} found · {num(counts.job_update)} job updates
            </span>
            <span className="text-2xs text-muted">stream {state}</span>
          </>
        }
        actions={
          <>
            <ActionButton action="ops.health" variant="outline" />
            {can('ops.control') ? <ActionButton action="ops.canary" variant="quiet" icon={<Zap className="size-3.5" />} /> : null}
          </>
        }
      />

      <section className="kk-panel overflow-hidden">
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b kk-hairline px-4 py-2.5">
          <h2 className="text-sm font-medium text-parchment">Today’s funnel</h2>
          <p className="text-2xs text-muted">
            Nothing reaches “Sent” without a tap. The gap between Approved and Sent is the lane reporting back.
          </p>
        </div>

        {counters.isPending ? (
          <div className="p-4">
            <CardSkeleton lines={2} />
          </div>
        ) : counters.isError ? (
          <div className="p-4">
            {isNotFound(counters.error) ? (
              <MissingRead what="Today’s counters" gapId="G8" />
            ) : (
              <EmptyState
                size="sm"
                title="Today’s counters could not be loaded"
                nextStep="Retry the read. If it keeps failing, your session or the gateway is the problem, not the data."
                action={
                  <Button size="xs" onClick={() => void counters.refetch()}>
                    Try again
                  </Button>
                }
              />
            )}
          </div>
        ) : !today ? (
          <div className="p-4">
            <EmptyState
              size="sm"
              title="No counters have been written for today yet"
              nextStep="The worker writes one row per day as it collects. Run a poll from the signals screen to create the first activity."
              action={<ActionButton action="signals.pollNow" invalidate={[['ops']]} />}
            />
          </div>
        ) : (
          <ol className="divide-y kk-hairline">
            {FUNNEL.map((step) => {
              const value = today[step.key];
              return (
                <li key={step.key} className="flex items-center gap-4 px-4 py-3">
                  <Link
                    href={step.href}
                    className="w-24 shrink-0 text-sm text-parchment underline-offset-4 hover:underline"
                  >
                    {step.label}
                  </Link>
                  <div className="relative h-2.5 min-w-0 flex-1 overflow-hidden rounded-full bg-obsidian-800">
                    <div
                      className={clsx(
                        'h-full origin-left rounded-full transition-transform duration-500',
                        step.key === 'sent' ? 'bg-verdict-yes' : 'bg-gold-500/85',
                      )}
                      style={{ transform: `scaleX(${Math.max(0.02, value / max)})` }}
                    />
                  </div>
                  <span className="kk-num w-16 shrink-0 text-right text-lg text-parchment">
                    <Ticker value={value} />
                  </span>
                  <span className="hidden w-40 shrink-0 text-2xs text-muted sm:block">{step.note}</span>
                </li>
              );
            })}
          </ol>
        )}
      </section>

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel
          title="Approvals waiting"
          hint={staged.length === 0 ? 'No action can leave the platform right now.' : 'Each one expires on its own after 60 seconds.'}
          right={
            <Link href="/taps" className="inline-flex items-center gap-1 text-2xs text-gold-500 hover:text-gold-300">
              Open approvals <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          }
        >
          {taps.isPending ? (
            <CardSkeleton lines={2} />
          ) : taps.isError ? (
            <EmptyState
              size="sm"
              title="The approval queue could not be loaded"
              nextStep="Retry the read before assuming nothing is waiting: an empty list and a failed list look the same otherwise."
              action={
                <Button size="xs" onClick={() => void taps.refetch()}>
                  Try again
                </Button>
              }
            />
          ) : staged.length === 0 ? (
            <EmptyState
              size="sm"
              icon={<ShieldCheck className="size-5" aria-hidden />}
              title="Nothing is staged"
              nextStep="When an operator requests a send, it appears here with the exact body and a 60 second window. Open the leads grid and choose a lead to stage one."
              action={
                <Link href="/leads" className="rounded-[var(--radius-md)] border kk-hairline px-3 py-1.5 text-sm hover:bg-obsidian-800">
                  Go to leads
                </Link>
              }
            />
          ) : (
            <ul className="space-y-2">
              {staged.slice(0, 4).map((tap) => (
                <li key={tap.tap_id} className="flex items-center justify-between gap-3 border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/60 px-3 py-2">
                  <span className="min-w-0">
                    <span className="block truncate text-sm text-parchment">{tap.action.replace(/_/g, ' ')}</span>
                    <span className="kk-num block text-2xs text-muted">
                      {num(tap.recipients)} recipients · expires {clock(tap.expires_at)}
                    </span>
                  </span>
                  <StatusPill value="staged" />
                </li>
              ))}
            </ul>
          )}
        </Panel>

        <Panel
          title="Jobs running"
          hint="Enrichment and verification queue. The memory guard stops a job before it can take the box."
          right={
            <Link href="/signals" className="inline-flex items-center gap-1 text-2xs text-gold-500 hover:text-gold-300">
              Signals <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          }
        >
          {jobs.isPending ? (
            <CardSkeleton lines={2} />
          ) : jobs.isError ? (
            isNotFound(jobs.error) ? (
              <MissingRead what="Job queue depth" gapId="G4" />
            ) : (
              <EmptyState
                size="sm"
                title="The job queue could not be loaded"
                nextStep="Retry once. Running enrichment is not lost by a failed read; it just cannot be shown."
                action={
                  <Button size="xs" onClick={() => void jobs.refetch()}>
                    Try again
                  </Button>
                }
              />
            )
          ) : running.length === 0 ? (
            <EmptyState
              size="sm"
              icon={<CircleDashed className="size-5" aria-hidden />}
              title="Queue is empty"
              nextStep="Start a collection pass from the signals screen, or select leads and choose an enrichment action."
              action={
                <div className="flex gap-2">
                  <ActionButton action="signals.pollNow" />
                  <Link href="/signals" className="rounded-[var(--radius-md)] border kk-hairline px-3 py-1.5 text-sm hover:bg-obsidian-800">
                    Manage rules
                  </Link>
                </div>
              }
            />
          ) : (
            <ul className="space-y-2">
              {running.slice(0, 5).map((job) => (
                <li key={job.job_id} className="flex items-center justify-between gap-3 text-sm">
                  <span className="kk-num truncate text-parchment-dim">{job.job_id}</span>
                  <span className="flex items-center gap-3">
                    {job.ram_peak_mb ? <span className="kk-num text-2xs text-muted">{num(job.ram_peak_mb)} MB</span> : null}
                    <StatusPill value={job.status} />
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>

      <Panel title="Platform lanes" hint="Collector health for this workspace.">
        {health.isPending ? (
          <CardSkeleton lines={2} />
        ) : health.isError ? (
          isNotFound(health.error) ? (
            <MissingRead what="Lane health" gapId="G8" />
          ) : (
            <EmptyState
              size="sm"
              title="Lane health could not be loaded"
              nextStep="Retry the read. Health is a live probe, so a failure here is usually the gateway, not your workspace."
              action={
                <Button size="xs" onClick={() => void health.refetch()}>
                  Try again
                </Button>
              }
            />
          )
        ) : (
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {[
              { label: 'Gateway', value: health.data.api },
              { label: 'Worker', value: health.data.worker },
              { label: 'Database', value: health.data.db },
              { label: 'Queue depth', value: String(health.data.queue_depth) },
            ].map((cell) => (
              <div key={cell.label} className="border kk-hairline rounded-[var(--radius-md)] bg-obsidian-950/50 px-3 py-2.5">
                <p className="kk-label">{cell.label}</p>
                <p className={clsx('mt-1 text-md', statusFor(cell.value).tone === 'bad' ? 'text-verdict-no' : 'text-parchment')}>
                  {cell.label === 'Queue depth' ? <span className="kk-num">{cell.value}</span> : statusFor(cell.value).label}
                </p>
              </div>
            ))}
            <p className="kk-num text-2xs text-muted sm:col-span-2 lg:col-span-4">
              Memory {num(health.data.mem_used_mb)} of {num(health.data.mem_limit_mb)} MB · lanes{' '}
              {health.data.collector_lanes.map((lane) => `${lane.platform} ${lane.state}`).join(', ')} · updated{' '}
              {ago(new Date().toISOString())}
            </p>
          </div>
        )}
      </Panel>
    </div>
  );
}

function isNotFound(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 404;
}
