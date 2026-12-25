'use client';

import { useQuery } from '@tanstack/react-query';
import { Activity, Cpu, Eye, Gauge, RefreshCw, ShieldCheck } from 'lucide-react';
import { PageHeader, Panel } from '../../../components/page-header';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

interface RawHealth {
  ok?: boolean;
  state?: string;
  checks?: Record<string, string>;
  limits?: Record<string, number>;
}

const PROXY_PLAN = [
  { lane: 'Google Maps / GBP + 1–3★ Pain Reviews', capMb: 800, priority: 'Priority 1', roi: '~80% contactable', color: '#E5B84B' },
  { lane: 'Indian Directories (Justdial / IndiaMART / Magicbricks)', capMb: 700, priority: 'Priority 2', roi: '~75–85% contactable', color: '#14B8A6' },
  { lane: 'SearXNG / Search Unblock Fallback', capMb: 250, priority: 'Priority 3', roi: 'Unlocks all pivots', color: '#38BDF8' },
  { lane: 'Website 403 / Cloudflare Retry Only', capMb: 200, priority: 'Priority 4', roi: '90% sites cost 0 MB', color: '#A78BFA' },
  { lane: 'IG / FB / X Business Fallback (Pauses @ 70%)', capMb: 510, priority: 'Fallback Only', roi: 'Reserved last 30% for GBP', color: '#EF4444' },
];

export default function OpsPage() {
  const healthQuery = useQuery({
    queryKey: ['ops', 'health', 'raw'],
    queryFn: async () => {
      const res = await fetch('/api/v1/ops/health', { credentials: 'include' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return res.json() as Promise<RawHealth>;
    },
    refetchInterval: 15_000,
  });

  const checks = healthQuery.data?.checks ?? {};
  const limits = healthQuery.data?.limits ?? {};

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Ops & Proxy Radar"
        blurb="Live VPS runtime checks, Top-5 High-ROI 2.5 GB DataImpulse mobile proxy budget allocation, OCR/vision readiness, and anti-ban safety guards."
        actions={
          <Button variant="outline" size="sm" icon={<RefreshCw className="size-3.5" aria-hidden />} onClick={() => void healthQuery.refetch()}>
            Refresh
          </Button>
        }
      />

      <Panel title="Live Runtime Health" hint="Direct telemetry from GET /api/v1/ops/health">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
          {Object.entries(checks).map(([k, v]) => (
            <div key={k} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3">
              <p className="kk-label">{k}</p>
              <div className="mt-1.5">
                <StatusPill
                  value={v}
                  label={v}
                  tone={v === 'up' || v === 'fresh' || v === 'ready' || v === 'on-demand' ? 'good' : v === 'absent' || v === 'unknown' ? 'warn' : 'bad'}
                />
              </div>
            </div>
          ))}
        </div>
      </Panel>

      <Panel
        title="2.5 GB Mobile Proxy Allocation (High-ROI First)"
        hint="Enforced by collectors/proxy_router.py — Telegram, Reddit direct, ATS, DNS, direct websites & email verify consume 0 MB."
      >
        <div className="space-y-3">
          {PROXY_PLAN.map((row) => (
            <div key={row.lane} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-parchment">{row.lane}</p>
                  <p className="text-2xs text-muted">{row.roi}</p>
                </div>
                <div className="flex items-center gap-2">
                  <StatusPill value={row.priority} label={row.priority} tone={row.priority === 'Fallback Only' ? 'warn' : 'info'} />
                  <span className="kk-num text-xs font-semibold text-parchment">{row.capMb} MB/mo cap</span>
                </div>
              </div>
              <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-obsidian-800">
                <div className="h-full rounded-full" style={{ width: `${Math.min(100, Math.round((row.capMb / 2560) * 100))}%`, background: row.color }} />
              </div>
            </div>
          ))}
        </div>
      </Panel>

      <div className="grid gap-4 md:grid-cols-3">
        <InfoTile icon={<Eye className="size-4 text-[#14B8A6]" aria-hidden />} title="Vision & Cover OCR" body="tesseract 5.3.0 live on VPS + Pillow/NumPy dHash-64 avatar matching & placeholder rejection. Zero PyTorch." />
        <InfoTile icon={<Cpu className="size-4 text-[#38BDF8]" aria-hidden />} title="Memory Discipline" body="Scoped burst ceiling MemoryMax=1100M, concurrency=1 browser mutex, worker mem_limit=260m." />
        <InfoTile icon={<ShieldCheck className="size-4 text-gold-500" aria-hidden />} title="Rate & Send Caps" body={`Cold email cap: ${limits.cold_email_per_day ?? 100}/day · WhatsApp cap: ${limits.whatsapp_per_day ?? 10}/day · Auth IP: ${limits.auth_ip_per_min ?? 10}/min.`} />
      </div>

      <Panel title="Guardian Self-Healing" hint="Active protections preventing silent stalls">
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {[
            ['Worker DB Auto-Reconnect', 'Ping + retry on MariaDB Server has gone away.'],
            ['Proxy Soft/Hard Guards', 'Alerts at 80% (2.0 GB); pauses social @ 70%; hard-pauses @ 95%.'],
            ['Noise Domain Quarantine', 'Blocks gaming, wallpaper & CJK Q&A spam before CRM entry.'],
            ['Sunday Canary Probe', 'Monitors false-positive drift across OSINT tools automatically.'],
          ].map(([t, b]) => (
            <div key={t} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/70 p-3">
              <p className="flex items-center gap-1.5 text-xs font-semibold text-parchment">
                <Activity className="size-3.5 text-[#14B8A6]" aria-hidden />
                {t}
              </p>
              <p className="mt-1 text-2xs text-muted">{b}</p>
            </div>
          ))}
        </div>
      </Panel>
    </div>
  );
}

function InfoTile({ icon, title, body }: { icon: React.ReactNode; title: string; body: string }) {
  return (
    <div className="kk-panel p-4">
      <div className="flex items-center gap-2">
        {icon}
        <h3 className="text-sm font-medium text-parchment">{title}</h3>
      </div>
      <p className="mt-1.5 text-xs text-muted">{body}</p>
    </div>
  );
}
