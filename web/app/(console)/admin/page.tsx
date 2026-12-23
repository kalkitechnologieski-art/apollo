'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Building2, ShieldCheck } from 'lucide-react';
import type { Org, OrgRequestRow } from '../../../types/api';
import { api } from '../../../lib/api';
import { ago, num } from '../../../lib/format';
import { usePermission } from '../../../hooks/use-permission';
import { useAction } from '../../../hooks/use-action';
import { ActionButton } from '../../../components/action-button';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState, MissingRead } from '../../../components/empty-state';
import { StatusPill } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, Select, TextInput } from '../../../components/ui/field';
import { Modal } from '../../../components/ui/dialog';
import { CardSkeleton } from '../../../components/ui/skeleton';

/**
 * The platform plane: every tenant on this deployment and the access queue behind it.
 * Reads are real gateway reads; an unexposed read says so instead of showing a guess.
 */
export default function AdminPage() {
  const { isPlatformAdmin } = usePermission();
  const [planId, setPlanId] = useState('');
  const [viewAs, setViewAs] = useState<Org | null>(null);
  const [viewReason, setViewReason] = useState('');
  const [viewRole, setViewRole] = useState<'founder' | 'operator' | 'viewer'>('founder');
  const impersonateRun = useAction('platform.impersonate');

  const submitImpersonation = async () => {
    if (!viewAs || viewReason.trim().length < 3) return;
    const result = await impersonateRun.run({
      params: { id: viewAs.org_id },
      body: { role: viewRole, reason: viewReason.trim() },
      invalidate: [['auth', 'me'], ['org']],
    });
    if (result !== null) {
      const redirect = (result as { redirect_to?: string }).redirect_to ?? '/';
      // Full load: the impersonation child cookie must be re-read before any tenant cache exists.
      window.location.assign(redirect);
    }
  };

  const orgs = useQuery({
    queryKey: ['platform', 'orgs'],
    queryFn: () => api.platform.orgs(),
    enabled: isPlatformAdmin,
    staleTime: 20_000,
  });
  const requests = useQuery({
    queryKey: ['platform', 'requests'],
    queryFn: () => api.platform.requests(),
    enabled: isPlatformAdmin,
    retry: (count, error) => !isNotFound(error) && count < 2,
  });
  const plans = useQuery({
    queryKey: ['platform', 'plans'],
    queryFn: () => api.platform.plans(),
    enabled: isPlatformAdmin,
    retry: (count, error) => !isNotFound(error) && count < 1,
  });

  if (!isPlatformAdmin) {
    return (
      <EmptyState
        title="The platform plane is not on your seat"
        nextStep="This screen manages every tenant on the deployment, so it only opens for a KALKI platform administrator. Your own workspace settings live under Settings."
      />
    );
  }

  const orgItems = orgs.data?.items ?? [];
  const requestItems = requests.data?.items ?? [];
  const planItems = plans.data?.items ?? [];
  const plansState: 'loading' | 'ready' | 'unavailable' = plans.isPending
    ? 'loading'
    : planItems.length > 0
      ? 'ready'
      : 'unavailable';

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Organisations"
        blurb="Every tenant on this deployment, the access queue behind it, and the plan that caps it. Approving provisions a separate schema for that organisation."
        meta={
          <>
            <span className="kk-num text-2xs text-muted">{num(orgItems.length)} tenants</span>
            <span className="kk-num text-2xs text-muted">
              {num(orgItems.filter((org) => org.status === 'active').length)} active
            </span>
            <span className="kk-num text-2xs text-muted">{num(requestItems.length)} requests</span>
          </>
        }
        actions={
          <ActionButton
            action="platform.reloadOrgs"
            icon={<Building2 className="size-3.5" aria-hidden />}
            invalidate={[['platform']]}
          />
        }
      />

      <Panel title="Tenants" hint="Newest state first. Suspend kills live sessions; impersonation opens a client view with a banner.">
        {orgs.isPending ? (
          <CardSkeleton lines={4} />
        ) : orgs.isError ? (
          <EmptyState
            title="The tenant list could not be loaded"
            nextStep="Retry once. If it keeps failing, your platform session may have expired; sign in again before approving anything."
            action={
              <Button size="xs" onClick={() => void orgs.refetch()}>
                Try again
              </Button>
            }
          />
        ) : orgItems.length === 0 ? (
          <EmptyState
            title="No organisation exists yet"
            nextStep="The first request from the sign-up screen creates one here in the pending state. Approve it from the queue below."
          />
        ) : (
          <ul className="divide-y divide-[var(--color-obsidian-800)]">
            {orgItems.map((org) => (
              <OrgLine key={org.org_id} org={org} onViewAs={setViewAs} />
            ))}
          </ul>
        )}
      </Panel>

      <Panel
        title="Access requests"
        hint="Approving activates the tenant and picks the plan that caps its seats, sends and retention."
        right={
          planItems.length > 0 ? (
            <label className="flex items-center gap-2 text-2xs text-muted">
              Plan
              <Select value={planId} onChange={(event) => setPlanId(event.target.value)} className="min-h-9 w-40 text-2xs">
                <option value="">Pick a plan…</option>
                {planItems.map((plan) => (
                  <option key={plan.plan_id} value={plan.plan_id}>
                    {plan.name}
                  </option>
                ))}
              </Select>
            </label>
          ) : null
        }
      >
        {requests.isPending ? (
          <CardSkeleton lines={3} />
        ) : requests.isError ? (
          isNotFound(requests.error) ? (
            <MissingRead what="The access request queue" gapId="G3" />
          ) : (
            <EmptyState
              title="The request queue could not be loaded"
              nextStep="Retry once. Requests stay pending until an administrator approves them, so a failed read never loses one."
              action={
                <Button size="xs" onClick={() => void requests.refetch()}>
                  Try again
                </Button>
              }
            />
          )
        ) : requestItems.length === 0 ? (
          <EmptyState
            title="No request is waiting"
            nextStep="Requests arrive from the public Request access screen. Once one lands here it can be approved or left pending."
          />
        ) : (
          <ul className="divide-y divide-[var(--color-obsidian-800)]">
            {requestItems.map((request) => (
              <RequestLine key={request.request_id} request={request} planId={planId} plansState={plansState} />
            ))}
          </ul>
        )}
      </Panel>

      <Modal
        open={viewAs !== null}
        onOpenChange={(next) => {
          if (!next) {
            setViewAs(null);
            setViewReason('');
          }
        }}
        title={viewAs ? `View ${viewAs.name} as its team` : 'Client view'}
        description="The reason is written to the audit trail both sides can read. The client banner stays until you exit."
        footer={
          <>
            <Button variant="ghost" onClick={() => setViewAs(null)}>
              Not now
            </Button>
            <Button
              variant="primary"
              pending={impersonateRun.isPending}
              disabled={viewReason.trim().length < 3}
              onClick={() => void submitImpersonation()}
            >
              Open client view
            </Button>
          </>
        }
      >
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void submitImpersonation();
          }}
          noValidate
        >
          <Field label="Reason" required hint="At least three characters; it is quoted in the client's audit trail.">
            {(id) => (
              <TextInput
                id={id}
                value={viewReason}
                onChange={(event) => setViewReason(event.target.value)}
                placeholder="Support: reviewing the failed map sync with the client"
              />
            )}
          </Field>
          <Field label="Role in the client view" hint="Founder can approve taps; viewer only reads.">
            {(id) => (
              <Select id={id} value={viewRole} onChange={(event) => setViewRole(event.target.value as typeof viewRole)}>
                <option value="founder">Owner (founder)</option>
                <option value="operator">Operator</option>
                <option value="viewer">Viewer</option>
              </Select>
            )}
          </Field>
          <button type="submit" className="sr-only">
            Open client view
          </button>
        </form>
      </Modal>
    </div>
  );
}

