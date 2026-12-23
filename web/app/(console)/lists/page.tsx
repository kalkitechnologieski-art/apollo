'use client';

import { useMemo, useState } from 'react';
import { Plus, RefreshCcw, Table2, Tag } from 'lucide-react';
import type { ListViewRow } from '../../../types/api';
import { ago, num } from '../../../lib/format';
import { useLists, useSavedViews } from '../../../hooks/use-leads';
import { usePermission } from '../../../hooks/use-permission';
import { useAction } from '../../../hooks/use-action';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, TextArea, TextInput } from '../../../components/ui/field';
import { Modal } from '../../../components/ui/dialog';
import { CardSkeleton } from '../../../components/ui/skeleton';

export default function ListsPage() {
  const { can } = usePermission();
  const lists = useLists();
  const views = useSavedViews();

  const [listOpen, setListOpen] = useState(false);
  const [viewOpen, setViewOpen] = useState(false);
  const [listName, setListName] = useState('');
  const [listFilters, setListFilters] = useState('');
  const [viewName, setViewName] = useState('');
  const [viewColumns, setViewColumns] = useState('name, platform, consumer_score, crm_stage');

  const parsedFilters = useMemo(() => parseFilters(listFilters), [listFilters]);
  const columns = viewColumns
    .split(',')
    .map((column) => column.trim())
    .filter(Boolean);

  const listRows = lists.data?.items ?? [];
  const viewRows = views.data?.items ?? [];
  const listRun = useAction('lists.save');
  const viewRun = useAction('views.save');

  const submitList = async () => {
    if (!listName.trim() || parsedFilters.error) return;
    const result = await listRun.run({
      body: { name: listName.trim(), filters: parsedFilters.value ?? undefined },
      invalidate: [['lists']],
    });
    if (result !== null) {
      setListOpen(false);
      setListName('');
      setListFilters('');
    }
  };

  const submitView = async () => {
    if (!viewName.trim() || columns.length === 0) return;
    const result = await viewRun.run({
      body: { name: viewName.trim(), columns, filters: {} },
      invalidate: [['views']],
    });
    if (result !== null) {
      setViewOpen(false);
      setViewName('');
    }
  };

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Lists and views"
        blurb="A list pins a set of leads; a view pins filters and columns. Both travel with you across the console, and an organisation-scoped one is shared with every seat."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">{num(listRows.length)} saved lists</span>
            <span className="kk-num text-2xs text-muted">{num(viewRows.length)} saved views</span>
          </>
        }
      />

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel
          title="Saved lists"
          hint="Fixed sets of leads, ready for bulk work."
          right={
            <Button
              size="xs"
              variant="quiet"
              icon={<Tag className="size-3.5" aria-hidden />}
              disabled={!can('list.write')}
              onClick={() => setListOpen(true)}
            >
              New list
            </Button>
          }
        >
          <SavedRows
            rows={listRows}
            loading={lists.isPending}
            isError={lists.isError}
            onRetry={lists.refetch}
            emptyNext="Create one from the button above and, if you like, pin the lead filters it was built from."
          />
        </Panel>

        <Panel
          title="Saved views"
          hint="Filters plus the exact columns to show for them."
          right={
            <Button
              size="xs"
              variant="quiet"
              icon={<Table2 className="size-3.5" aria-hidden />}
              disabled={!can('list.write')}
              onClick={() => setViewOpen(true)}
            >
              New view
            </Button>
          }
        >
          <SavedRows
            rows={viewRows}
            loading={views.isPending}
            isError={views.isError}
            onRetry={views.refetch}
            emptyNext="Create one from the button above: name it, then list the grid column ids it should show."
          />
        </Panel>
      </div>

      <Modal
        open={listOpen}
        onOpenChange={setListOpen}
        title="New list"
        description="Lists are what you send a whole selection into: bulk stage, enrich, export."
        footer={
          <>
            <Button variant="ghost" onClick={() => setListOpen(false)}>
              Not now
            </Button>
            <Button
              variant="primary"
              pending={listRun.isPending}
              disabled={!listName.trim() || Boolean(parsedFilters.error)}
              onClick={() => void submitList()}
            >
              Save list
            </Button>
          </>
        }
      >
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void submitList();
          }}
          noValidate
        >
          <Field label="List name" required>
            {(id) => (
              <TextInput
                id={id}
                value={listName}
                onChange={(event) => setListName(event.target.value)}
                placeholder="Warm Mumbai salons"
              />
            )}
          </Field>
          <Field
            label="Filters (JSON, optional)"
            hint='Same shape as the lead search, for example {"crm_stage": "Contacted"}.'
            error={parsedFilters.error}
          >
            {(id) => (
              <TextArea
                id={id}
                value={listFilters}
                onChange={(event) => setListFilters(event.target.value)}
                placeholder='{"crm_stage": "Contacted"}'
              />
            )}
          </Field>
          {/* Enter submits through the same guarded path as the footer button. */}
          <button type="submit" className="sr-only">
            Save list
          </button>
        </form>
      </Modal>

      <Modal
        open={viewOpen}
        onOpenChange={setViewOpen}
        title="New view"
        description="A view remembers which columns you want visible the next time you open the grid."
        footer={
          <>
            <Button variant="ghost" onClick={() => setViewOpen(false)}>
              Not now
            </Button>
            <Button
              variant="primary"
              pending={viewRun.isPending}
              disabled={!viewName.trim() || columns.length === 0}
              onClick={() => void submitView()}
            >
              Save view
            </Button>
          </>
        }
      >
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void submitView();
          }}
          noValidate
        >
          <Field label="View name" required>
            {(id) => (
              <TextInput
                id={id}
                value={viewName}
                onChange={(event) => setViewName(event.target.value)}
                placeholder="Ready to work · Mumbai"
              />
            )}
          </Field>
          <Field
            label="Columns"
            required
            hint="Comma separated ids from the grid's Choose columns menu."
          >
            {(id) => (
              <TextInput
                id={id}
                value={viewColumns}
                onChange={(event) => setViewColumns(event.target.value)}
                placeholder="name, platform, consumer_score"
              />
            )}
          </Field>
          <button type="submit" className="sr-only">
            Save view
          </button>
        </form>
      </Modal>
    </div>
  );
}

