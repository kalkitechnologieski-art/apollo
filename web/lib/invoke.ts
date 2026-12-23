import { api } from './api';
import { matrixById, resolvePath } from './actions';

export interface InvokeArgs {
  params?: Record<string, string | undefined>;
  body?: Record<string, unknown>;
  query?: Record<string, string | number | boolean | undefined>;
}

type Invoker = (args: InvokeArgs) => Promise<unknown>;

/**
 * One invoker per control id. The path/verb the browser actually sends is read from
 * BUTTON_MATRIX via resolvePath, and tests/button-matrix.test.tsx asserts the wire call
 * against the same table — so a label cannot point at a different endpoint than it claims.
 */
const INVOKERS: Record<string, Invoker> = {
  'auth.signin': ({ body }) => api.auth.login(body as { email: string; password: string }),
  'auth.totp': ({ body }) =>
    api.auth.totpVerify({
      code: String(body?.code ?? ''),
      ...(body?.recovery ? { recovery: String(body.recovery) } : {}),
    }),
  'auth.enrollMfa': ({ body }) => api.auth.totpEnroll({ password: String(body?.password ?? '') }),
  'auth.signout': () => api.auth.logout(),
  'auth.requestAccess': ({ body }) =>
    api.auth.requestAccess(
      body as { email: string; org_name: string; display_name: string; password: string; note?: string },
    ),
  // The gateway has no resend endpoint: requesting access again re-sends the verification mail.
  'auth.confirmEmail': ({ body }) => api.auth.verifyEmail({ token: String(body?.token ?? '') }),
  'auth.savePassword': ({ body }) =>
    api.auth.passwordReset(body as { token?: string; new_password?: string }),
  'auth.requestStatus': ({ query }) => api.auth.requestStatus(query as { request_id?: string; email?: string }),
  'auth.sendReset': ({ body }) => api.auth.passwordReset(body as { email?: string; token?: string; new_password?: string }),
  'auth.sessionsRefresh': () => api.auth.sessions(),
  'auth.revokeSession': ({ params }) => api.auth.revokeSession(param(params, 'jti')),

  'leads.search': ({ query }) => api.leads.search(query as Parameters<typeof api.leads.search>[0]),
  'leads.open': ({ params }) => api.leads.get(param(params, 'id')),
  'leads.save': ({ params, body }) => api.leads.patch(param(params, 'id'), body as never),
  'leads.bulkStage': ({ body }) =>
    api.leads.bulkStage({ entity_ids: (body?.entity_ids as string[]) ?? [], crm_stage: String(body?.crm_stage ?? '') }),
  'leads.markCompetitor': ({ params, body }) =>
    api.leads.markCompetitor(param(params, 'id'), { reason: body?.reason as string | undefined }),
  'leads.export': ({ query }) => api.leads.exportCsv(query as Parameters<typeof api.leads.exportCsv>[0]),
  'leads.verify': ({ body }) => api.leads.verify({ entity_ids: (body?.entity_ids as string[]) ?? [] }),
  'enrich.one': ({ params }) => api.enrich.one(param(params, 'id')),
  'enrich.bulk': ({ body }) => api.enrich.bulk({ entity_ids: (body?.entity_ids as string[]) ?? [] }),

  'signals.reload': () => api.signals.list(),
  'signals.save': ({ body }) => api.signals.create(body as never),
  'signals.delete': ({ params }) => api.signals.remove(param(params, 'id')),
  'signals.pollNow': ({ body }) => api.signals.pollNow({ rule_ids: body?.rule_ids as string[] | undefined }),

  'map.refresh': ({ query }) => api.map.india(query as { window_minutes?: number }),

  'competitors.reload': () => api.competitors.list(),
  'competitors.add': ({ body }) => api.competitors.add(body as never),
  // DELETE answers 204 with no body; resolving a marker is what lets the caller tell a
  // completed removal from a failed one (both would otherwise be `null`).
  'competitors.remove': async ({ params }) => {
    await api.competitors.remove(param(params, 'id'));
    return { removed: true } as const;
  },

  'lists.save': ({ body }) => api.lists.create(body as never),
  'views.save': ({ body }) => api.views.create(body as never),

  'sessions.verify': ({ body }) => api.sessions.verify({ session_id: String(body?.session_id ?? '') }),
  'sessions.novnc': ({ body }) => api.sessions.novncStart({ session_id: String(body?.session_id ?? '') }),
  'sessions.pause': ({ params }) => api.sessions.pause(param(params, 'id')),

  'crm.sync': ({ body }) => api.crm.sync(body as { entity_ids?: string[] } | undefined),
  'crm.reconcile': () => api.crm.reconcile(),
  'crm.webhookTest': ({ body }) => api.crm.webhookTest(body as { event: string; entity_id?: string }),

  'taps.reload': () => api.taps.list(),
  'taps.stage': ({ body }) => api.taps.stage(body as { action: string; path: string; body: Record<string, unknown> }),
  'taps.approve': ({ params }) => api.taps.approve(param(params, 'id')),
  'taps.reject': ({ params }) => api.taps.reject(param(params, 'id')),

  'org.saveSettings': ({ body }) => api.org.saveSettings(body as never),
  'org.saveBrand': ({ body }) => api.org.saveBrand(body as never),
  'org.saveCredential': ({ body }) => api.org.saveCredential(body as { provider: string; value: string }),
  'org.deleteCredential': ({ body }) => api.org.deleteCredential(String(body?.provider ?? '')),
  'org.invite': ({ body }) => api.org.invite(body as { email: string; role: never }),
  'org.membersRefresh': () => api.org.members(),

  'platform.reloadOrgs': () => api.platform.orgs(),
  'platform.approveRequest': ({ params, body }) =>
    api.platform.approveOrg(param(params, 'id'), body as { plan_id?: string } | undefined),
  'platform.suspendOrg': ({ params, body }) =>
    api.platform.suspendOrg(param(params, 'id'), body as { reason?: string } | undefined),
  'platform.impersonate': ({ params, body }) =>
    api.platform.impersonate(param(params, 'id'), body as { role?: 'founder' | 'operator' | 'viewer'; reason?: string } | undefined),
  'platform.exitImpersonation': ({ params }) => api.platform.abandonImpersonation(param(params, 'id')),

  'ops.health': () => api.ops.health(),
  'ops.canary': () => api.ops.canaryProbe(),
  'ops.splink': () => api.ops.splinkRun(),
};

function param(params: InvokeArgs['params'], name: string): string {
  const value = params?.[name];
  if (!value) throw new Error(`${name} is required for this action`);
  return value;
}

export function invokeAction(id: string, args: InvokeArgs = {}): Promise<unknown> {
  const spec = matrixById.get(id);
  const invoker = INVOKERS[id];
  if (!spec || !invoker) throw new Error(`No endpoint wired for control ${id}`);
  // Touches the template so an unresolvable path fails here, not inside a fetch.
  resolvePath(spec.path, args.params);
  return invoker(args);
}

/** The wire target for a control — used by the parity gate and by nothing at runtime. */
export function actionTarget(id: string, params: InvokeArgs['params'] = {}): { method: string; path: string } {
  const spec = matrixById.get(id);
  if (!spec) throw new Error(`Unknown control ${id}`);
  return { method: spec.verb, path: resolvePath(spec.path, params) };
}
