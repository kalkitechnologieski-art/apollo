'use client';

import Link from 'next/link';
import { useQuery } from '@tanstack/react-query';
import { Mail, MessageCircle, ShieldCheck, Sparkles, Zap } from 'lucide-react';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';

interface BindingState {
  bound?: boolean;
  provider?: string | null;
  status?: string | null;
  phone_number_id?: string | null;
}

interface WaTemplate {
  name: string;
  language?: string;
  category?: string;
  status?: string;
  body_preview?: string | null;
}

async function fetchJson<T>(path: string): Promise<T> {
  const res = await fetch(`/api/v1${path}`, { credentials: 'include' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json() as Promise<T>;
}

export default function OutreachPage() {
  const bindingQuery = useQuery({
    queryKey: ['whatsapp', 'binding'],
    queryFn: () => fetchJson<BindingState>('/whatsapp/binding'),
    retry: false,
  });

  const templatesQuery = useQuery({
    queryKey: ['whatsapp', 'templates'],
    queryFn: () => fetchJson<{ items: WaTemplate[] }>('/whatsapp/templates'),
    retry: false,
  });

  const templates = templatesQuery.data?.items ?? [];
  const binding = bindingQuery.data;

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Outreach Rails"
        blurb="Automated, ban-safe WhatsApp (Zernio Meta Cloud API) and multi-domain Email outreach. Every send enforces opt-in, daily warm-up caps, and atomic dedupe locks."
        actions={
          <Link
            href="/workflows"
            className="inline-flex h-8 items-center gap-1.5 rounded-[var(--radius-md)] border border-gold-500/60 bg-gold-500/15 px-3 text-xs font-medium text-gold-300 hover:bg-gold-500/25"
          >
            <Zap className="size-3.5" aria-hidden />
            Automation Workflows
          </Link>
        }
      />

      <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
        <Panel title="WhatsApp (Zernio WABA)" hint="Zero cold-number probing">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-sm text-parchment">
              <MessageCircle className="size-4 text-[#25D366]" aria-hidden />
              {binding?.bound ? binding.phone_number_id || 'Connected' : 'Ready to connect'}
            </span>
            <StatusPill
              value={binding?.bound ? 'bound' : 'pending'}
              label={binding?.bound ? 'Connected' : 'Connect in Settings'}
              tone={binding?.bound ? 'good' : 'warn'}
            />
          </div>
          <p className="mt-2 text-2xs text-muted">
            Uses approved Meta templates + 3-question Astrology/Vastu Flows. Inbound replies pause automation instantly.
          </p>
        </Panel>

        <Panel title="Warm Email Rail" hint="Brevo / SMTP rotation">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-sm text-parchment">
              <Mail className="size-4 text-gold-500" aria-hidden />
              15 → 30 → 50 → 80 / day
            </span>
            <StatusPill value="guarded" label="Warm-up safe" tone="good" />
          </div>
          <p className="mt-2 text-2xs text-muted">
            Never sends cold from root domain kalki-intelligence.in. Enforces SPF/DKIM/DMARC, RFC-8058 unsubscribe, and &lt;3% bounce pause.
          </p>
        </Panel>

        <Panel title="Track B Opt-In Bridge" hint="Private commenters → DUAL_GOLD">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-sm text-parchment">
              <Sparkles className="size-4 text-[#14B8A6]" aria-hidden />
              kalki.link/c/&#123;id&#125;
            </span>
            <StatusPill value="dpdp" label="DPDP Opt-In" tone="info" />
          </div>
          <p className="mt-2 text-2xs text-muted">
            AI drafts Hinglish/Hindi/English public replies for SIGNAL_ONLY leads inviting them to a 30-second diagnostic.
          </p>
        </Panel>
      </div>

      <Panel title={`WhatsApp Templates (${templates.length})`} hint="Mirrored approved templates from Zernio">
        {templates.length === 0 ? (
          <EmptyState
            icon={<ShieldCheck className="size-5" aria-hidden />}
            title="No approved templates mirrored yet"
            nextStep="Bind your Zernio WhatsApp Business number in Settings to sync approved templates and unlock direct map-dot outreach."
          />
        ) : (
          <div className="grid gap-3 md:grid-cols-2">
            {templates.map((tpl) => (
              <div key={`${tpl.name}-${tpl.language ?? 'en'}`} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3.5">
                <div className="flex items-center justify-between gap-2">
                  <p className="truncate text-sm font-medium text-parchment">{tpl.name}</p>
                  <StatusPill
                    value={tpl.status ?? 'pending'}
                    label={tpl.status ?? 'pending'}
                    tone={tpl.status === 'APPROVED' || tpl.status === 'approved' ? 'good' : 'warn'}
                  />
                </div>
                <p className="kk-num mt-0.5 text-2xs text-faint">
                  {tpl.category ?? 'UTILITY'} · {tpl.language ?? 'en'}
                </p>
                {tpl.body_preview ? <p className="mt-2 text-xs text-muted">{tpl.body_preview}</p> : null}
              </div>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}
