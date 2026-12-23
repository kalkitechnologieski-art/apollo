'use client';

import { useEffect, useMemo, useState } from 'react';
import type { ColumnDef, VisibilityState } from '@tanstack/react-table';
import Link from 'next/link';
import { Download, Table2 } from 'lucide-react';
import { clsx } from 'clsx';
import type { Lead } from '../../../types/api';
import { downloadText, num, ago } from '../../../lib/format';
import { slugStamp } from '../../../lib/format';
import type { LeadSearchQuery } from '../../../lib/api';
import { useLeads, useSavedViews, useSelection, useLeadRowPatcher } from '../../../hooks/use-leads';
import { usePermission, useSession } from '../../../hooks/use-permission';
import { useAction } from '../../../hooks/use-action';
import { ActionButton } from '../../../components/action-button';
import { KalkiTable, tableColumnIds } from '../../../components/kalki-table';
import { LeadDrawer } from '../../../components/lead-drawer';
import { PageHeader } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StagePill, StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, Select, TextInput } from '../../../components/ui/field';
import { Modal } from '../../../components/ui/dialog';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';

const CRM_STAGES = ['New', 'Assigned', 'Contacted', 'Qualified', 'Won', 'Lost', 'Suppressed'];

/** Fixed order, so the same view exports the same file twice. */
const COLUMNS: ColumnDef<Lead>[] = [
  { id: 'name', accessorKey: 'name', header: 'Consumer', size: undefined, cell: ({ row }) => (
    <span className="flex items-center gap-2">
      <span className="truncate text-parchment">{row.original.name}</span>
      {row.original.entity_role !== 'consumer' ? <StatusPill value={row.original.entity_role} /> : null}
    </span>
  ) },
  { id: 'platform', accessorKey: 'platform', header: 'Lane', size: 110 },
  { id: 'consumer_score', accessorKey: 'consumer_score', header: 'Score', size: 64, cell: ({ getValue }) => num(getValue() as number) },
  { id: 'enrichment_stage', accessorKey: 'enrichment_stage', header: 'Enrichment', size: 150, cell: ({ getValue }) => <StagePill stage={getValue() as number} /> },
  { id: 'crm_stage', accessorKey: 'crm_stage', header: 'CRM stage', size: 120 },
  { id: 'pin_code', accessorKey: 'pin_code', header: 'PIN', size: 90, cell: ({ getValue }) => (getValue() as string | null) ?? '—' },
  { id: 'signal_count', accessorKey: 'signal_count', header: 'Signals', size: 80, cell: ({ getValue }) => num((getValue() as number | undefined) ?? 0) },
  { id: 'last_signal_at', accessorKey: 'last_signal_at', header: 'Last signal', size: 120, cell: ({ getValue }) => ago(getValue() as string | null) },
  { id: 'espo_lead_id', accessorKey: 'espo_lead_id', header: 'CRM id', size: 130, cell: ({ getValue }) => (getValue() as string | null) ?? 'not synced' },
];

const COLUMN_IDS = tableColumnIds(COLUMNS);

const viewSchema = z.object({
  name: z.string().min(2, 'Give the view a name your team will recognise.'),
  scope: z.enum(['personal', 'org']).default('personal'),
});

