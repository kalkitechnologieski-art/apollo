'use client';

import { useState } from 'react';
import {
  ArrowRight,
  Bot,
  CheckCircle2,
  Mail,
  MessageCircle,
  Pause,
  Play,
  Radar,
  ShieldCheck,
  Sparkles,
  Zap,
} from 'lucide-react';
import { clsx } from 'clsx';
import { PageHeader, Panel } from '../../../components/page-header';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

type WorkflowMode = 'auto' | 'approval' | 'paused';

interface WorkflowPipeline {
  id: string;
  name: string;
  niche: string;
  description: string;
  mode: WorkflowMode;
  strictBoth: boolean;
  dailyCap: string;
  conversionEst: string;
  stages: { label: string; detail: string; accent: string }[];
  triggersToday: number;
  enrichedToday: number;
  sentToday: number;
}

const DEFAULT_PIPELINES: WorkflowPipeline[] = [
  {
    id: 'wf-ig-dual-gold',
    name: 'Competitor Reel Comment → Dual-Channel Outreach',
    niche: 'Astrology & Vastu',
    description:
      'Monitors Hyper-Hot competitor comments every 5–10m, runs 6-layer evidence-first OSINT, passes Contactable Map Gate, and triggers WhatsApp + Email.',
    mode: 'auto',
    strictBoth: true,
    dailyCap: '10 WA / 100 Email',
    conversionEst: '15–22%',
    stages: [
      { label: 'Signal', detail: 'Scrapling + XHR (IG/FB)', accent: 'var(--color-gold-500)' },
      { label: 'Enrich', detail: 'Socialscan → Ominis → Maigret', accent: '#38BDF8' },
      { label: 'Gate', detail: 'DUAL_GOLD (Email + WA)', accent: '#14B8A6' },
      { label: 'Outreach', detail: 'Zernio WA + Warm Email', accent: '#25D366' },
    ],
    triggersToday: 142,
    enrichedToday: 64,
    sentToday: 28,
  },
  {
    id: 'wf-gbp-pain',
    name: '1–3★ Google Maps Pain Review → Rapid Recovery Pitch',
    niche: 'Local Clinics & Builders',
    description:
      'Captures negative GBP reviews ("no reply", "rude staff"), pulls native phone + website email, verifies zero-send SMTP, and queues instant outreach.',
    mode: 'auto',
    strictBoth: false,
    dailyCap: '40 WA / 80 Email',
    conversionEst: '45–60%',
    stages: [
      { label: 'Signal', detail: 'Maps Scraper (15–30m)', accent: '#EF4444' },
      { label: 'Enrich', detail: 'GBP + Domain Crawl', accent: '#38BDF8' },
      { label: 'Gate', detail: 'SINGLE_READY / DUAL_GOLD', accent: '#14B8A6' },
      { label: 'Outreach', detail: 'Auto Follow-Up Sequence', accent: '#25D366' },
    ],
    triggersToday: 88,
    enrichedToday: 71,
    sentToday: 53,
  },
  {
    id: 'wf-tech-hiring',
    name: 'Public ATS Hiring + X Pain → Executive B2B Dossier',
    niche: 'Tech & SaaS Founders',
    description:
      'Zero-browser Greenhouse/Lever/Ashby + X reply listener. Runs Holehe, GHunt, GitFive & crt.sh correlation before enrolling verified founders.',
    mode: 'auto',
    strictBoth: false,
    dailyCap: '100 Email',
    conversionEst: '18–26%',
    stages: [
      { label: 'Signal', detail: 'ATS JSON + twikit + Reddit', accent: '#38BDF8' },
      { label: 'Enrich', detail: 'GitFive + Holehe + GHunt', accent: '#A78BFA' },
      { label: 'Gate', detail: 'AfterShip SMTP Verified', accent: '#14B8A6' },
      { label: 'Outreach', detail: '3-Step Warm Email Cadence', accent: 'var(--color-gold-500)' },
    ],
    triggersToday: 61,
    enrichedToday: 39,
    sentToday: 31,
  },
  {
    id: 'wf-tg-reddit',
    name: 'Telegram & Reddit High-Intent → Contactable Enrichment',
    niche: 'Global Self-Serve Leads',
    description:
      'Zero-browser MTProto/JSON capture with instant GLiNER2-ONNX buyer intent filter and automatic dead-letter retries for rate-limited handles.',
    mode: 'approval',
    strictBoth: false,
    dailyCap: '25 WA / 60 Email',
    conversionEst: '9–14%',
    stages: [
      { label: 'Signal', detail: 'Telethon + /new.json', accent: '#A78BFA' },
      { label: 'Enrich', detail: 'Enola / vesper + Naminter', accent: '#38BDF8' },
      { label: 'Gate', detail: 'Tier-1/2 WA or SMTP OK', accent: '#14B8A6' },
      { label: 'Outreach', detail: 'Review or Auto-Send', accent: '#E5B84B' },
    ],
    triggersToday: 119,
    enrichedToday: 44,
    sentToday: 12,
  },
];

