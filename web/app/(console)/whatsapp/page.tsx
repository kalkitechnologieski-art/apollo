'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  CheckCircle2,
  Clock,
  ExternalLink,
  Link2,
  MessageCircle,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Trash2,
  Zap,
} from 'lucide-react';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';
import { request } from '../../../lib/api';

interface CredentialPublic {
  id: string;
  label?: string;
  kind?: string;
  provider?: string;
  version?: number;
  created_at?: number;
  revoked_at?: number;
}

interface BindingOut {
  id?: string;
  binding_kind?: string;
  account_ref?: string;
  phone_number_ref?: string;
  phone_tail?: string | null;
  display_name?: string;
  verified_business?: boolean;
  limit_tier?: string;
  limit_daily?: number | null;
  quality_rating?: string;
  status?: string;
  webhook_state?: string;
  verification?: string;
}

interface ConnectCapability {
  capability: string;
  connected: boolean;
  implemented: boolean;
  state: string | null;
  flow?: { flow_id?: string; state?: string; expires_at?: number; failure_code?: string } | null;
  credential?: CredentialPublic | null;
}

interface ConnectState {
  org8: string;
  capabilities: ConnectCapability[];
  binding: BindingOut | null;
}

interface ConnectStartOut {
  capability: string;
  state: string;
  flow_id: string;
  callback_url: string;
  redirect_after: string;
  authorize_url: string;
  expires_in: number;
  handoff?: { available?: boolean; missing?: string; next_step?: string };
}

interface BindingResponse {
  binding: BindingOut | null;
  credential: CredentialPublic | null;
  caps?: {
    whatsapp_per_day?: number;
    whatsapp_per_hour?: number;
    min_spacing_seconds?: number;
    send_window_local?: string[];
    timezone?: string;
    tap_ttl_seconds?: number;
    quality_rating?: string;
    binding_limit_tier?: string;
    binding_limit_daily?: number | null;
  };
  templates?: Record<string, number>;
  note?: string;
}

interface WaTemplate {
  id?: string;
  name: string;
  language?: string;
  category?: string;
  status?: string;
  rejection_reason?: string | null;
  variable_count?: number;
  body_preview?: string | null;
  last_synced_at?: number;
}