export default function LeadsPage() {
  const { me } = useSession();
  const org8 = me?.org8 ?? null;
  const { can } = usePermission();
  const [filters, setFilters] = useState<LeadSearchQuery>({ limit: 200, crm_stage: '', entity_role: 'consumer' });
  const [draft, setDraft] = useState('');
  const [bulkStage, setBulkStage] = useState('Contacted');
  const [openId, setOpenId] = useState<string | null>(null);
  const [saveView, setSaveView] = useState(false);
  const [visibility, setVisibility] = useState<VisibilityState>({});
  const selection = useSelection();
  const patchRows = useLeadRowPatcher();
  const views = useSavedViews();
  const leads = useLeads(filters);
  const saveViewRun = useAction('views.save');

  useEffect(() => {
    const stored = readStoredVisibility();
    if (stored) setVisibility(stored);
  }, []);

  // The map popup links here as /leads?open=<entity_id>: honour it instead of dropping it.
  useEffect(() => {
    const wanted = new URLSearchParams(window.location.search).get('open');
    if (wanted) setOpenId(wanted);
  }, []);

  useEffect(() => {
    writeStoredVisibility(visibility);
  }, [visibility]);

  const shownColumns = COLUMN_IDS.filter((id) => visibility[id] !== false);

  // Applying a saved view replaces the column set; an empty view definition leaves the grid alone.
  function applyViewColumns(columns: string[]) {
    if (!columns.length) return;
    const wanted = new Set(columns);
    setVisibility(Object.fromEntries(COLUMN_IDS.map((id) => [id, wanted.has(id)])));
  }

  const form = useForm<z.input<typeof viewSchema>>({
    resolver: zodResolver(viewSchema),
    defaultValues: { name: '', scope: 'personal' },
  });

  const activeQuery = useMemo(() => ({ ...filters, q: draft || undefined }), [draft, filters]);

  const exportName = `${slugStamp(org8 ?? 'leads')}-${slugStamp(draft || filters.crm_stage || 'all')}.csv`;

  const submitView = form.handleSubmit(async (values) => {
    const result = await saveViewRun.run({
      body: { name: values.name, columns: shownColumns, filters: activeQuery, scope: values.scope },
      invalidate: [['views']],
    });
    if (result !== null) setSaveView(false);
  });

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Leads"
        blurb="Every consumer the collectors resolved into your workspace, with the evidence attached to each one."
        meta={
          <span className="kk-num text-2xs text-muted">
            {selection.count > 0 ? `${num(selection.count)} selected` : `${num(leads.total ?? leads.rows.length)} in view`}
          </span>
        }
        actions={
          <>
            <ActionButton
              action="leads.export"
              query={activeQuery}
              icon={<Download className="size-3.5" aria-hidden />}
              success={`Export ready: ${exportName}`}
              onDone={(text) => downloadText(exportName, String(text ?? ''))}
            />
            {can('list.write') ? (
              <Button icon={<Table2 className="size-3.5" aria-hidden />} onClick={() => setSaveView(true)}>
                Save view
              </Button>
            ) : null}
          </>
        }
      />

      <div className="kk-panel flex flex-wrap items-end gap-3 px-4 py-3">
        <Field label="Search" className="min-w-52 flex-1">
          {(id) => (
            <TextInput
              id={id}
              value={draft}
              placeholder="Name, handle, note or PIN"
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') setFilters((prev) => ({ ...prev, q: draft || undefined }));
              }}
            />
          )}
        </Field>
        <Field label="CRM stage" className="w-36">
          {(id) => (
            <Select id={id} value={filters.crm_stage ?? ''} onChange={(event) => setFilters((prev) => ({ ...prev, crm_stage: event.target.value }))}>
              <option value="">Any stage</option>
              {CRM_STAGES.map((stage) => (
                <option key={stage} value={stage}>
                  {stage}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Role" className="w-36">
          {(id) => (
            <Select id={id} value={filters.entity_role ?? ''} onChange={(event) => setFilters((prev) => ({ ...prev, entity_role: event.target.value }))}>
              <option value="">Anyone</option>
              <option value="consumer">Consumers</option>
              <option value="competitor">Competitors</option>
              <option value="bot">Automated accounts</option>
              <option value="suppressed">Suppressed</option>
            </Select>
          )}
        </Field>
        <ActionButton action="leads.search" query={activeQuery} onDone={() => selection.clear()} />
        {views.data?.items?.length ? (
          <ul className="flex w-full flex-wrap items-center gap-1.5">
            <li className="kk-label">Saved views</li>
            {views.data.items.map((view) => (
              <li key={view.view_id}>
                <button
                  type="button"
                  onClick={() => {
                    setFilters((prev) => ({ ...prev, ...(view.filters as LeadSearchQuery), view_id: view.view_id }));
                    applyViewColumns(view.columns);
                  }}
                  className={clsx(
                    'rounded-full border kk-hairline px-2.5 py-1 text-2xs hover:border-gold-600',
                    filters.view_id === view.view_id ? 'border-gold-600/70 bg-gold-500/10 text-gold-300' : 'text-parchment-dim',
                  )}
                >
                  {view.name}
                  {view.row_count !== null ? <span className="kk-num ml-1.5 text-muted">{num(view.row_count)}</span> : null}
                </button>
              </li>
            ))}
          </ul>
        ) : null}
      </div>

      <KalkiTable
        rows={leads.rows}
        columns={COLUMNS}
        getId={(row) => row.entity_id}
        label="Lead grid"
        rowNoun="leads"
        total={leads.total}
        loading={leads.isPending}
        hasNextPage={leads.hasNextPage}
        fetchNextPage={leads.fetchNextPage}
        loadingMore={leads.isFetchingNextPage}
        selected={selection.selected}
        onToggleRow={selection.toggle}
        onToggleAll={(on) => selection.setMany(leads.rows.map((row) => row.entity_id), on)}
        onOpenRow={(row) => setOpenId(row.entity_id)}
        rowSummary={(row) => `${row.name} on ${row.platform}`}
        columnVisibility={visibility}
        onColumnVisibilityChange={setVisibility}
        empty={
          leads.isError ? (
            <EmptyState
              title="Leads could not be loaded"
              nextStep="Retry the read. If it keeps failing, check that you are still signed in and that the API lane is up on the overview screen before assuming there are no leads."
              action={
                <Button onClick={() => void leads.refetch()} pending={leads.isFetchingNextPage}>
                  Try again
                </Button>
              }
            />
          ) : draft || filters.crm_stage || filters.entity_role !== 'consumer' ? (
            <EmptyState
              title="No lead matches this filter"
              nextStep="Clear the stage or search term. Consumers arrive from signal rules, so if the whole view is empty, check that at least one rule is enabled on the signals screen."
              action={
                <Button
                  onClick={() => {
                    setDraft('');
                    setFilters({ limit: 200, entity_role: 'consumer' });
                  }}
                >
                  Clear filters
                </Button>
              }
            />
          ) : (
            <EmptyState
              title="Nothing has been collected into this workspace yet"
              nextStep="Create a signal rule and poll it once. The first consumers appear here within a minute of the collector finishing."
              action={
                <Link
                  href="/signals"
                  className="rounded-[var(--radius-md)] bg-gold-500 px-3 py-1.5 text-sm text-obsidian-950 hover:bg-gold-400"
                >
                  Create a signal rule
                </Link>
              }
            />
          )
        }
        toolbarRight={
          <div className="flex flex-wrap items-center gap-2">
            <Select
              aria-label="Stage to apply"
              value={bulkStage}
              disabled={!can('lead.write') || selection.count === 0}
              onChange={(event) => setBulkStage(event.target.value)}
              className="ux-tap min-h-7 w-32 text-2xs"
            >
              {CRM_STAGES.map((stage) => (
                <option key={stage} value={stage}>
                  {stage}
                </option>
              ))}
            </Select>
            <ActionButton
              action="leads.bulkStage"
              body={{ entity_ids: selection.ids, crm_stage: bulkStage }}
              detail={selection.count > 0 ? `${num(selection.count)} selected` : undefined}
              blocked={selection.count === 0 ? 'Select at least one lead first.' : null}
              optimistic={() => patchRows(selection.ids, { crm_stage: bulkStage })}
              invalidate={[['leads'], ['views']]}
              onDone={selection.clear}
            />
            <ActionButton
              action="enrich.bulk"
              body={{ entity_ids: selection.ids }}
              blocked={selection.count === 0 ? 'Select at least one lead first.' : null}
              variant="quiet"
              invalidate={[['enrich']]}
            />
            <ActionButton
              action="leads.verify"
              body={{ entity_ids: selection.ids }}
              blocked={selection.count === 0 ? 'Select at least one lead first.' : null}
              variant="quiet"
              invalidate={[['leads'], ['enrich']]}
            />
            <ActionButton
              action="lists.save"
              body={{ name: `Selection ${new Date().toISOString().slice(0, 10)}`, entity_ids: selection.ids }}
              blocked={selection.count === 0 ? 'Select at least one lead first.' : null}
              variant="quiet"
              invalidate={[['lists']]}
            />
          </div>
        }
      />

      <LeadDrawer leadId={openId} onClose={() => setOpenId(null)} />

      <Modal
        open={saveView}
        onOpenChange={setSaveView}
        title="Save view"
        description="A view carries these filters and the columns you chose, for yourself or for the whole organisation."
        footer={
          <>
            <Button variant="ghost" onClick={() => setSaveView(false)}>
              Not now
            </Button>
            <Button variant="primary" pending={saveViewRun.isPending} onClick={() => void submitView()}>
              Save view
            </Button>
          </>
        }
      >
        <form className="space-y-3" onSubmit={submitView}>
          <Field label="View name" required error={form.formState.errors.name?.message}>
            {(id) => <TextInput id={id} {...form.register('name')} placeholder="Ready to work · Mumbai" />}
          </Field>
          <Field label="Shared with" hint="Only owners can create an organisation-wide view.">
            {(id) => (
              <Select id={id} {...form.register('scope')}>
                <option value="personal">Only me</option>
                <option value="org">Everyone in this organisation</option>
              </Select>
            )}
          </Field>
        </form>
      </Modal>
    </div>
  );
}

const VISIBILITY_KEY = 'kalki.leads.columns';

function readStoredVisibility(): VisibilityState | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.localStorage.getItem(VISIBILITY_KEY);
    return raw ? (JSON.parse(raw) as VisibilityState) : null;
  } catch {
    return null;
  }
}

function writeStoredVisibility(next: VisibilityState) {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(VISIBILITY_KEY, JSON.stringify(next));
  } catch {
    // Private mode or a full quota: the grid still works, it just forgets the choice on reload.
  }
}
