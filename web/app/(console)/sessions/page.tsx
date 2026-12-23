'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Activity, ExternalLink, Pause, RefreshCw, ShieldAlert } from 'lucide-react';
import { api } from '../../../lib/api';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

export default function SessionsPage() {
  const qc = useQueryClient();

  const health = useQuery({
    queryKey: ['ops', 'health'],
    queryFn: () => api.ops.health(),
    refetchInterval: 15_000,
  });

  const sessions = useQuery({
    queryKey: ['sessions'],
    queryFn: () => api.sessions.list(),
    retry: false,
  });

  const verifyMut = useMutation({
    mutationFn: (session_id: string) => api.sessions.verify({ session_id }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['sessions'] }),
  });

  const pauseMut = useMutation({
    mutationFn: (id: string) => api.sessions.pause(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['sessions'] }),
  });

  const novncMut = useMutation({
    mutationFn: (session_id: string) => api.sessions.novncStart({ session_id }),
    onSuccess: (res) => {
      if (res.url) window.open(res.url, '_blank', 'noopener,noreferrer');
    },
  });

  const h = health.data;
  const items = sessions.data?.items ?? [];

  const runtimeChecks: [string, string][] = h
    ? [
        ['api', h.api],
        ['worker', h.worker],
        ['db', h.db],
        ['queue', String(h.queue_depth)],
        ['ram', `${h.mem_used_mb}/${h.mem_limit_mb} MB`],
      ]
    : [];

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Collection Sessions & Health"
        blurb="Live VPS health, burner session circuit breakers, and serialized Tier-2 browser slots (MemoryMax=1100M, concurrency=1)."
        actions={
          <Button variant="outline" size="sm" icon={<RefreshCw className="size-3.5" aria-hidden />} onClick={() => void health.refetch()}>
            Refresh
          </Button>
        }
      />

      <Panel title="Core Runtime Checks" hint="Real-time status from GET /api/v1/ops/health">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
          {runtimeChecks.map(([key, val]) => (
            <div key={key} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3">
              <p className="kk-label">{key}</p>
              <div className="mt-1.5">
                <StatusPill
                  value={val}
                  label={val}
                  tone={val === 'ok' ? 'good' : val === 'degraded' ? 'warn' : val === 'down' ? 'bad' : 'info'}
                />
              </div>
            </div>
          ))}
        </div>
      </Panel>

      <Panel title={`Browser Burner Sessions (${items.length})`} hint="Circuit breakers auto-pause platforms on challenge_required or login_required.">
        {items.length === 0 ? (
          <EmptyState
            icon={<ShieldAlert className="size-5" aria-hidden />}
            title="No browser sessions enrolled"
            nextStep="Tier-0 protocol collectors (Reddit JSON, Telegram, ATS JSON) run without browsers. Add burner sessions here when enabling Tier-2 IG/FB sweeps."
          />
        ) : (
          <div className="grid gap-3 md:grid-cols-2">
            {items.map((s) => (
              <div key={s.session_id} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-4">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <p className="text-sm font-medium text-parchment">{s.platform}</p>
                    <p className="kk-num text-2xs text-muted">{s.account_label || s.session_id}</p>
                  </div>
                  <StatusPill
                    value={s.state}
                    label={s.state}
                    tone={s.state === 'active' ? 'good' : s.state === 'expired' ? 'bad' : 'warn'}
                  />
                </div>
                <div className="mt-3 flex flex-wrap gap-2">
                  <Button size="sm" variant="outline" icon={<Activity className="size-3.5" aria-hidden />} onClick={() => verifyMut.mutate(s.session_id)}>
                    Verify
                  </Button>
                  <Button size="sm" variant="outline" icon={<ExternalLink className="size-3.5" aria-hidden />} onClick={() => novncMut.mutate(s.session_id)}>
                    Launch noVNC Login
                  </Button>
                  <Button size="sm" variant="ghost" icon={<Pause className="size-3.5" aria-hidden />} onClick={() => pauseMut.mutate(s.session_id)}>
                    Pause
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
