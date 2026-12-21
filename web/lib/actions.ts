import type { Capability } from './permissions';

export type Verb = 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';

/**
 * The blueprint's button matrix, as data. One row per named control; the control renders from
 * here and tests/button-matrix.test.tsx asserts this table against a hand-written expectation,
 * so UI and API cannot drift silently.
 *
 * `path` is a template: `:id` style segments are filled from params at click time.
 * `optimistic` names the local patch applied before the response lands — every one of them is
 * rolled back verbatim if the request fails.
 */
export interface ButtonSpec {
  id: string;
  label: string;
  verb: Verb;
  path: string;
  group:
    | 'auth'
    | 'leads'
    | 'signals'
    | 'map'
    | 'competitors'
    | 'lists'
    | 'sessions'
    | 'crm'
    | 'taps'
    | 'org'
    | 'platform'
    | 'ops';
  capability: Capability;
  optimistic: 'none' | 'row-patch' | 'row-remove' | 'row-append' | 'count-bump' | 'clear-selection';
  /** Endpoint answers 202 + job_id; the toast settles on the SSE job_update. */
  async?: boolean;
  /** Requires a stated-consequence dialog before the request goes out. */
  confirm?: string;
  params?: string[];
  success: string;
  stage: string;
}

const s = (spec: ButtonSpec) => spec;