export default function WorkflowsPage() {
  const [pipelines, setPipelines] = useState<WorkflowPipeline[]>(DEFAULT_PIPELINES);
  const [globalAuto, setGlobalAuto] = useState(true);

  const cycleMode = (id: string) => {
    setPipelines((prev) =>
      prev.map((wf) => {
        if (wf.id !== id) return wf;
        const next: WorkflowMode = wf.mode === 'auto' ? 'approval' : wf.mode === 'approval' ? 'paused' : 'auto';
        return { ...wf, mode: next };
      }),
    );
  };

  const toggleStrict = (id: string) => {
    setPipelines((prev) =>
      prev.map((wf) => (wf.id === id ? { ...wf, strictBoth: !wf.strictBoth } : wf)),
    );
  };

  const totalTriggered = pipelines.reduce((sum, p) => sum + p.triggersToday, 0);
  const totalEnriched = pipelines.reduce((sum, p) => sum + p.enrichedToday, 0);
  const totalSent = pipelines.reduce((sum, p) => sum + p.sentToday, 0);
  const activeAuto = pipelines.filter((p) => p.mode === 'auto').length;

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Automation Workflows"
        blurb="Pre-defined end-to-end pipelines from real-time signal capture through 6-layer OSINT enrichment, Contactable Map Gate, and automated outreach with minimal human intervention."
        actions={
          <Button
            variant={globalAuto ? 'primary' : 'outline'}
            size="sm"
            icon={<Zap className="size-3.5" aria-hidden />}
            onClick={() => setGlobalAuto((v) => !v)}
          >
            {globalAuto ? 'Autopilot: ON' : 'Autopilot: PAUSED'}
          </Button>
        }
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="Auto Pipelines" value={`${activeAuto}/${pipelines.length}`} hint="Running hands-free" icon={<Bot className="size-4 text-gold-500" aria-hidden />} />
        <MetricCard label="Signals Captured" value={String(totalTriggered)} hint="Today (live template)" icon={<Radar className="size-4 text-[#38BDF8]" aria-hidden />} />
        <MetricCard label="Contactable Enriched" value={String(totalEnriched)} hint="Verified Email / WA" icon={<ShieldCheck className="size-4 text-[#14B8A6]" aria-hidden />} />
        <MetricCard label="Outreach Fired" value={String(totalSent)} hint="Respects daily warm-up" icon={<Sparkles className="size-4 text-[#25D366]" aria-hidden />} />
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        {pipelines.map((wf) => (
          <Panel
            key={wf.id}
            title={wf.name}
            hint={`${wf.niche} · Daily cap: ${wf.dailyCap} · Est. yield: ${wf.conversionEst}`}
            right={
              <StatusPill
                value={wf.mode}
                label={wf.mode === 'auto' ? 'Auto-Run' : wf.mode === 'approval' ? 'Review First' : 'Paused'}
                tone={wf.mode === 'auto' ? 'good' : wf.mode === 'approval' ? 'warn' : 'info'}
              />
            }
          >
            <div className="space-y-4">
              <p className="text-sm text-muted">{wf.description}</p>

              <div className="grid grid-cols-2 gap-2 sm:flex sm:items-center sm:gap-1.5">
                {wf.stages.map((stage, idx) => (
                  <div key={stage.label} className="flex flex-1 items-center gap-1.5">
                    <div
                      className="min-w-0 flex-1 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/90 p-2.5"
                      style={{ borderTopColor: stage.accent, borderTopWidth: '2px' }}
                    >
                      <p className="text-2xs font-semibold uppercase tracking-wider text-parchment">{stage.label}</p>
                      <p className="mt-0.5 truncate text-2xs text-muted">{stage.detail}</p>
                    </div>
                    {idx < wf.stages.length - 1 ? (
                      <ArrowRight className="hidden size-3.5 shrink-0 text-faint sm:block" aria-hidden />
                    ) : null}
                  </div>
                ))}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3 border-t kk-hairline pt-3">
                <div className="flex flex-wrap items-center gap-3 text-xs text-muted">
                  <span className="kk-num flex items-center gap-1">
                    <CheckCircle2 className="size-3.5 text-[#14B8A6]" aria-hidden />
                    {wf.enrichedToday}/{wf.triggersToday} passed gate
                  </span>
                  <span className="kk-num flex items-center gap-1">
                    <MessageCircle className="size-3.5 text-[#25D366]" aria-hidden />
                    <Mail className="size-3.5 text-gold-500" aria-hidden />
                    {wf.sentToday} queued
                  </span>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={() => toggleStrict(wf.id)}
                    className={clsx(
                      'rounded-[var(--radius-sm)] border px-2 py-1 text-2xs font-medium transition-colors',
                      wf.strictBoth
                        ? 'border-gold-500/60 bg-gold-500/15 text-gold-300'
                        : 'kk-hairline bg-obsidian-850 text-muted hover:text-parchment',
                    )}
                  >
                    {wf.strictBoth ? 'Gate: Email + WA Both' : 'Gate: Email OR WA'}
                  </button>
                  <Button
                    variant="outline"
                    size="sm"
                    icon={wf.mode === 'paused' ? <Play className="size-3.5" aria-hidden /> : <Pause className="size-3.5" aria-hidden />}
                    onClick={() => cycleMode(wf.id)}
                  >
                    {wf.mode === 'auto' ? 'Switch to Review' : wf.mode === 'approval' ? 'Pause' : 'Enable Auto'}
                  </Button>
                </div>
              </div>
            </div>
          </Panel>
        ))}
      </div>

      <Panel
        title="Global Self-Serve Safety Guardrails"
        hint="Automated protections keep every client workspace ban-free without manual babysitting."
      >
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {[
            ['Identity Match >= 75', 'Prevents wrong-person merges across platforms using PFP + email/phone + city signals.'],
            ['Contactable-Only Map', 'HANDLE_ONLY leads stay silently in MariaDB until a verified Email or WhatsApp unlocks.'],
            ['Zero-Ban WA Ladder', 'Uses native wa.me proof + Indian E.164 carrier checks; never probes cold numbers via Zernio.'],
            ['Circuit Breaker + DLQ', 'Auto-pauses expired burner sessions and retries rate-limited handles at +15m and +2h.'],
          ].map(([title, body]) => (
            <div key={title} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/70 p-3">
              <p className="text-xs font-semibold text-parchment">{title}</p>
              <p className="mt-1 text-2xs text-muted">{body}</p>
            </div>
          ))}
        </div>
      </Panel>
    </div>
  );
}

function MetricCard({ label, value, hint, icon }: { label: string; value: string; hint: string; icon: React.ReactNode }) {
  return (
    <div className="kk-panel flex items-start justify-between gap-2 p-3.5">
      <div className="min-w-0">
        <p className="kk-label truncate">{label}</p>
        <p className="kk-num mt-1 text-xl font-semibold text-parchment">{value}</p>
        <p className="mt-0.5 text-2xs text-faint">{hint}</p>
      </div>
      <div className="grid size-8 shrink-0 place-items-center rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950">
        {icon}
      </div>
    </div>
  );
}
