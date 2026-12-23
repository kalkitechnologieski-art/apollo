'use client';

import { useEffect, useMemo, useState } from 'react';
import { MapPin, Sparkles, Swords } from 'lucide-react';
import type { LeadDetail, ProvenanceRecord } from '../types/api';
import { ago, clock, hostOf, isoFromEpoch, num } from '../lib/format';
import { stageLabels } from '../lib/tokens';
import { useLead, useLeadRowPatcher } from '../hooks/use-leads';
import { usePermission } from '../hooks/use-permission';
import { ActionButton } from './action-button';
import { Drawer, Modal } from './ui/dialog';
import { Button } from './ui/button';
import { Field, Select, TextArea, TextInput } from './ui/field';
import { StagePill, StatusPill } from './status-pill';
import { ProvenanceTimeline } from './provenance-timeline';
import { EmptyState } from './empty-state';
import { CardSkeleton } from './ui/skeleton';

const CRM_STAGES = ['New', 'Assigned', 'Contacted', 'Qualified', 'Won', 'Lost', 'Suppressed'];

export function LeadDrawer({ leadId, onClose }: { leadId: string | null; onClose: () => void }) {
  const query = useLead(leadId);
  const patchRows = useLeadRowPatcher();
  const { can } = usePermission();
  const [stage, setStage] = useState('New');
  const [notes, setNotes] = useState('');
  const [detail, setDetail] = useState<ProvenanceRecord | null>(null);

  useEffect(() => {
    if (!query.data) return;
    setStage(query.data.crm_stage || 'New');
    setNotes(query.data.notes ?? '');
  }, [query.data]);

  const lead = query.data as LeadDetail | undefined;
  const dirty = Boolean(lead) && (stage !== (lead?.crm_stage || 'New') || notes !== (lead?.notes ?? ''));

  const saveBody = useMemo(
    () => ({ crm_stage: stage, notes, updated_at: new Date().toISOString() }),
    [stage, notes],
  );

  return (
    <>
      <Drawer open={Boolean(leadId)} onOpenChange={(open) => !open && onClose()} title={lead?.name ?? 'Lead'} subtitle={
        lead ? (
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="kk-num">{lead.entity_id}</span>
            <span>{lead.platform}</span>
            <StagePill stage={lead.enrichment_stage} />
            <StatusPill value={lead.entity_role} />
          </span>
        ) : null
      }>
        {query.isPending ? (
          <div className="space-y-3">
            <CardSkeleton lines={3} />
            <CardSkeleton lines={6} />
          </div>
        ) : query.isError || !lead ? (
          <EmptyState
            title="This lead could not be opened"
            nextStep="It may have been suppressed by a dedupe pass, or it belongs to another workspace. Retry the read, or close and reload the grid — if it keeps failing, the request id in the toast is what we need to trace it."
            action={
              <>
                <Button onClick={() => void query.refetch()} pending={query.isFetching}>
                  Try again
                </Button>
                <Button variant="ghost" onClick={onClose}>
                  Close
                </Button>
              </>
            }
          />
        ) : (
          <div className="space-y-5">
            <ProvenanceTimeline records={lead.provenance ?? []} onSelect={setDetail} />

            <section className="kk-panel">
              <h3 className="border-b kk-hairline px-4 py-2.5 text-sm font-medium text-parchment">
                Identity resolution
              </h3>
              {(lead.identifiers ?? []).length === 0 ? (
                <p className="px-4 py-3 text-sm text-muted">
                  No platform identifiers resolved yet. Enrichment is what attaches handles, phone and email to
                  this record.
                </p>
              ) : (
                <ul className="divide-y kk-hairline">
                  {lead.identifiers?.map((identifier) => (
                    <li key={`${identifier.id_type}:${identifier.platform}:${identifier.id_value}`} className="flex items-center justify-between gap-3 px-4 py-2 text-sm">
                      <span className="kk-num truncate text-parchment-dim">
                        {identifier.id_type} · {identifier.platform} · {identifier.id_value}
                      </span>
                      <StatusPill value={identifier.verified ? 'active' : 'pending'} label={identifier.verified ? 'Verified' : 'Unverified'} tone={identifier.verified ? 'good' : 'warn'} />
                    </li>
                  ))}
                </ul>
              )}
            </section>

            <section className="grid gap-4 sm:grid-cols-2">
              <Field label="CRM stage">
                {(id) => (
                  <Select id={id} value={stage} onChange={(event) => setStage(event.target.value)} disabled={!can('lead.write')}>
                    {CRM_STAGES.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>
              <div className="flex flex-col justify-end gap-1.5">
                <span className="kk-label">Enrichment</span>
                <p className="text-sm text-parchment-dim">
                  {stageLabels.enrichment[lead.enrichment_stage]} ·{' '}
                  {lead.crm?.lead_id ? (
                    <span className="kk-num">CRM {lead.crm.lead_id}</span>
                  ) : (
                    'not in CRM yet'
                  )}
                </p>
              </div>
            </section>

            <Field label="Working notes" hint="Saved against this record and exported with it.">
              {(id) => (
                <TextArea
                  id={id}
                  rows={3}
                  value={notes}
                  disabled={!can('lead.write')}
                  onChange={(event) => setNotes(event.target.value)}
                />
              )}
            </Field>

            <div className="flex flex-wrap items-center gap-2 border-t kk-hairline pt-4">
              <ActionButton
                action="leads.save"
                variant="primary"
                params={{ id: lead.entity_id }}
                body={saveBody}
                disabled={!dirty}
                optimistic={() => patchRows([lead.entity_id], { crm_stage: stage, notes })}
                invalidate={[['leads'], ['views']]}
              />
              <ActionButton
                action="enrich.one"
                params={{ id: lead.entity_id }}
                icon={<Sparkles className="size-3.5" aria-hidden />}
                invalidate={[['leads'], ['enrich']]}
              />
              {lead.pin_code ? (
                <span className="kk-num inline-flex items-center gap-1.5 text-2xs text-muted">
                  <MapPin className="size-3.5" aria-hidden /> {lead.pin_code}
                  {lead.lat !== null && lead.lng !== null ? ` · ${lead.lat.toFixed(3)}, ${lead.lng.toFixed(3)}` : ''}
                </span>
              ) : null}
            </div>

            <div className="flex flex-wrap items-center gap-2 border-t kk-hairline pt-4">
              <StageAction lead={lead} />
              <ActionButton
                action="leads.markCompetitor"
                variant="danger"
                params={{ id: lead.entity_id }}
                icon={<Swords className="size-3.5" aria-hidden />}
                invalidate={[['leads'], ['competitors']]}
                onDone={onClose}
              />
            </div>

            {(lead.signals ?? []).length > 0 ? (
              <section className="kk-panel">
                <h3 className="border-b kk-hairline px-4 py-2.5 text-sm font-medium text-parchment">
                  Recent signals
                </h3>
                <ul className="divide-y kk-hairline">
                  {lead.signals?.slice(0, 6).map((signal) => (
                    <li key={signal.id} className="px-4 py-2.5">
                      <p className="text-sm text-parchment-dim">{signal.excerpt || signal.kind}</p>
                      <p className="kk-num mt-0.5 text-2xs text-muted">
                        {signal.platform} · {signal.kind} · {ago(isoFromEpoch(signal.detected_at))} ·{' '}
                        {signal.source_url ? hostOf(signal.source_url) : 'no source link'}
                      </p>
                    </li>
                  ))}
                </ul>
              </section>
            ) : null}
          </div>
        )}
      </Drawer>

      <Modal
        open={Boolean(detail)}
        onOpenChange={(open) => !open && setDetail(null)}
        title="Collector record"
        description="Exactly what the gateway stored for this claim."
      >
        <pre className="kk-num max-h-80 overflow-auto rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 p-3 text-2xs text-parchment-dim">
          {JSON.stringify(detail ?? {}, null, 2)}
        </pre>
        {detail ? (
          <p className="mt-2 text-xs text-muted">
            Collected {clock(detail.collected_at)} IST{detail.rule_id ? ` · rule ${detail.rule_id}` : ''}
            {detail.job_id ? ` · job ${detail.job_id}` : ''}
          </p>
        ) : null}
      </Modal>
    </>
  );
}

/**
 * Staging a send is the only way anything leaves. The body shown here is the body the capability
 * gets hashed, so what you approve is literally what was drafted.
 */
function StageAction({ lead }: { lead: LeadDetail }) {
  const [draft, setDraft] = useState('');
  const [open, setOpen] = useState(false);
  const { can } = usePermission();

  if (!can('tap.stage')) return null;

  const recipient = lead.phone ?? lead.email ?? lead.handle ?? lead.name;

  return (
    <>
      <Button variant="outline" onClick={() => setOpen(true)}>
        Stage this send for approval
      </Button>
      <Modal
        open={open}
        onOpenChange={setOpen}
        title="Stage this send for approval"
        description="Nothing goes out now. This creates a staged action that expires in 60 seconds unless you tap it."
        footer={
          <>
            <button type="button" onClick={() => setOpen(false)} className="text-sm text-muted hover:text-parchment">
              Not now
            </button>
            <ActionButton
              action="taps.stage"
              variant="primary"
              body={{
                action: lead.email ? 'send_email' : 'send_whatsapp',
                path: `/leads/${lead.entity_id}/message`,
                body: { entity_id: lead.entity_id, to: recipient, message: draft },
              }}
              invalidate={[['taps']]}
              onDone={() => setOpen(false)}
            />
          </>
        }
      >
        <Field label="Message" hint={`${recipient} will receive this text. Edit it here and the hash changes with it.`}>
          {(id) => (
            <TextArea id={id} rows={4} value={draft} onChange={(event) => setDraft(event.target.value)} />
          )}
        </Field>
        <p className="mt-2 text-xs text-muted">
          The org window is 09:00–23:00 IST and today’s lane cap is enforced at approve time, not here.
        </p>
      </Modal>
    </>
  );
}
