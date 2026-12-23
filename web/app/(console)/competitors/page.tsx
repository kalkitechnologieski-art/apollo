'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Plus, Swords, Trash2 } from 'lucide-react';
import { ApiError, api } from '../../../lib/api';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';

export default function CompetitorsPage() {
  const qc = useQueryClient();
  const [name, setName] = useState('');
  const [platform, setPlatform] = useState('instagram');
  const [domain, setDomain] = useState('');
  const [reason, setReason] = useState('Auto-monitored rival signal source');
  const [error, setError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: ['competitors'],
    queryFn: () => api.competitors.list(),
  });

  const addMut = useMutation({
    mutationFn: () =>
      api.competitors.add({
        name: name.trim(),
        platform: platform.trim(),
        domain: domain.trim() || undefined,
        reason: reason.trim(),
      }),
    onSuccess: () => {
      setName('');
      setDomain('');
      setError(null);
      void qc.invalidateQueries({ queryKey: ['competitors'] });
    },
    onError: (err) => setError(err instanceof ApiError ? err.plain : 'Could not add competitor.'),
  });

  const removeMut = useMutation({
    mutationFn: (id: string) => api.competitors.remove(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['competitors'] }),
    onError: (err) => setError(err instanceof ApiError ? err.plain : 'Could not remove competitor.'),
  });

  const items = query.data?.items ?? [];

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Competitor Watchlist"
        blurb="Rivals detected by GLiNER2-ONNX are auto-promoted here and polled using the 3-tier priority scheduler (Hyper-Hot 5–10m, Warm 30–45m, Cold 12–24h)."
      />

      <Panel title="Add rival to watchlist" hint="Feeds automated comment & review capture pipelines.">
        <form
          className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5"
          onSubmit={(e) => {
            e.preventDefault();
            if (!name.trim()) {
              setError('Enter a competitor name or handle.');
              return;
            }
            addMut.mutate();
          }}
        >
          <Field label="Name or handle" required>
            {(id) => <TextInput id={id} value={name} onChange={(e) => setName(e.target.value)} placeholder="@rival_handle" />}
          </Field>
          <Field label="Platform">
            {(id) => (
              <select
                id={id}
                value={platform}
                onChange={(e) => setPlatform(e.target.value)}
                className="h-9 w-full rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 px-2.5 text-sm text-parchment"
              >
                <option value="instagram">Instagram</option>
                <option value="facebook">Facebook</option>
                <option value="x">X / Twitter</option>
                <option value="gbp">Google Maps / GBP</option>
                <option value="reddit">Reddit</option>
                <option value="telegram">Telegram</option>
              </select>
            )}
          </Field>
          <Field label="Domain (optional)">
            {(id) => <TextInput id={id} value={domain} onChange={(e) => setDomain(e.target.value)} placeholder="rival.in" />}
          </Field>
          <Field label="Reason">
            {(id) => <TextInput id={id} value={reason} onChange={(e) => setReason(e.target.value)} />}
          </Field>
          <div className="flex items-end">
            <Button type="submit" variant="primary" size="md" className="w-full" pending={addMut.isPending} icon={<Plus className="size-4" aria-hidden />}>
              Add Rival
            </Button>
          </div>
        </form>
        {error ? <p role="alert" className="mt-2 text-sm text-verdict-no">{error}</p> : null}
      </Panel>

      <Panel title={`Active Watchlist (${items.length})`} hint="Rival handles are blocked from consumer CRM leads automatically.">
        {query.isLoading ? (
          <p className="text-sm text-muted">Loading watchlist…</p>
        ) : items.length === 0 ? (
          <EmptyState
            icon={<Swords className="size-5" aria-hidden />}
            title="No competitors tracked yet"
            nextStep="Add a rival Instagram/Facebook/X account or GBP listing above to start automated comment and review capture."
          />
        ) : (
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {items.map((item) => (
              <div key={item.watch_id} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3.5">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium text-parchment">{item.name}</p>
                    <p className="truncate text-xs text-muted">{item.domain ?? item.platform}</p>
                  </div>
                  <StatusPill value={item.platform} label={item.platform} tone="info" />
                </div>
                {item.reason ? <p className="mt-2 text-xs text-faint">{item.reason}</p> : null}
                <div className="mt-3 flex justify-end">
                  <Button
                    variant="ghost"
                    size="sm"
                    icon={<Trash2 className="size-3.5" aria-hidden />}
                    onClick={() => removeMut.mutate(item.watch_id)}
                  >
                    Remove
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}
