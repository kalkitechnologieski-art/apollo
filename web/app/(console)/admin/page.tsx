'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Building2, CheckCircle2, PauseCircle } from 'lucide-react';
import { api } from '../../../lib/api';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

export default function AdminOrgsPage() {
  const qc = useQueryClient();

  const orgsQuery = useQuery({
    queryKey: ['platform', 'orgs'],
    queryFn: () => api.platform.orgs(),
    retry: false,
  });

  const approveMut = useMutation({
    mutationFn: (id: string) => api.platform.approveOrg(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['platform', 'orgs'] }),
  });

  const suspendMut = useMutation({
    mutationFn: (id: string) => api.platform.suspendOrg(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['platform', 'orgs'] }),
  });

  const orgs = orgsQuery.data?.items ?? [];

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Global Organisations"
        blurb="Multi-tenant self-serve client workspaces with isolated MariaDB 11 schemas (kalki_t_<org8>) and automated onboarding."
      />

      <Panel title={`Client Workspaces (${orgs.length})`} hint="Approve new self-serve signups or manage workspace status.">
        {orgs.length === 0 ? (
          <EmptyState
            icon={<Building2 className="size-5" aria-hidden />}
            title="No client organisations listed"
            nextStep="New workspaces submitted via /request-access will appear here for activation."
          />
        ) : (
          <div className="grid gap-3 md:grid-cols-2">
            {orgs.map((org) => (
              <div key={org.org_id} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-4">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium text-parchment">{org.name}</p>
                    <p className="kk-num text-2xs text-muted">{org.org_id}</p>
                  </div>
                  <StatusPill
                    value={org.status ?? 'active'}
                    label={org.status ?? 'active'}
                    tone={org.status === 'active' ? 'good' : org.status === 'pending' ? 'warn' : 'info'}
                  />
                </div>
                <div className="mt-3 flex flex-wrap gap-2">
                  {org.status !== 'active' ? (
                    <Button size="sm" variant="primary" icon={<CheckCircle2 className="size-3.5" aria-hidden />} onClick={() => approveMut.mutate(org.org_id)}>
                      Approve
                    </Button>
                  ) : (
                    <Button size="sm" variant="ghost" icon={<PauseCircle className="size-3.5" aria-hidden />} onClick={() => suspendMut.mutate(org.org_id)}>
                      Suspend
                    </Button>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}
