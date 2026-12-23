'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Plus, Tag } from 'lucide-react';
import { ApiError, api } from '../../../lib/api';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';

export default function ListsPage() {
  const qc = useQueryClient();
  const [name, setName] = useState('');
  const [error, setError] = useState<string | null>(null);

  const listsQuery = useQuery({
    queryKey: ['lists'],
    queryFn: () => api.lists.list(),
  });
  const viewsQuery = useQuery({
    queryKey: ['views'],
    queryFn: () => api.views.list(),
  });

  const createList = useMutation({
    mutationFn: () => api.lists.create({ name: name.trim(), entity_ids: [] }),
    onSuccess: () => {
      setName('');
      setError(null);
      void qc.invalidateQueries({ queryKey: ['lists'] });
    },
    onError: (err) => setError(err instanceof ApiError ? err.plain : 'Could not create list.'),
  });

  const lists = listsQuery.data?.items ?? [];
  const views = viewsQuery.data?.items ?? [];

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Lists & Saved Views"
        blurb="Segment verified DUAL_GOLD and SINGLE_READY consumers into reusable outreach audiences and saved CRM filters."
      />

      <Panel title="Create audience list">
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (!name.trim()) {
              setError('Enter a list name.');
              return;
            }
            createList.mutate();
          }}
        >
          <Field label="List name" className="min-w-56 flex-1" required>
            {(id) => <TextInput id={id} value={name} onChange={(e) => setName(e.target.value)} placeholder="Indore Vastu DUAL_GOLD" />}
          </Field>
          <Button type="submit" variant="primary" size="md" pending={createList.isPending} icon={<Plus className="size-4" aria-hidden />}>
            Create List
          </Button>
        </form>
        {error ? <p role="alert" className="mt-2 text-sm text-verdict-no">{error}</p> : null}
      </Panel>

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel title={`Lists (${lists.length})`} hint="Static or campaign-ready lead segments.">
          {lists.length === 0 ? (
            <EmptyState
              icon={<Tag className="size-5" aria-hidden />}
              title="No lists yet"
              nextStep="Create your first list above to group verified leads for automated email or WhatsApp cadences."
            />
          ) : (
            <ul className="space-y-2">
              {lists.map((l) => (
                <li key={l.view_id} className="flex items-center justify-between rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 px-3 py-2.5">
                  <span className="text-sm text-parchment">{l.name}</span>
                  <span className="kk-num text-2xs text-muted">{l.row_count ?? 0} leads</span>
                </li>
              ))}
            </ul>
          )}
        </Panel>

        <Panel title={`Saved Views (${views.length})`} hint="Reusable filter presets for the Leads workspace.">
          {views.length === 0 ? (
            <EmptyState
              icon={<Tag className="size-5" aria-hidden />}
              title="No saved views yet"
              nextStep="Save custom column and contact-tier filters from the Leads table."
            />
          ) : (
            <ul className="space-y-2">
              {views.map((v) => (
                <li key={v.view_id} className="flex items-center justify-between rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 px-3 py-2.5">
                  <span className="text-sm text-parchment">{v.name}</span>
                  <span className="kk-num text-2xs text-muted">{v.columns?.length ?? 0} cols</span>
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>
    </div>
  );
}
