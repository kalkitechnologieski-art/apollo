'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { RefreshCcwDot, RefreshCw, Webhook } from 'lucide-react';
import { api } from '../../../lib/api';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

export default function CrmSyncPage() {
  const qc = useQueryClient();

  const statusQuery = useQuery({
    queryKey: ['crm', 'status'],
    queryFn: () => api.crm.status(),
    retry: false,
  });

  const syncMut = useMutation({
    mutationFn: () => api.crm.sync({}),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['crm', 'status'] }),
  });

  const reconcileMut = useMutation({
    mutationFn: () => api.crm.reconcile(),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['crm', 'status'] }),
  });

  const status = statusQuery.data;

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="CRM Sync"
        blurb="Automated bidirectional sync between contactable OSINT entities (DUAL_GOLD & SINGLE_READY) and EspoCRM 10.1.8."
        actions={
          <>
            <Button variant="outline" size="sm" pending={reconcileMut.isPending} icon={<RefreshCw className="size-3.5" aria-hidden />} onClick={() => reconcileMut.mutate()}>
              Reconcile
            </Button>
            <Button variant="primary" size="sm" pending={syncMut.isPending} icon={<RefreshCcwDot className="size-3.5" aria-hidden />} onClick={() => syncMut.mutate()}>
              Sync Now
            </Button>
          </>
        }
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <div className="kk-panel p-3.5">
          <p className="kk-label">Connection</p>
          <div className="mt-1.5">
            <StatusPill
              value={status?.state ?? 'idle'}
              label={status?.state === 'running' ? 'Syncing' : status?.state === 'error' ? 'Error' : 'Ready'}
              tone={status?.state === 'error' ? 'bad' : status?.state === 'running' ? 'info' : 'good'}
            />
          </div>
        </div>
        <div className="kk-panel p-3.5">
          <p className="kk-label">Mirrored Leads</p>
          <p className="kk-num mt-1 text-xl font-semibold text-parchment">{status?.mirrored ?? 0}</p>
        </div>
        <div className="kk-panel p-3.5">
          <p className="kk-label">Pending Queue</p>
          <p className="kk-num mt-1 text-xl font-semibold text-parchment">{status?.pending ?? 0}</p>
        </div>
        <div className="kk-panel p-3.5">
          <p className="kk-label">Drift</p>
          <p className="kk-num mt-1 text-xl font-semibold text-parchment">{status?.drift ?? 0}</p>
        </div>
      </div>

      <Panel title="Sync Activity & Webhooks" hint="HMAC-SHA256 verified webhook mirror ledger.">
        {(status?.events?.length ?? 0) === 0 ? (
          <EmptyState
            icon={<Webhook className="size-5" aria-hidden />}
            title="No sync events yet"
            nextStep="Set KALKI_CRM_BASE_URL and KALKI_ESPO_ADMIN_USER in Settings or .env to activate automated EspoCRM mirroring."
          />
        ) : (
          <ul className="space-y-2">
            {(status?.events ?? []).map((ev) => (
              <li key={ev.event_id} className="flex items-center justify-between rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 px-3 py-2 text-sm">
                <span className="truncate text-parchment">{ev.kind || ev.entity_id || 'sync'}</span>
                <StatusPill value={ev.state} label={ev.state} tone={ev.state === 'ok' ? 'good' : ev.state === 'queued' ? 'warn' : 'bad'} />
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