function SavedRows({
  rows,
  loading,
  isError,
  onRetry,
  emptyNext,
}: {
  rows: ListViewRow[];
  loading: boolean;
  isError: boolean;
  onRetry: () => void;
  emptyNext: string;
}) {
  if (loading) return <CardSkeleton lines={4} />;

  if (isError) {
    return (
      <EmptyState
        size="sm"
        title="This saved set could not be loaded"
        nextStep="Retry once. If it keeps failing, the lists lane is down and the overview screen's health check will say so."
        action={
          <Button size="xs" icon={<RefreshCcw className="size-3.5" aria-hidden />} onClick={onRetry}>
            Try again
          </Button>
        }
      />
    );
  }

  if (rows.length === 0) {
    return (
      <EmptyState
        size="sm"
        icon={<Plus className="size-5" aria-hidden />}
        title="Nothing saved here yet"
        nextStep={emptyNext}
      />
    );
  }

  return (
    <ul className="divide-y divide-[var(--color-obsidian-800)]">
      {rows.map((row) => (
        <li key={row.view_id} className="flex flex-wrap items-start justify-between gap-2 py-2.5 first:pt-0 last:pb-0">
          <div className="min-w-0">
            <p className="truncate text-sm text-parchment">{row.name}</p>
            <p className="kk-num text-2xs text-muted">
              {row.scope === 'org' ? 'Shared with the organisation' : 'Only you'} · updated {ago(row.updated_at)}
              {row.row_count !== null ? ` · ${num(row.row_count)} rows` : ''}
              {row.kind === 'view' && row.columns.length > 0 ? ` · ${num(row.columns.length)} columns` : ''}
            </p>
            {Object.keys(row.filters ?? {}).length > 0 ? (
              <p className="kk-num truncate text-2xs text-faint" title={JSON.stringify(row.filters)}>
                {JSON.stringify(row.filters)}
              </p>
            ) : null}
          </div>
          <StatusPill value={row.kind} />
        </li>
      ))}
    </ul>
  );
}

function parseFilters(raw: string): { value: Record<string, unknown> | null; error: string | null } {
  if (!raw.trim()) return { value: {}, error: null };
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { value: null, error: 'Filters must be a JSON object, for example {"crm_stage": "Contacted"}.' };
    }
    return { value: parsed as Record<string, unknown>, error: null };
  } catch {
    return { value: null, error: 'That is not valid JSON yet.' };
  }
}