export default function WhatsAppZernioPage() {
  const qc = useQueryClient();
  const [notice, setNotice] = useState<{ tone: 'good' | 'bad' | 'warn'; text: string } | null>(null);
  const [accountRef, setAccountRef] = useState('');
  const [phoneNumberRef, setPhoneNumberRef] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [phone, setPhone] = useState('');
  const [bindingKind, setBindingKind] = useState<'cloud_api' | 'embedded_signup' | 'bsp_hosted' | 'onprem_gateway'>('bsp_hosted');
  const [credential, setCredential] = useState('');

  const connectQuery = useQuery({
    queryKey: ['connect', 'state'],
    queryFn: () => request<ConnectState>('GET', '/connect'),
    refetchInterval: 20_000,
    retry: false,
  });

  const bindingQuery = useQuery({
    queryKey: ['whatsapp', 'binding'],
    queryFn: () => request<BindingResponse>('GET', '/whatsapp/binding'),
    refetchInterval: 20_000,
    retry: false,
  });

  const templatesQuery = useQuery({
    queryKey: ['whatsapp', 'templates'],
    queryFn: () => request<{ items: WaTemplate[]; note?: string }>('GET', '/whatsapp/templates'),
    retry: false,
  });

  const startOAuth = useMutation({
    mutationFn: () =>
      request<ConnectStartOut>('POST', '/connect/whatsapp_messaging/start', {
        query: { redirect_after: '/whatsapp' },
        body: {},
      }),
    onSuccess: (res) => {
      if (res.authorize_url) {
        setNotice({ tone: 'good', text: 'Opening Zernio white-label Meta Embedded Signup…' });
        window.open(res.authorize_url, '_blank', 'noopener,noreferrer');
      } else {
        setNotice({
          tone: 'warn',
          text:
            res.handoff?.missing ||
            res.handoff?.next_step ||
            'Handshake staged. Configure connector handoff to launch Meta consent.',
        });
      }
      void qc.invalidateQueries({ queryKey: ['connect', 'state'] });
    },
    onError: (err: Error) => setNotice({ tone: 'bad', text: err.message }),
  });

  const disconnectOAuth = useMutation({
    mutationFn: () => request('DELETE', '/connect/whatsapp_messaging'),
    onSuccess: () => {
      setNotice({ tone: 'warn', text: 'WhatsApp connector revoked and bindings disconnected.' });
      void qc.invalidateQueries({ queryKey: ['connect', 'state'] });
      void qc.invalidateQueries({ queryKey: ['whatsapp', 'binding'] });
    },
    onError: (err: Error) => setNotice({ tone: 'bad', text: err.message }),
  });

  const saveBinding = useMutation({
    mutationFn: () =>
      request<BindingResponse>('POST', '/whatsapp/binding', {
        body: {
          account_ref: accountRef.trim(),
          phone_number_ref: phoneNumberRef.trim(),
          display_name: displayName.trim(),
          binding_kind: bindingKind,
          ...(phone.trim() ? { phone: phone.trim() } : {}),
          ...(credential.trim() ? { credential: credential.trim() } : {}),
        },
      }),
    onSuccess: () => {
      setAccountRef('');
      setPhoneNumberRef('');
      setDisplayName('');
      setPhone('');
      setCredential('');
      setNotice({ tone: 'good', text: 'WhatsApp account staged. Complete provider callback to verify as connected.' });
      void qc.invalidateQueries({ queryKey: ['whatsapp', 'binding'] });
      void qc.invalidateQueries({ queryKey: ['connect', 'state'] });
    },
    onError: (err: Error) => setNotice({ tone: 'bad', text: err.message }),
  });

  const unbind = useMutation({
    mutationFn: () => request('DELETE', '/whatsapp/binding'),
    onSuccess: () => {
      setNotice({ tone: 'warn', text: 'Sending number disconnected and credential revoked.' });
      void qc.invalidateQueries({ queryKey: ['whatsapp', 'binding'] });
      void qc.invalidateQueries({ queryKey: ['connect', 'state'] });
    },
    onError: (err: Error) => setNotice({ tone: 'bad', text: err.message }),
  });

  const waCap = connectQuery.data?.capabilities?.find((c) => c.capability === 'whatsapp_messaging');
  const binding = bindingQuery.data?.binding ?? connectQuery.data?.binding ?? null;
  const caps = bindingQuery.data?.caps;
  const templates = templatesQuery.data?.items ?? [];
  const bindingLabel =
    binding?.display_name ||
    (binding?.phone_tail ? `•••• ${binding.phone_tail}` : null) ||
    binding?.phone_number_ref ||
    binding?.account_ref ||
    'No WABA number bound yet';

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="WhatsApp (Zernio WABA)"
        blurb="White-label Meta Tech Provider connector for zero-ban WhatsApp outreach, 3-question Astrology/Vastu Flows, template mirroring, and instant reply kill-switch."
        actions={
          <>
            <Button
              variant="outline"
              size="sm"
              icon={<RefreshCw className="size-3.5" aria-hidden />}
              onClick={() => {
                void connectQuery.refetch();
                void bindingQuery.refetch();
                void templatesQuery.refetch();
              }}
            >
              Refresh
            </Button>
            {waCap?.connected || waCap?.flow ? (
              <Button
                variant="ghost"
                size="sm"
                icon={<Trash2 className="size-3.5" aria-hidden />}
                pending={disconnectOAuth.isPending}
                onClick={() => disconnectOAuth.mutate()}
              >
                {waCap?.connected ? 'Disconnect' : 'Cancel Handshake'}
              </Button>
            ) : (
              <Button
                variant="primary"
                size="sm"
                icon={<ExternalLink className="size-3.5" aria-hidden />}
                pending={startOAuth.isPending}
                onClick={() => startOAuth.mutate()}
              >
                Connect via Zernio
              </Button>
            )}
          </>
        }
      />

      {notice ? (
        <div
          role="status"
          className={`rounded-[var(--radius-md)] border px-3.5 py-2.5 text-sm ${
            notice.tone === 'good'
              ? 'border-[#14B8A6]/50 bg-[#14B8A6]/10 text-[#5EEAD4]'
              : notice.tone === 'warn'
                ? 'border-gold-500/50 bg-gold-500/10 text-gold-300'
                : 'border-verdict-no/50 bg-verdict-no/10 text-verdict-no'
          }`}
        >
          {notice.text}
        </div>
      ) : null}

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricBox
          label="Connector Status"
          value={waCap?.connected ? 'Connected' : waCap?.state ? waCap.state : 'Ready'}
          tone={waCap?.connected ? 'good' : 'warn'}
          icon={<MessageCircle className="size-4 text-[#25D366]" aria-hidden />}
        />
        <MetricBox
          label="Daily Send Cap"
          value={`${caps?.whatsapp_per_day ?? 10} / day`}
          tone="info"
          icon={<Zap className="size-4 text-gold-500" aria-hidden />}
        />
        <MetricBox
          label="Hourly / Spacing"
          value={`${caps?.whatsapp_per_hour ?? 2}/hr · ${Math.round((caps?.min_spacing_seconds ?? 1800) / 60)}m`}
          tone="info"
          icon={<Clock className="size-4 text-[#38BDF8]" aria-hidden />}
        />
        <MetricBox
          label="Mirrored Templates"
          value={String(templates.length)}
          tone={templates.length > 0 ? 'good' : 'warn'}
          icon={<CheckCircle2 className="size-4 text-[#14B8A6]" aria-hidden />}
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel
          title="1 · One-Click White-Label Onboarding"
          hint="Recommended: launches Zernio's Meta Embedded Signup inside your org (AES-256-GCM encrypted)."
        >
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3">
              <div>
                <p className="text-sm font-medium text-parchment">{bindingLabel}</p>
                <p className="kk-num text-2xs text-muted">
                  Org: {connectQuery.data?.org8 ?? '—'} · Window: {(caps?.send_window_local ?? ['09:00', '23:00']).join('–')} {caps?.timezone ?? 'Asia/Kolkata'}
                  {binding?.quality_rating ? ` · Quality: ${binding.quality_rating}` : ''}
                </p>
              </div>
              <StatusPill
                value={binding?.status ?? 'pending'}
                label={binding ? (binding.status ?? 'bound') : 'Unbound'}
                tone={binding?.status === 'connected' ? 'good' : 'warn'}
              />
            </div>

            <div className="flex flex-wrap gap-2">
              <Button
                variant="primary"
                size="md"
                icon={<Link2 className="size-4" aria-hidden />}
                pending={startOAuth.isPending}
                onClick={() => startOAuth.mutate()}
              >
                Launch Zernio Embedded Signup
              </Button>
              {binding ? (
                <Button variant="ghost" size="md" pending={unbind.isPending} onClick={() => unbind.mutate()}>
                  Unbind Number
                </Button>
              ) : null}
              <Link
                href="/inbox"
                className="inline-flex h-9 items-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-3 text-xs font-medium text-parchment hover:bg-obsidian-800"
              >
                Open Unified Inbox
              </Link>
              <Link
                href="/outreach"
                className="inline-flex h-9 items-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-3 text-xs font-medium text-parchment hover:bg-obsidian-800"
              >
                Open Outreach Console
              </Link>
            </div>
            {binding?.verification ? <p className="text-2xs text-faint">{binding.verification}</p> : null}
          </div>
        </Panel>

        <Panel
          title="2 · Manual Account Binding"
          hint="Use when staging an account ref manually before provider callback verification."
        >
          <form
            className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              if (!accountRef.trim()) {
                setNotice({ tone: 'bad', text: 'Enter the WABA / Zernio Account Reference.' });
                return;
              }
              saveBinding.mutate();
            }}
          >
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Account Ref (WABA / Zernio ID)" required>
                {(id) => (
                  <TextInput
                    id={id}
                    value={accountRef}
                    onChange={(e) => setAccountRef(e.target.value)}
                    placeholder="e.g. 55667788990011"
                  />
                )}
              </Field>
              <Field label="Phone Number Ref (optional)">
                {(id) => (
                  <TextInput
                    id={id}
                    value={phoneNumberRef}
                    onChange={(e) => setPhoneNumberRef(e.target.value)}
                    placeholder="e.g. 109283746501234"
                  />
                )}
              </Field>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Display Name (optional)">
                {(id) => (
                  <TextInput
                    id={id}
                    value={displayName}
                    onChange={(e) => setDisplayName(e.target.value)}
                    placeholder="KALKI Advisory"
                  />
                )}
              </Field>
              <Field label="Phone E.164 (optional)">
                {(id) => (
                  <TextInput
                    id={id}
                    value={phone}
                    onChange={(e) => setPhone(e.target.value)}
                    placeholder="+919876543210"
                  />
                )}
              </Field>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Binding Kind">
                {(id) => (
                  <select
                    id={id}
                    value={bindingKind}
                    onChange={(e) => setBindingKind(e.target.value as typeof bindingKind)}
                    className="h-9 w-full rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 px-2.5 text-sm text-parchment focus:border-silver-400 focus:outline-none"
                  >
                    <option value="bsp_hosted">BSP Hosted (Zernio)</option>
                    <option value="embedded_signup">Meta Embedded Signup</option>
                    <option value="cloud_api">Direct Cloud API</option>
                    <option value="onprem_gateway">On-Prem Gateway</option>
                  </select>
                )}
              </Field>
              <Field label="Provider Token (sealed, optional)">
                {(id) => (
                  <TextInput
                    id={id}
                    type="password"
                    value={credential}
                    onChange={(e) => setCredential(e.target.value)}
                    placeholder="Stored AES-256-GCM; never shown again"
                    autoComplete="new-password"
                  />
                )}
              </Field>
            </div>
            <Button type="submit" variant="outline" size="md" pending={saveBinding.isPending}>
              Save Pending Binding
            </Button>
          </form>
        </Panel>
      </div>

      <Panel
        title={`3 · Approved Template Mirror (${templates.length})`}
        hint="Read-only mirror synced from Zernio / Meta. Unapproved templates are displayed but never silently sent."
      >
        {templates.length === 0 ? (
          <EmptyState
            icon={<MessageCircle className="size-5" aria-hidden />}
            title="No WhatsApp templates mirrored yet"
            nextStep="Once your Zernio WABA number is connected, approved Utility & Marketing templates sync here automatically for 1-click outreach."
          />
        ) : (
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {templates.map((tpl) => (
              <div key={`${tpl.name}-${tpl.language ?? 'en'}`} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3.5">
                <div className="flex items-start justify-between gap-2">
                  <p className="truncate text-sm font-medium text-parchment">{tpl.name}</p>
                  <StatusPill
                    value={tpl.status ?? 'pending'}
                    label={tpl.status ?? 'pending'}
                    tone={tpl.status?.toLowerCase() === 'approved' ? 'good' : 'warn'}
                  />
                </div>
                <p className="kk-num mt-0.5 text-2xs text-faint">
                  {tpl.category ?? 'UTILITY'} · {tpl.language ?? 'en'}
                  {tpl.variable_count ? ` · ${tpl.variable_count} vars` : ''}
                </p>
                {tpl.body_preview ? <p className="mt-2 text-xs text-muted">{tpl.body_preview}</p> : null}
                {tpl.rejection_reason ? <p className="mt-1 text-2xs text-verdict-no">{tpl.rejection_reason}</p> : null}
              </div>
            ))}
          </div>
        )}
      </Panel>

      <Panel
        title="4 · Industry-Grade Anti-Ban & Revenue Architecture"
        hint="Enforced across api/app/routers/whatsapp.py, connect.py, and collectors/wa_verifier.py"
      >
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {[
            ['Zero Cold Probing', 'Never calls bulk unofficial number-check APIs. Uses wa.me native proof + E.164 +91[6-9]\\d{9} carrier check.', <ShieldCheck key="i" className="size-4 text-[#14B8A6]" aria-hidden />],
            ['Reply Kill-Switch', 'Inbound Zernio webhook immediately sets automation_paused = 1 and routes the lead to /inbox.', <Activity key="i" className="size-4 text-gold-500" aria-hidden />],
            ['3-Q WhatsApp Flow', 'Opt-in leads run a 3-question Astrology (DOB/TOB/City) or Vastu (Property/Facing/PIN) qualification flow.', <Sparkles key="i" className="size-4 text-[#38BDF8]" aria-hidden />],
            ['Meta CAPI Feedback', '1-tap [Booked] / [Paid INR] fires SHA-256 hashed server-side conversion events for ad optimization.', <Zap key="i" className="size-4 text-[#25D366]" aria-hidden />],
          ].map(([title, body, icon]) => (
            <div key={String(title)} className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/70 p-3">
              <div className="flex items-center gap-2">
                {icon}
                <p className="text-xs font-semibold text-parchment">{title}</p>
              </div>
              <p className="mt-1.5 text-2xs text-muted">{body}</p>
            </div>
          ))}
        </div>
      </Panel>

      {connectQuery.data?.capabilities && connectQuery.data.capabilities.length > 0 ? (
        <Panel title="All Platform Connectors" hint="Full capability registry from GET /api/v1/connect">
          <div className="flex flex-wrap gap-2">
            {connectQuery.data.capabilities.map((c) => (
              <StatusPill
                key={c.capability}
                value={c.capability}
                label={`${c.capability}: ${c.connected ? 'connected' : c.implemented ? 'ready' : 'roadmap'}`}
                tone={c.connected ? 'good' : c.implemented ? 'warn' : 'info'}
              />
            ))}
          </div>
        </Panel>
      ) : null}
    </div>
  );
}

function MetricBox({
  label,
  value,
  tone,
  icon,
}: {
  label: string;
  value: string;
  tone: 'good' | 'warn' | 'info' | 'bad';
  icon: React.ReactNode;
}) {
  return (
    <div className="kk-panel flex items-start justify-between gap-2 p-3.5">
      <div className="min-w-0">
        <p className="kk-label truncate">{label}</p>
        <p className="kk-num mt-1 text-base font-semibold text-parchment">{value}</p>
        <div className="mt-1">
          <StatusPill value={tone} label={tone === 'good' ? 'OK' : tone === 'warn' ? 'Action' : 'Active'} tone={tone} />
        </div>
      </div>
      <div className="grid size-8 shrink-0 place-items-center rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950">
        {icon}
      </div>
    </div>
  );
}
