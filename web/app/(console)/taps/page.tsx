'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, CheckCheck, ShieldCheck, X } from 'lucide-react';
import { api } from '../../../lib/api';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

export default function TapsPage() {
  const qc = useQueryClient();

  const tapsQuery = useQuery({
    queryKey: ['taps'],
    queryFn: () => api.taps.list(),
    refetchInterval: 15_000,
  });

  const approveMut = useMutation({
    mutationFn: (id: string) => api.taps.approve(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['taps'] }),
  });

  const rejectMut = useMutation({
    mutationFn: (id: string) => api.taps.reject(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['taps'] }),
  });

  const items = tapsQuery.data?.items ?? [];
  const staged = items.filter((t) => t.status === 'staged');

  const approveAll = async () => {
    for (const tap of staged) {
      await api.taps.approve(tap.tap_id).catch(() => null);
    }
    void qc.invalidateQueries({ queryKey: ['taps'] });
  };

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Approvals & Automation Queue"
        blurb="Exceptions and review-mode workflow actions land here. Enable Auto-Run on /workflows to send verified outreach hands-free."
        actions={
          staged.length > 0 ? (
            <Button variant="primary" size="sm" icon={<CheckCheck className="size-4" aria-hidden />} onClick={() => void approveAll()}>
              Approve All ({staged.length})
            </Button>
          ) : null
        }
      />

      <Panel title={`Pending (${staged.length})`} hint="Staged WhatsApp templates, email sequences, and CRM mutations.">
        {items.length === 0 ? (
          <EmptyState
            icon={<ShieldCheck className="size-5" aria-hidden />}
            title="Queue is clear"
            nextStep="When review-mode workflows stage an outreach message or map popover action, it appears here for one-tap approval."
          />
        ) : (
          <div className="space-y-3">
            {items.map((tap) => (
              <div key={tap.tap_id} className="flex flex-wrap items-center justify-between gap-3 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3.5">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <p className="truncate text-sm font-medium text-parchment">{tap.action}</p>
                    <StatusPill
                      value={tap.status}
                      label={tap.status}
                      tone={tap.status === 'approved' ? 'good' : tap.status === 'staged' ? 'warn' : 'info'}
                    />
                  </div>
                  <p className="kk-num mt-0.5 truncate text-2xs text-muted">{tap.path}</p>
                </div>
                {tap.status === 'staged' ? (
                  <div className="flex items-center gap-2">
                    <Button size="sm" variant="primary" icon={<Check className="size-3.5" aria-hidden />} onClick={() => approveMut.mutate(tap.tap_id)}>
                      Approve
                    </Button>
                    <Button size="sm" variant="ghost" icon={<X className="size-3.5" aria-hidden />} onClick={() => rejectMut.mutate(tap.tap_id)}>
                      Reject
                    </Button>
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}
