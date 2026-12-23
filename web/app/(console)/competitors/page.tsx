'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { ColumnDef } from '@tanstack/react-table';
import { Plus, RefreshCcw, Trash2 } from 'lucide-react';
import type { CompetitorRow } from '../../../types/api';
import { api } from '../../../lib/api';
import { ago, clock, num } from '../../../lib/format';
import { useAction } from '../../../hooks/use-action';
import { usePermission } from '../../../hooks/use-permission';
import { ActionButton } from '../../../components/action-button';
import { KalkiTable } from '../../../components/kalki-table';
import { PageHeader } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, Select, TextArea, TextInput } from '../../../components/ui/field';
import { Modal } from '../../../components/ui/dialog';

const PLATFORMS = ['instagram', 'facebook', 'x', 'youtube', 'whatsapp', 'web'];

const EMPTY_DRAFT = { name: '', domain: '', platform: 'instagram', reason: '' };

export default function CompetitorsPage() {
  const { can } = usePermission();
  const [addOpen, setAddOpen] = useState(false);
  const [removing, setRemoving] = useState<CompetitorRow | null>(null);
  const [draft, setDraft] = useState(EMPTY_DRAFT);

  const competitors = useQuery({
    queryKey: ['competitors'],
    queryFn: () => api.competitors.list(),
    staleTime: 30_000,
  });
  const items = competitors.data?.items ?? [];
  const hiddenFromGrid = items.filter((row) => row.blacklisted).length;

  const columns: ColumnDef<CompetitorRow>[] = [
    {
      id: 'name',
      accessorKey: 'name',
      header: 'Competitor',
      cell: ({ row }) => (
        <div className="min-w-0">
          <p className="truncate text-parchment">{row.original.name}</p>
          <p className="truncate text-2xs text-muted">{row.original.domain ?? 'no domain on record'}</p>
        </div>
      ),
    },
    { id: 'platform', accessorKey: 'platform', header: 'Lane', size: 110 },
    {
      id: 'signals_24h',
      accessorKey: 'signals_24h',
      header: 'Signals 24h',
      size: 100,
      cell: ({ getValue }) => num(getValue() as number),
    },
    {
      id: 'blacklisted',
      accessorKey: 'blacklisted',
      header: 'Lead grid',
      size: 110,
      cell: ({ row }) => (
        <StatusPill
          label={row.original.blacklisted ? 'Hidden' : 'Visible'}
          tone={row.original.blacklisted ? 'warn' : 'neutral'}
        />
      ),
    },
    {
      id: 'added_at',
      accessorKey: 'added_at',
      header: 'Added',
      size: 120,
      cell: ({ getValue }) => <span title={clock(getValue() as string)}>{ago(getValue() as string)}</span>,
    },
    { id: 'reason', accessorKey: 'reason', header: 'Why', size: 220 },
    {
      id: 'actions',
      header: 'Actions',
      size: 120,
      cell: ({ row }) => (
        <Button
          size="xs"
          variant="danger"
          icon={<Trash2 className="size-3.5" aria-hidden />}
          disabled={!can('competitor.write')}
          onClick={() => setRemoving(row.original)}
        >
          Remove
        </Button>
      ),
    },
  ];

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Competitors"
        blurb="Rivals you watch on purpose. Their public signals join your map, and the lead grid can hide them so your own pipeline stays clean."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">{num(items.length)} watched</span>
            <span className="kk-num text-2xs text-muted">{num(hiddenFromGrid)} hidden from the lead grid</span>
          </>
        }
        actions={
          <>
            <ActionButton
              action="competitors.reload"
              icon={<RefreshCcw className="size-3.5" aria-hidden />}
              invalidate={[['competitors']]}
            />
            {can('competitor.write') ? (
              <Button icon={<Plus className="size-3.5" aria-hidden />} onClick={() => setAddOpen(true)}>
                Add competitor
              </Button>
            ) : null}
          </>
        }
      />

      <KalkiTable
        rows={items}
        columns={columns}
        getId={(row) => row.watch_id}
        label="Competitor watchlist"
        rowNoun="competitors"
        total={competitors.data?.total ?? items.length}
        loading={competitors.isPending}
        rowSummary={(row) => `${row.name} on ${row.platform}`}
        empty={
          competitors.isError ? (
            <EmptyState
              title="The watchlist could not be loaded"
              nextStep="Reload it once. If it still fails, check that you are signed in and the API lane is up on the overview screen."
              action={<ActionButton action="competitors.reload" invalidate={[['competitors']]} />}
            />
          ) : (
            <EmptyState
              title="No competitor is watched yet"
              nextStep="Add a rival by name or domain. Watching them never touches your own consumers; it only lets you see what they do in public."
              action={
                can('competitor.write') ? (
                  <Button onClick={() => setAddOpen(true)}>Add competitor</Button>
                ) : null
              }
            />
          )
        }
      />

      <Modal
        open={addOpen}
        onOpenChange={setAddOpen}
        title="Add competitor"
        description="The watchlist is shared with your organisation. Nothing is collected until the next poll."
        footer={
          <>
            <Button variant="ghost" onClick={() => setAddOpen(false)}>
              Not now
            </Button>
            <ActionButton
              action="competitors.add"
              variant="primary"
              body={{
                name: draft.name.trim(),
                domain: draft.domain.trim() || undefined,
                platform: draft.platform,
                reason: draft.reason.trim(),
              }}
              blocked={
                !draft.name.trim()
                  ? 'Name the competitor first.'
                  : !draft.reason.trim()
                    ? 'Say why you are watching them.'
                    : null
              }
              invalidate={[['competitors']]}
              onDone={() => {
                setAddOpen(false);
                setDraft(EMPTY_DRAFT);
              }}
            />
          </>
        }
      >
        <div className="space-y-3">
          <Field label="Name" required>
            {(id) => (
              <TextInput
                id={id}
                value={draft.name}
                onChange={(event) => setDraft((prev) => ({ ...prev, name: event.target.value }))}
                placeholder="Acme Salons"
              />
            )}
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Domain" hint="Optional, but it makes matching their signals reliable.">
              {(id) => (
                <TextInput
                  id={id}
                  value={draft.domain}
                  onChange={(event) => setDraft((prev) => ({ ...prev, domain: event.target.value }))}
                  placeholder="acmesalons.in"
                />
              )}
            </Field>
            <Field label="Lane">
              {(id) => (
                <Select
                  id={id}
                  value={draft.platform}
                  onChange={(event) => setDraft((prev) => ({ ...prev, platform: event.target.value }))}
                >
                  {PLATFORMS.map((platform) => (
                    <option key={platform} value={platform}>
                      {platform}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          </div>
          <Field label="Why watch them" required hint="This note travels with the row, so a teammate knows later.">
            {(id) => (
              <TextArea
                id={id}
                value={draft.reason}
                onChange={(event) => setDraft((prev) => ({ ...prev, reason: event.target.value }))}
                placeholder="Same city and offer as us; want to see their review pain."
              />
            )}
          </Field>
        </div>
      </Modal>

      <RemoveCompetitorDialog row={removing} onClose={() => setRemoving(null)} />
    </div>
  );
}

function RemoveCompetitorDialog({ row, onClose }: { row: CompetitorRow | null; onClose: () => void }) {
  const { run, isPending } = useAction('competitors.remove');

  return (
    <Modal
      open={row !== null}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title="Remove from the watchlist?"
      description="Their signals stop being collected. Leads already gathered stay in your workspace."
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Keep watching
          </Button>
          <Button
            variant="danger"
            pending={isPending}
            onClick={async () => {
              if (!row) return;
              const result = await run({ params: { id: row.watch_id }, invalidate: [['competitors']] });
              // Keep the dialog (and its row context) when the removal failed; the toast says why.
              if (result !== null) onClose();
            }}
          >
            Remove competitor
          </Button>
        </>
      }
    >
      {row ? (
        <p className="text-sm text-parchment-dim">
          <span className="text-parchment">{row.name}</span> on {row.platform}
          {row.domain ? ` (${row.domain})` : ''} leaves the watchlist. You can add them back later, but their
          history in this workspace is not rebuilt.
        </p>
      ) : null}
    </Modal>
  );
}
