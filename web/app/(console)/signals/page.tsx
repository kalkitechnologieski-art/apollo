'use client';

import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import type { ColumnDef } from '@tanstack/react-table';
import { Plus, Radar } from 'lucide-react';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import type { KalkiStreamEvent, SignalRule } from '../../../types/api';
import { api } from '../../../lib/api';
import { ago, clock, dayMonth, isoFromEpoch, num } from '../../../lib/format';
import { useKalkiSse } from '../../../hooks/use-kalki-sse';
import { usePermission } from '../../../hooks/use-permission';
import { useAction } from '../../../hooks/use-action';
import { ActionButton } from '../../../components/action-button';
import { KalkiTable } from '../../../components/kalki-table';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState, MissingRead } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, Select, TextInput, Toggle } from '../../../components/ui/field';
import { Modal } from '../../../components/ui/dialog';
import { CardSkeleton } from '../../../components/ui/skeleton';

const COLLECT_PLATFORMS = ['instagram', 'facebook', 'x', 'youtube', 'whatsapp', 'web'];

const ruleSchema = z.object({
  name: z.string().min(3, 'Name the rule after what it hunts.').max(80),
  platform: z.enum(COLLECT_PLATFORMS as [string, ...string[]]),
  query: z.string().min(2, 'A rule needs something to search for.'),
  cadence_minutes: z.coerce.number().int().min(5, 'Five minutes is the fastest lane the collectors hold.').max(1440),
  enabled: z.boolean(),
});

type RuleForm = z.input<typeof ruleSchema>;

const EMPTY_RULE: RuleForm = { name: '', platform: 'instagram', query: '', cadence_minutes: 45, enabled: true };

