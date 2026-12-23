'use client';

import Link from 'next/link';
import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { KeyRound, Mail, MessageCircle, Shield, Users } from 'lucide-react';
import { ApiError, api } from '../../../lib/api';
import { useSession } from '../../../hooks/use-permission';
import { PageHeader, Panel } from '../../../components/page-header';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';

export default function SettingsPage() {
  const qc = useQueryClient();
  const { me } = useSession();
  const [provider, setProvider] = useState('zernio');
  const [credValue, setCredValue] = useState('');
  const [msg, setMsg] = useState<string | null>(null);

  const credsQuery = useQuery({
    queryKey: ['org', 'credentials'],
    queryFn: () => api.org.credentials(),
    retry: false,
  });

  const membersQuery = useQuery({
    queryKey: ['org', 'members'],
    queryFn: () => api.org.members(),
    retry: false,
  });

  const saveCred = useMutation({
    mutationFn: () => api.org.saveCredential({ provider, value: credValue.trim() }),
    onSuccess: () => {
      setCredValue('');
      setMsg(`Saved ${provider} credential securely (AES-256-GCM).`);
      void qc.invalidateQueries({ queryKey: ['org', 'credentials'] });
    },
    onError: (err) => setMsg(err instanceof ApiError ? err.plain : 'Could not save credential.'),
  });

  const creds = credsQuery.data?.items ?? [];
  const members = membersQuery.data?.items ?? [];

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Settings & Integrations"
        blurb="Configure WhatsApp (Zernio), warm email sending domains, encrypted credentials, team seats, and optional two-step security."
      />

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel title="Outreach Channels" hint="Self-serve workspace connectors.">
          <div className="space-y-3">
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3">
              <div className="flex items-center gap-2.5">
                <MessageCircle className="size-4 text-[#25D366]" aria-hidden />
                <div>
                  <p className="text-sm font-medium text-parchment">Zernio WhatsApp Business</p>
                  <p className="text-2xs text-muted">Meta Tech Provider · zero cold-number probing</p>
                </div>
              </div>
              <StatusPill value="configured" label="Ready" tone="good" />
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 p-3">
              <div className="flex items-center gap-2.5">
                <Mail className="size-4 text-gold-500" aria-hidden />
                <div>
                  <p className="text-sm font-medium text-parchment">Email Automation (SMTP / Listmonk)</p>
                  <p className="text-2xs text-muted">Warm-up ramp 15 → 30 → 50 → 80/day</p>
                </div>
              </div>
              <StatusPill value="configured" label="Ready" tone="good" />
            </div>
          </div>
        </Panel>

        <Panel title="Account Security (2FA)" hint="Optional until you turn it on; strongly recommended for owners.">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <Shield className="size-4 text-gold-500" aria-hidden />
              <div>
                <p className="text-sm font-medium text-parchment">{me?.email ?? 'Operator account'}</p>
                <p className="text-2xs text-muted">
                  Two-step verification is {me?.mfa_enrolled ? 'enabled' : 'optional (currently off)'}.
                </p>
              </div>
            </div>
            <Link
              href="/mfa"
              className="inline-flex h-8 items-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-3 text-xs font-medium text-parchment hover:bg-obsidian-800"
            >
              {me?.mfa_enrolled ? 'Manage 2FA' : 'Set up 2FA'}
            </Link>
          </div>
        </Panel>
      </div>

      <Panel title="Encrypted Integration Vault" hint="Credentials are stored encrypted at rest and never echoed back.">
        <form
          className="grid gap-3 sm:grid-cols-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (!credValue.trim()) return;
            saveCred.mutate();
          }}
        >
          <Field label="Provider">
            {(id) => (
              <select
                id={id}
                value={provider}
                onChange={(e) => setProvider(e.target.value)}
                className="h-9 w-full rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 px-2.5 text-sm text-parchment"
              >
                <option value="zernio">Zernio API Key</option>
                <option value="smtp">SMTP Password</option>
                <option value="proxy">Sticky 4G/5G Proxy URL</option>
                <option value="espocrm">EspoCRM API Key</option>
              </select>
            )}
          </Field>
          <Field label="Secret Value">
            {(id) => (
              <TextInput id={id} type="password" value={credValue} onChange={(e) => setCredValue(e.target.value)} placeholder="Paste key or URL" />
            )}
          </Field>
          <div className="flex items-end">
            <Button type="submit" variant="primary" size="md" className="w-full" pending={saveCred.isPending} icon={<KeyRound className="size-4" aria-hidden />}>
              Save Encrypted
            </Button>
          </div>
        </form>
        {msg ? <p className="mt-2 text-xs text-gold-300">{msg}</p> : null}
        {creds.length > 0 ? (
          <div className="mt-3 flex flex-wrap gap-2">
            {creds.map((c) => (
              <StatusPill key={c.provider} value={c.provider} label={`${c.provider}: ${c.set ? 'set' : 'empty'}`} tone={c.set ? 'good' : 'info'} />
            ))}
          </div>
        ) : null}
      </Panel>

      <Panel title={`Team Seats (${members.length})`} hint="Workspace members and roles.">
        {members.length === 0 ? (
          <p className="flex items-center gap-2 text-sm text-muted">
            <Users className="size-4" aria-hidden />
            You are the active workspace owner.
          </p>
        ) : (
          <ul className="space-y-2">
            {members.map((m) => (
              <li key={m.user_id} className="flex items-center justify-between rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950/80 px-3 py-2 text-sm">
                <span className="truncate text-parchment">{m.email}</span>
                <StatusPill value={m.role} label={m.role} tone="info" />
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
