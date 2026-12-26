'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Inbox, Mail, MessageCircle, RefreshCw, ShieldCheck } from 'lucide-react';
import { clsx } from 'clsx';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';

interface ConversationItem {
  id: string;
  entity_id?: string | null;
  channel: string;
  status: string;
  unread_count?: number;
  last_message_preview?: string | null;
  last_activity_at?: string | null;
  display_name?: string | null;
}

interface InboxMessage {
  id: string;
  direction?: string;
  body?: string | null;
  state?: string | null;
  created_at?: string | null;
}

async function fetchJson<T>(path: string): Promise<T> {
  const res = await fetch(`/api/v1${path}`, { credentials: 'include' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json() as Promise<T>;
}

export default function InboxPage() {
  const [channel, setChannel] = useState<'all' | 'whatsapp' | 'email'>('all');
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const inboxQuery = useQuery({
    queryKey: ['inbox', channel],
    queryFn: () =>
      fetchJson<{ items: ConversationItem[]; total: number; unread_total: number }>(
        channel === 'all' ? '/inbox?limit=50' : `/inbox?limit=50&channel=${channel}`,
      ),
    refetchInterval: 20_000,
    retry: false,
  });

  const messagesQuery = useQuery({
    queryKey: ['inbox', 'messages', selectedId],
    queryFn: () => fetchJson<{ items: InboxMessage[] }>(`/inbox/${encodeURIComponent(selectedId ?? '')}/messages?limit=100`),
    enabled: Boolean(selectedId),
    retry: false,
  });

  const items = inboxQuery.data?.items ?? [];
  const messages = messagesQuery.data?.items ?? [];
  const active = items.find((c) => c.id === selectedId) ?? null;

  return (
    <div className="space-y-5 pb-20 lg:pb-6">
      <PageHeader
        title="Unified Inbox"
        blurb="All WhatsApp (Zernio) and Email replies land here. Inbound replies automatically set automation_paused = 1 so bots never talk over you."
        actions={
          <Button
            variant="outline"
            size="sm"
            icon={<RefreshCw className="size-3.5" aria-hidden />}
            onClick={() => void inboxQuery.refetch()}
          >
            Refresh
          </Button>
        }
      />

      <div className="flex flex-wrap items-center gap-2">
        {(['all', 'whatsapp', 'email'] as const).map((tab) => (
          <button
            key={tab}
            type="button"
            onClick={() => setChannel(tab)}
            className={clsx(
              'rounded-[var(--radius-sm)] border px-3 py-1.5 text-xs font-medium capitalize transition-colors',
              channel === tab
                ? 'border-gold-500/60 bg-gold-500/15 text-gold-300'
                : 'kk-hairline bg-obsidian-850 text-muted hover:text-parchment',
            )}
          >
            {tab === 'all' ? `All (${inboxQuery.data?.total ?? 0})` : tab}
          </button>
        ))}
        <span className="ml-auto flex items-center gap-1.5 text-2xs text-muted">
          <ShieldCheck className="size-3.5 text-[#14B8A6]" aria-hidden />
          Kill-switch active: replies pause autopilot automatically
        </span>
      </div>

      <div className="grid gap-4 lg:grid-cols-[22rem_1fr]">
        <Panel title="Conversations" hint={`${inboxQuery.data?.unread_total ?? 0} unread`}>
          {inboxQuery.isLoading ? (
            <p className="text-sm text-muted">Loading threads…</p>
          ) : items.length === 0 ? (
            <EmptyState
              icon={<Inbox className="size-5" aria-hidden />}
              title="No replies yet"
              nextStep="When a DUAL_GOLD or SINGLE_READY lead replies on WhatsApp or Email, their thread appears here with automation paused."
            />
          ) : (
            <ul className="space-y-2">
              {items.map((conv) => (
                <li key={conv.id}>
                  <button
                    type="button"
                    onClick={() => setSelectedId(conv.id)}
                    className={clsx(
                      'w-full rounded-[var(--radius-md)] border p-3 text-left transition-colors',
                      selectedId === conv.id
                        ? 'border-gold-500/60 bg-obsidian-800'
                        : 'kk-hairline bg-obsidian-950/80 hover:bg-obsidian-900',
                    )}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex items-center gap-1.5 truncate text-sm font-medium text-parchment">
                        {conv.channel === 'whatsapp' ? (
                          <MessageCircle className="size-3.5 shrink-0 text-[#25D366]" aria-hidden />
                        ) : (
                          <Mail className="size-3.5 shrink-0 text-gold-500" aria-hidden />
                        )}
                        {conv.display_name || conv.entity_id || conv.id}
                      </span>
                      <StatusPill value={conv.status} label={conv.status} tone={conv.status === 'open' ? 'good' : 'info'} />
                    </div>
                    {conv.last_message_preview ? (
                      <p className="mt-1 line-clamp-2 text-xs text-muted">{conv.last_message_preview}</p>
                    ) : null}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Panel>

        <Panel
          title={active ? active.display_name || active.id : 'Thread Preview'}
          hint={active ? `Channel: ${active.channel} · Status: ${active.status}` : 'Select a conversation on the left'}
        >
          {!active ? (
            <EmptyState
              icon={<MessageCircle className="size-5" aria-hidden />}
              title="No conversation selected"
              nextStep="Choose a WhatsApp or Email thread to inspect delivery receipts and reply safely."
            />
          ) : messages.length === 0 ? (
            <p className="text-sm text-muted">No messages recorded in this thread yet.</p>
          ) : (
            <div className="space-y-2.5">
              {messages.map((m) => (
                <div
                  key={m.id}
                  className={clsx(
                    'max-w-[85%] rounded-[var(--radius-md)] border px-3 py-2 text-sm',
                    m.direction === 'outbound'
                      ? 'ml-auto border-gold-500/40 bg-gold-500/10 text-parchment'
                      : 'kk-hairline bg-obsidian-950 text-parchment',
                  )}
                >
                  <p>{m.body || '(empty message)'}</p>
                  <p className="kk-num mt-1 text-[10px] text-faint">
                    {m.direction ?? 'event'} · {m.state ?? 'logged'}
                  </p>
                </div>
              ))}
            </div>
          )}
        </Panel>
      </div>
    </div>
  );
}