function OrgLine({ org, onViewAs }: { org: Org; onViewAs: (org: Org) => void }) {
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-2 py-2.5 first:pt-0 last:pb-0">
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm text-parchment">{org.name}</p>
        <p className="kk-num truncate text-2xs text-muted">
          {org.org8} · {org.plan_name ?? org.plan_id} · created {ago(org.created_at)}
        </p>
        <p className="kk-num text-2xs text-faint">
          {num(org.seats_used)}/{num(org.seats_limit)} seats · {num(org.leads_total)} leads
        </p>
      </div>
      <StatusPill value={org.status} />
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          size="xs"
          variant="quiet"
          icon={<ShieldCheck className="size-3.5" aria-hidden />}
          onClick={() => onViewAs(org)}
        >
          View as
        </Button>
        {org.status !== 'suspended' ? (
          <ActionButton action="platform.suspendOrg" params={{ id: org.org_id }} size="xs" variant="danger" />
        ) : null}
      </div>
    </li>
  );
}

function RequestLine({
  request,
  planId,
  plansState,
}: {
  request: OrgRequestRow;
  planId: string;
  plansState: 'loading' | 'ready' | 'unavailable';
}) {
  const target = request.org_id ?? request.request_id;
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-2 py-2.5 first:pt-0 last:pb-0">
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm text-parchment">
          {request.org_name} <span className="text-muted">· {request.domain}</span>
        </p>
        <p className="kk-num truncate text-2xs text-muted">
          {request.requester_name} · {request.requester_email} · {ago(request.created_at)}
        </p>
        {request.note ? <p className="line-clamp-2 text-2xs text-faint">{request.note}</p> : null}
      </div>
      <StatusPill value={request.status} />
      {request.status === 'pending' ? (
        <ActionButton
          action="platform.approveRequest"
          params={{ id: target }}
          body={{ plan_id: planId }}
          size="xs"
          variant="primary"
          blocked={
            !planId
              ? plansState === 'loading'
                ? 'The plan list is still loading.'
                : plansState === 'unavailable'
                  ? 'This gateway exposes no plan list, and approval requires a plan id.'
                  : 'Pick a plan above before approving.'
              : null
          }
          invalidate={[['platform']]}
        />
      ) : null}
    </li>
  );
}

function isNotFound(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 404;
}