export const BUTTON_MATRIX: ButtonSpec[] = [
  // ---------------------------------------------------------------- sign-in and identity
  s({
    id: 'auth.signin',
    label: 'Sign in',
    verb: 'POST',
    path: '/auth/login',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Signed in.',
    stage: 'Sign in',
  }),
  s({
    id: 'auth.totp',
    label: 'Verify code',
    verb: 'POST',
    path: '/auth/totp/verify',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Two-step check passed.',
    stage: 'Sign in',
  }),
  s({
    id: 'auth.enrollMfa',
    label: 'Turn on two-step',
    verb: 'POST',
    path: '/auth/totp/enroll',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Two-step is on. Save your recovery codes now — they are shown once.',
    stage: 'Security',
  }),
  s({
    id: 'auth.signout',
    label: 'Sign out',
    verb: 'POST',
    path: '/auth/logout',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Signed out.',
    stage: 'Header',
  }),
  s({
    id: 'auth.requestAccess',
    label: 'Send access request',
    verb: 'POST',
    path: '/auth/request-access',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Request sent. A KALKI administrator approves requests.',
    stage: 'Request access',
  }),
  s({
    id: 'auth.resendVerify',
    label: 'Resend verification email',
    verb: 'POST',
    path: '/auth/verify-email',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'If that address is waiting for verification, a new link is on its way.',
    stage: 'Verify email',
  }),
  s({
    id: 'auth.confirmEmail',
    label: 'Confirm email address',
    verb: 'POST',
    path: '/auth/verify-email',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Address confirmed.',
    stage: 'Verify email',
  }),
  s({
    id: 'auth.savePassword',
    label: 'Save new password',
    verb: 'POST',
    path: '/auth/password-reset',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Password changed. Every other session was signed out.',
    stage: 'Reset password',
  }),
  s({
    id: 'auth.requestStatus',
    label: 'Refresh request status',
    verb: 'GET',
    path: '/auth/request-status',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Status is current.',
    stage: 'Request access',
  }),
  s({
    id: 'auth.sendReset',
    label: 'Send reset link',
    verb: 'POST',
    path: '/auth/password-reset',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'If that address has an account, a reset link is on its way.',
    stage: 'Reset password',
  }),
  s({
    id: 'auth.sessionsRefresh',
    label: 'Refresh session list',
    verb: 'GET',
    path: '/auth/sessions',
    group: 'auth',
    capability: 'session.read',
    optimistic: 'none',
    success: 'Session list is current.',
    stage: 'Security',
  }),
  s({
    id: 'auth.revokeSession',
    label: 'Revoke this session',
    verb: 'DELETE',
    path: '/auth/sessions/:jti',
    group: 'auth',
    capability: 'session.revoke',
    optimistic: 'row-remove',
    params: ['jti'],
    confirm: 'That device is signed out immediately and must sign in again.',
    success: 'Session revoked.',
    stage: 'Security',
  }),

  // ---------------------------------------------------------------- leads
  s({
    id: 'leads.search',
    label: 'Search leads',
    verb: 'GET',
    path: '/leads/search',
    group: 'leads',
    capability: 'lead.read',
    optimistic: 'none',
    success: 'Results updated.',
    stage: 'Leads',
  }),
  s({
    id: 'leads.open',
    label: 'Open lead',
    verb: 'GET',
    path: '/leads/:id',
    group: 'leads',
    capability: 'lead.read',
    optimistic: 'none',
    success: 'Lead opened.',
    params: ['id'],
    stage: 'Leads',
  }),
  s({
    id: 'leads.save',
    label: 'Save lead changes',
    verb: 'PATCH',
    path: '/leads/:id',
    group: 'leads',
    capability: 'lead.write',
    optimistic: 'row-patch',
    params: ['id'],
    success: 'Lead saved.',
    stage: 'Lead drawer',
  }),
  s({
    id: 'leads.bulkStage',
    label: 'Update stage for selected',
    verb: 'POST',
    path: '/leads/bulk-stage',
    group: 'leads',
    capability: 'lead.write',
    optimistic: 'row-patch',
    success: 'Stage updated for the selected leads.',
    stage: 'Leads',
  }),
  s({
    id: 'leads.markCompetitor',
    label: 'Mark as competitor',
    verb: 'POST',
    path: '/leads/:id/mark-competitor',
    group: 'leads',
    capability: 'competitor.write',
    optimistic: 'row-remove',
    params: ['id'],
    confirm: 'This lead leaves your pipeline and joins the watchlist. It is not deleted.',
    success: 'Moved to the competitor watchlist.',
    stage: 'Lead drawer',
  }),
  s({
    id: 'leads.export',
    label: 'Download CSV',
    verb: 'GET',
    path: '/leads/export',
    group: 'leads',
    capability: 'lead.export',
    optimistic: 'none',
    success: 'Export ready.',
    stage: 'Leads',
  }),
  s({
    id: 'leads.verify',
    label: 'Verify selected numbers',
    verb: 'POST',
    path: '/leads/verify',
    group: 'leads',
    capability: 'lead.verify',
    optimistic: 'none',
    async: true,
    success: 'Verification queued.',
    stage: 'Leads',
  }),
  s({
    id: 'enrich.one',
    label: 'Enrich this lead',
    verb: 'POST',
    path: '/enrich/:id',
    group: 'leads',
    capability: 'enrich.run',
    optimistic: 'count-bump',
    async: true,
    params: ['id'],
    success: 'Enrichment queued for this lead.',
    stage: 'Lead drawer',
  }),
  s({
    id: 'enrich.bulk',
    label: 'Enrich selected leads',
    verb: 'POST',
    path: '/enrich/bulk',
    group: 'leads',
    capability: 'enrich.run',
    optimistic: 'count-bump',
    async: true,
    success: 'Enrichment queued for the selected leads.',
    stage: 'Leads',
  }),

  // ---------------------------------------------------------------- signals
  s({
    id: 'signals.reload',
    label: 'Reload rules',
    verb: 'GET',
    path: '/signals',
    group: 'signals',
    capability: 'signal.read',
    optimistic: 'none',
    success: 'Rules are current.',
    stage: 'Signals',
  }),
  s({
    id: 'signals.save',
    label: 'Save rule',
    verb: 'POST',
    path: '/signals',
    group: 'signals',
    capability: 'signal.write',
    optimistic: 'row-append',
    success: 'Rule saved.',
    stage: 'Signal editor',
  }),
  s({
    id: 'signals.delete',
    label: 'Delete rule',
    verb: 'DELETE',
    path: '/signals/:id',
    group: 'signals',
    capability: 'signal.write',
    optimistic: 'row-remove',
    params: ['id'],
    confirm: 'Collecting for this rule stops now. Signals already found stay in the workspace.',
    success: 'Rule deleted.',
    stage: 'Signals',
  }),
  s({
    id: 'signals.pollNow',
    label: 'Poll now',
    verb: 'POST',
    path: '/signals/poll-now',
    group: 'signals',
    capability: 'signal.poll',
    optimistic: 'none',
    async: true,
    success: 'Collection job started.',
    stage: 'Signals',
  }),

  // ---------------------------------------------------------------- map
  s({
    id: 'map.refresh',
    label: 'Refresh radar',
    verb: 'GET',
    path: '/map/india',
    group: 'map',
    capability: 'map.read',
    optimistic: 'none',
    success: 'Radar counts refreshed.',
    stage: 'India radar',
  }),

  // ---------------------------------------------------------------- competitors
  s({
    id: 'competitors.reload',
    label: 'Reload watchlist',
    verb: 'GET',
    path: '/competitors',
    group: 'competitors',
    capability: 'lead.read',
    optimistic: 'none',
    success: 'Watchlist is current.',
    stage: 'Competitors',
  }),
  s({
    id: 'competitors.add',
    label: 'Add to watchlist',
    verb: 'POST',
    path: '/competitors',
    group: 'competitors',
    capability: 'competitor.write',
    optimistic: 'row-append',
    success: 'Added to the watchlist.',
    stage: 'Competitors',
  }),
  s({
    id: 'competitors.remove',
    label: 'Remove from watchlist',
    verb: 'DELETE',
    path: '/competitors/:id',
    group: 'competitors',
    capability: 'competitor.write',
    optimistic: 'row-remove',
    params: ['id'],
    success: 'Removed from the watchlist.',
    stage: 'Competitors',
  }),

  // ---------------------------------------------------------------- lists and views
  s({
    id: 'lists.save',
    label: 'Save list',
    verb: 'POST',
    path: '/lists',
    group: 'lists',
    capability: 'list.write',
    optimistic: 'row-append',
    success: 'List saved with the current selection.',
    stage: 'Lists',
  }),
  s({
    id: 'views.save',
    label: 'Save view',
    verb: 'POST',
    path: '/views',
    group: 'lists',
    capability: 'list.write',
    optimistic: 'row-append',
    success: 'View saved. Columns and filters travel with it.',
    stage: 'Lists',
  }),

  // ---------------------------------------------------------------- collection sessions
  s({
    id: 'sessions.verify',
    label: 'Re-verify session',
    verb: 'POST',
    path: '/sessions/verify',
    group: 'sessions',
    capability: 'browser.control',
    optimistic: 'row-patch',
    success: 'Verification requested from the collector.',
    stage: 'Sessions',
  }),
  s({
    id: 'sessions.novnc',
    label: 'Open live screen',
    verb: 'POST',
    path: '/sessions/novnc-start',
    group: 'sessions',
    capability: 'browser.control',
    optimistic: 'none',
    success: 'Live screen ready.',
    stage: 'Sessions',
  }),
  s({
    id: 'sessions.pause',
    label: 'Pause session',
    verb: 'POST',
    path: '/sessions/:id/pause',
    group: 'sessions',
    capability: 'browser.control',
    optimistic: 'row-patch',
    params: ['id'],
    success: 'Session paused. Nothing new is collected until you resume it.',
    stage: 'Sessions',
  }),

  // ---------------------------------------------------------------- CRM
  s({
    id: 'crm.sync',
    label: 'Sync now',
    verb: 'POST',
    path: '/crm/sync',
    group: 'crm',
    capability: 'crm.sync',
    optimistic: 'none',
    async: true,
    success: 'Sync job started.',
    stage: 'CRM sync',
  }),
  s({
    id: 'crm.reconcile',
    label: 'Run reconciliation',
    verb: 'POST',
    path: '/crm/reconcile',
    group: 'crm',
    capability: 'crm.sync',
    optimistic: 'none',
    async: true,
    success: 'Reconciliation started.',
    stage: 'CRM sync',
  }),
  s({
    id: 'crm.webhookTest',
    label: 'Deliver a test event',
    verb: 'POST',
    path: '/webhooks/espocrm',
    group: 'crm',
    capability: 'crm.sync',
    optimistic: 'none',
    success: 'Test event delivered to the webhook receiver.',
    stage: 'CRM sync',
  }),

  // ---------------------------------------------------------------- Tap Law
  s({
    id: 'taps.reload',
    label: 'Reload staged actions',
    verb: 'GET',
    path: '/taps',
    group: 'taps',
    capability: 'tap.read',
    optimistic: 'none',
    success: 'Staged actions are current.',
    stage: 'Approvals',
  }),
  s({
    id: 'taps.stage',
    label: 'Stage this send for approval',
    verb: 'POST',
    path: '/taps',
    group: 'taps',
    capability: 'tap.stage',
    optimistic: 'none',
    success: 'Staged. Nothing is sent until you approve it here.',
    stage: 'Lead drawer',
  }),
  s({
    id: 'taps.approve',
    label: 'Approve and send',
    verb: 'POST',
    path: '/taps/:id/approve',
    group: 'taps',
    capability: 'tap.approve',
    optimistic: 'row-remove',
    params: ['id'],
    confirm:
      'This executes the action now: the exact body below leaves the platform. The approval is single-use and bound to this body hash.',
    success: 'Sent. The receipt is in the audit trail.',
    stage: 'Approvals',
  }),
  s({
    id: 'taps.reject',
    label: 'Reject this action',
    verb: 'POST',
    path: '/taps/:id/reject',
    group: 'taps',
    capability: 'tap.approve',
    optimistic: 'row-remove',
    params: ['id'],
    success: 'Rejected. Nothing was sent.',
    stage: 'Approvals',
  }),

  // ---------------------------------------------------------------- organisation
  s({
    id: 'org.saveSettings',
    label: 'Save window',
    verb: 'PUT',
    path: '/org/settings',
    group: 'org',
    capability: 'org.settings.write',
    optimistic: 'none',
    success: 'Caps and send window saved.',
    stage: 'Settings',
  }),
  s({
    id: 'org.saveBrand',
    label: 'Save brand',
    verb: 'PUT',
    path: '/org/brand',
    group: 'org',
    capability: 'org.brand.write',
    optimistic: 'row-patch',
    success: 'Brand saved. The console picks it up on the next load.',
    stage: 'Brand',
  }),
  s({
    id: 'org.saveCredential',
    label: 'Save credential',
    verb: 'POST',
    path: '/org/credentials',
    group: 'org',
    capability: 'org.credential.write',
    optimistic: 'row-patch',
    success: 'Credential stored encrypted. The value is not shown again.',
    stage: 'Credentials',
  }),
  s({
    id: 'org.deleteCredential',
    label: 'Remove credential',
    verb: 'DELETE',
    path: '/org/credentials',
    group: 'org',
    capability: 'org.credential.write',
    optimistic: 'row-patch',
    confirm: 'Collection through this credential stops until it is set again.',
    success: 'Credential removed.',
    stage: 'Credentials',
  }),
  s({
    id: 'org.invite',
    label: 'Send invite',
    verb: 'POST',
    path: '/org/invites',
    group: 'org',
    capability: 'org.member.write',
    optimistic: 'row-append',
    success: 'Invite sent.',
    stage: 'Members',
  }),
  s({
    id: 'org.membersRefresh',
    label: 'Refresh members',
    verb: 'GET',
    path: '/org/members',
    group: 'org',
    capability: 'org.read',
    optimistic: 'none',
    success: 'Members are current.',
    stage: 'Members',
  }),

  // ---------------------------------------------------------------- platform admin
  s({
    id: 'platform.reloadOrgs',
    label: 'Refresh tenants',
    verb: 'GET',
    path: '/orgs',
    group: 'platform',
    capability: 'platform.admin',
    optimistic: 'none',
    success: 'Tenant list is current.',
    stage: 'Tenants',
  }),
  s({
    id: 'platform.approveRequest',
    label: 'Approve request',
    verb: 'POST',
    path: '/orgs/:id/approve',
    group: 'platform',
    capability: 'platform.admin',
    optimistic: 'row-patch',
    params: ['id'],
    confirm: 'This provisions a tenant schema and a MariaDB user for the organisation, then activates it.',
    success: 'Organisation approved and provisioning started.',
    stage: 'Requests',
  }),
  s({
    id: 'platform.suspendOrg',
    label: 'Suspend organisation',
    verb: 'POST',
    path: '/orgs/:id/suspend',
    group: 'platform',
    capability: 'platform.admin',
    optimistic: 'row-patch',
    params: ['id'],
    confirm: 'Members of this organisation lose access immediately. Data is kept.',
    success: 'Organisation suspended.',
    stage: 'Tenants',
  }),
  s({
    id: 'platform.impersonate',
    label: 'View as this client',
    verb: 'POST',
    path: '/orgs/:id/impersonate',
    group: 'platform',
    capability: 'platform.admin',
    optimistic: 'none',
    params: ['id'],
    success: 'Client view open. The banner stays until you exit.',
    stage: 'Tenants',
  }),
  s({
    id: 'platform.exitImpersonation',
    label: 'Exit client view',
    verb: 'POST',
    path: '/orgs/:id/abandon-impersonation',
    group: 'platform',
    capability: 'platform.admin',
    optimistic: 'none',
    params: ['id'],
    success: 'Back in the platform console.',
    stage: 'Banner',
  }),

  // ---------------------------------------------------------------- ops
  s({
    id: 'ops.health',
    label: 'Check platform health',
    verb: 'GET',
    path: '/ops/health',
    group: 'ops',
    capability: 'ops.read',
    optimistic: 'none',
    success: 'Health checked.',
    stage: 'Overview',
  }),
  s({
    id: 'ops.canary',
    label: 'Run canary probe',
    verb: 'POST',
    path: '/ops/canary-probe',
    group: 'ops',
    capability: 'ops.control',
    optimistic: 'none',
    async: true,
    success: 'Canary probe queued.',
    stage: 'Overview',
  }),
  s({
    id: 'ops.splink',
    label: 'Run dedupe pass',
    verb: 'POST',
    path: '/ops/splink-run',
    group: 'ops',
    capability: 'ops.control',
    optimistic: 'none',
    async: true,
    success: 'Dedupe pass queued.',
    stage: 'Signals',
  }),
];

export function resolvePath(template: string, params: Record<string, string | undefined> = {}): string {
  return template.replace(/:([A-Za-z_]+)/g, (_m, name: string) => {
    const value = params[name];
    if (value === undefined || value === '') {
      throw new Error(`Control path is missing its ${name} — the row was not selected.`);
    }
    return encodeURIComponent(value);
  });
}

export const matrixById = new Map(BUTTON_MATRIX.map((spec) => [spec.id, spec]));

export function specById(id: string): ButtonSpec {
  const spec = matrixById.get(id);
  if (!spec) throw new Error(`Unknown control ${id}`);
  return spec;
}

export const WRITE_CONTROLS = BUTTON_MATRIX.filter((spec) => spec.verb !== 'GET');