export default function SignalsPage() {
  const { can } = usePermission();
  const [editing, setEditing] = useState<SignalRule | null>(null);
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(new Set());

  const rules = useQuery({ queryKey: ['signals', 'rules'], queryFn: () => api.signals.list(), staleTime: 15_000 });
  const feed = useQuery({
    queryKey: ['signals', 'feed'],
    queryFn: () => api.signals.feed({ hours: 24, limit: 60 }),
    staleTime: 20_000,
    retry: (count, error) => !isNotFound(error) && count < 2,
  });
  const stream = useKalkiSse();
  const queryClient = useQueryClient();
  const lastEvent = useMemo<KalkiStreamEvent | null>(() => {
    const events = Object.values(stream.last).filter((event): event is KalkiStreamEvent => Boolean(event));
    return events.length ? events.reduce((a, b) => (b.received_at > a.received_at ? b : a)) : null;
  }, [stream.last]);

  const items = rules.data?.items ?? [];
  const enabledCount = items.filter((rule) => rule.enabled).length;
  const hits = items.reduce((sum, rule) => sum + (rule.hits_24h ?? 0), 0);
  const live = useMemo(() => feed.data?.items ?? [], [feed.data]);

  const form = useForm<RuleForm>({
    resolver: zodResolver(ruleSchema),
    defaultValues: EMPTY_RULE,
  });
  const saveRule = useAction('signals.save');
  const enabledDraft = form.watch('enabled');

  function openEditor(rule: SignalRule | null) {
    setEditing(rule);
    form.reset(
      rule
        ? {
            name: rule.name,
            platform: COLLECT_PLATFORMS.includes(rule.platform) ? rule.platform : 'web',
            query: rule.query,
            cadence_minutes: rule.cadence_minutes,
            enabled: rule.enabled,
          }
        : EMPTY_RULE,
    );
    setOpen(true);
  }

  // One validated submit path shared by the footer button and Enter inside the form,
  // so a typed edit can never be dropped in favour of stale state.
  const submitRule = form.handleSubmit(async (values) => {
    const result = await saveRule.run({
      body: { ...values, rule_id: editing?.rule_id },
      invalidate: [['signals']],
    });
    if (result !== null) setOpen(false);
  });

  const columns: ColumnDef<SignalRule>[] = [
    {
      id: 'name',
      accessorKey: 'name',
      header: 'Rule',
      cell: ({ row }) => (
        <div className="min-w-0">
          <p className="truncate text-parchment">{row.original.name}</p>
          <p className="truncate text-2xs text-muted" title={row.original.query}>
            {row.original.query}
          </p>
        </div>
      ),
    },
    { id: 'platform', accessorKey: 'platform', header: 'Lane', size: 110 },
    { id: 'cadence_minutes', accessorKey: 'cadence_minutes', header: 'Every', size: 90, cell: ({ getValue }) => `${num(getValue() as number)} min` },
    { id: 'hits_24h', accessorKey: 'hits_24h', header: 'Hits 24h', size: 96, cell: ({ getValue }) => num(getValue() as number) },
    {
      id: 'last_polled_at',
      accessorKey: 'last_polled_at',
      header: 'Last poll',
      size: 130,
      cell: ({ getValue }) => <span title={clock(getValue() as string | null)}>{ago(getValue() as string | null)}</span>,
    },
    {
      id: 'enabled',
      accessorKey: 'enabled',
      header: 'Collecting',
      size: 116,
      cell: ({ row }) => <StatusPill value={row.original.enabled ? 'active' : 'paused'} />,
    },
    {
      id: 'actions',
      header: 'Actions',
      size: 240,
      cell: ({ row }) => (
        <div className="flex items-center gap-1.5">
          <Button size="xs" variant="quiet" onClick={() => openEditor(row.original)} disabled={!can('signal.write')}>
            Edit rule
          </Button>
          <ActionButton
            action="signals.pollNow"
            variant="quiet"
            size="xs"
            body={{ rule_ids: [row.original.rule_id] }}
            detail={row.original.name}
            invalidate={[['signals']]}
          />
          <ActionButton
            action="signals.delete"
            variant="danger"
            size="xs"
            params={{ id: row.original.rule_id }}
            detail={row.original.name}
            optimistic={() => removeLocally(row.original.rule_id)}
            invalidate={[['signals']]}
          />
        </div>
      ),
    },
  ];

  function removeLocally(ruleId: string) {
    const key = ['signals', 'rules'] as const;
    const previous = queryClient.getQueryData<typeof rules.data>(key);
    queryClient.setQueryData(key, (current: typeof rules.data) =>
      current ? { ...current, items: current.items.filter((rule) => rule.rule_id !== ruleId) } : current,
    );
    return () => queryClient.setQueryData(key, previous);
  }

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Signals"
        blurb="Each rule is one collector query on one lane. The worker runs it on its cadence and every hit becomes a lead with its evidence attached."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">{num(items.length)} rules</span>
            <span className="kk-num text-2xs text-muted">{num(enabledCount)} collecting</span>
            <span className="kk-num text-2xs text-muted">{num(hits)} hits in 24 hours</span>
            <span className="kk-num text-2xs text-muted">
              stream {stream.state === 'open' ? 'connected' : stream.state === 'connecting' ? 'connecting' : 'idle'}
            </span>
          </>
        }
        actions={
          <>
            <ActionButton action="signals.reload" icon={<Radar className="size-3.5" aria-hidden />} invalidate={[['signals']]} />
            <ActionButton
              action="signals.pollNow"
              variant="quiet"
              body={{ rule_ids: picked.size ? [...picked] : undefined }}
              detail={picked.size ? `${num(picked.size)} selected` : 'all enabled rules'}
              invalidate={[['signals']]}
            />
            {can('signal.write') ? (
              <Button icon={<Plus className="size-3.5" aria-hidden />} onClick={() => openEditor(null)}>
                New rule
              </Button>
            ) : null}
          </>
        }
      />

      <KalkiTable
        rows={items}
        columns={columns}
        getId={(rule) => rule.rule_id}
        label="Signal rules"
        rowNoun="rules"
        loading={rules.isPending}
        total={rules.data?.total ?? items.length}
        selected={picked}
        onToggleRow={(id, on) => setPicked((prev) => new Set(on ? [...prev, id] : [...prev].filter((x) => x !== id)))}
        onToggleAll={(on) => setPicked(on ? new Set(items.map((r) => r.rule_id)) : new Set())}
        rowSummary={(rule) => rule.name}
        empty={
          rules.isError ? (
            <EmptyState
              title="Rules could not be loaded"
              nextStep="Use Reload rules to try again. If it keeps failing, the platform health check on the overview screen shows whether the API lane is down."
              action={<ActionButton action="signals.reload" invalidate={[['signals']]} />}
            />
          ) : (
            <EmptyState
              title="No rule hunts this workspace yet"
              nextStep="Add a keyword, handle or place on one lane. The first poll runs the moment you save it."
              action={
                can('signal.write') ? (
                  <Button
                    onClick={() => {
                      openEditor(null);
                    }}
                  >
                    New rule
                  </Button>
                ) : null
              }
            />
          )
        }
      />

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_22rem]">
        <Panel
          title="Signals collected in the last 24 hours"
          hint="Newest first. Each row is one collector finding, deduped on lane, entity and source."
          right={<ActionButton action="signals.reload" variant="quiet" size="xs" invalidate={[['signals', 'feed']]} />}
        >
          {feed.isPending ? (
            <CardSkeleton lines={4} />
          ) : feed.isError && isNotFound(feed.error) ? (
            <MissingRead what="the collected signal rows" gapId="G12" />
          ) : feed.isError ? (
            <EmptyState
              size="sm"
              title="The signal feed could not be loaded"
              nextStep="Retry the read. Collected signals are stored, not streamed away, so nothing is lost by this failure."
              action={
                <Button size="xs" onClick={() => void feed.refetch()}>
                  Try again
                </Button>
              }
            />
          ) : live.length === 0 ? (
            <EmptyState
              title="Nothing collected in this window"
              nextStep="Poll a rule now, or widen the window by lowering the cadence. Signals also arrive on their own schedule."
            />
          ) : (
            <ul className="divide-y divide-[var(--color-obsidian-800)]">
              {live.map((signal) => (
                <li key={signal.id} className="flex items-start gap-3 py-2.5">
                  <StatusPill value={signal.kind} />
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm text-parchment">
                      {signal.excerpt || signal.kind}
                      {signal.entity_id ? (
                        <span className="text-muted"> · {signal.entity_id.slice(0, 8)}</span>
                      ) : null}
                    </p>
                    <p className="kk-num truncate text-2xs text-muted">
                      {signal.platform} · {ago(isoFromEpoch(signal.detected_at))}
                      {signal.source_url ? ` · ${hostLabel(signal.source_url)}` : ''}
                    </p>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </Panel>

        <Panel title="This connection" hint="Events the live stream pushed since you opened the screen.">
          <dl className="grid grid-cols-2 gap-3">
            {Object.entries(stream.counts).map(([name, count]) => (
              <div key={name} className="kk-inset px-3 py-2">
                <dt className="kk-label">{name.replace(/_/g, ' ')}</dt>
                <dd className="kk-num text-lg text-parchment">{num(count)}</dd>
              </div>
            ))}
            {Object.values(stream.counts).every((count) => count === 0) ? (
              <p className="col-span-2 text-2xs text-muted">
                No event has arrived yet. The stream heartbeats every 15 seconds, so an idle lane still keeps this
                connection open.
              </p>
            ) : null}
          </dl>
          {lastEvent ? (
            <p className="mt-3 text-2xs text-muted">
              Last event: {lastEvent.name.replace(/_/g, ' ')} at {clock(new Date(lastEvent.received_at).toISOString())}
            </p>
          ) : null}
        </Panel>
      </div>

      <Modal
        open={open}
        onOpenChange={setOpen}
        title={editing ? `Edit rule · ${editing.name}` : 'New rule'}
        description="The query runs verbatim against the lane's collector. Nothing is sent anywhere by saving a rule."
        footer={
          <>
            <Button variant="ghost" onClick={() => setOpen(false)}>
              Not now
            </Button>
            <Button variant="primary" pending={saveRule.isPending} onClick={() => void submitRule()}>
              {editing ? 'Save rule' : 'Create rule'}
            </Button>
          </>
        }
      >
        <form className="space-y-3" onSubmit={submitRule} noValidate>
          <Field label="Rule name" required error={form.formState.errors.name?.message}>
            {(id) => <TextInput id={id} {...form.register('name')} placeholder="Pune salon offer hunters" />}
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Lane" hint="One lane per rule keeps the cooldown honest.">
              {(id) => (
                <Select id={id} {...form.register('platform')}>
                  {COLLECT_PLATFORMS.map((platform) => (
                    <option key={platform} value={platform}>
                      {platform}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
            <Field label="Cadence (minutes)" required hint="Five minutes is the fastest the workers hold." error={form.formState.errors.cadence_minutes?.message}>
              {(id) => <TextInput id={id} type="number" min={5} step={5} {...form.register('cadence_minutes')} />}
            </Field>
          </div>
          <Field label="Query" required hint="Keywords, a handle, a place name — whatever the lane can search." error={form.formState.errors.query?.message}>
            {(id) => <TextInput id={id} {...form.register('query')} placeholder="salon offer pune" />}
          </Field>
          <Toggle
            checked={Boolean(enabledDraft)}
            onCheckedChange={(on) => form.setValue('enabled', on, { shouldDirty: true })}
            label="Collect on this cadence"
          />
          {editing ? (
            <p className="text-2xs text-muted">
              Created {dayMonth(editing.created_at)}. Last polled {ago(editing.last_polled_at)}.
            </p>
          ) : null}
        </form>
      </Modal>
    </div>
  );
}

function hostLabel(url: string): string {
  const host = url.replace(/^https?:\/\//, '').split('/')[0];
  return host ?? url;
}

function isNotFound(error: unknown): boolean {
  return (error as { status?: number; kind?: string } | null)?.status === 404;
}
