import type { MapSignalsPayload, 
  AuditEntry,
  AuthMe,
  AuthSession,
  BrowserAuthSession,
  BrowserSessionRow,
  CompetitorRow,
  CredentialMeta,
  CrmEventRow,
  CrmSyncStatus,
  DailyCounter,
  EnrichmentJobRow,
  InviteRow,
  JobAck,
  KalkiErrorBody,
  Lead,
  LeadDetail,
  ListViewRow,
  LoginChallenge,
  LoginTicket,
  MapPayload,
  MemberRow,
  OpsHealth,
  Org,
  OrgBrand,
  OrgRequestRow,
  OrgSettings,
  Page,
  Plan,
  Role,
  SignalRow,
  SignalRule,
  TapRow,
  TotpEnrollment,
} from '../types/api';

/**
 * Always same-origin. The gateway's session cookies are `__Host-` prefixed and `SameSite=Strict`,
 * so a cross-site base URL would authenticate the login response and then drop the cookie on
 * every following request — the failure reads as "it logs me in and then nothing works".
 * app/api/v1/[[...path]]/route.ts forwards to the gateway origin, so the browser never leaves this host.
 */
export const API_BASE = '/api/v1';

/** Paths that must never trigger the refresh-and-retry loop. */
const AUTH_PATHS = new Set([
  '/auth/login',
  '/auth/refresh',
  '/auth/totp/verify',
  '/auth/password-reset',
  '/auth/verify-email',
]);

type Query = Record<string, string | number | boolean | null | undefined>;

// ---------------------------------------------------------------- error taxonomy

export type ErrorKind =
  | 'auth'
  | 'permission'
  | 'not_found'
  | 'conflict'
  | 'rate_limit'
  | 'validation'
  | 'tap'
  | 'readiness'
  | 'upstream'
  | 'transient'
  | 'unknown';

interface TaxonomyEntry {
  kind: ErrorKind;
  plain: string;
  retryable: boolean;
}

/**
 * Code → one readable sentence. §4 fixes the shape, not the vocabulary, so these codes
 * are our reading of it (gap G1). Anything unmapped degrades to `http_<status>` instead
 * of showing a raw snake code to a client.
 */
const TAXONOMY: Record<string, TaxonomyEntry> = {
  validation_error: { kind: 'validation', plain: 'Some fields need attention.', retryable: false },
  unauthenticated: { kind: 'auth', plain: 'Your session ended. Sign in again.', retryable: false },
  invalid_credentials: {
    kind: 'auth',
    plain: 'That email and password combination is not recognised.',
    retryable: false,
  },
  totp_required: { kind: 'auth', plain: 'Enter your six-digit code.', retryable: false },
  totp_invalid: { kind: 'auth', plain: 'That code is not valid right now.', retryable: true },
  recovery_code_invalid: { kind: 'auth', plain: 'That recovery code has already been used.', retryable: false },
  email_unverified: { kind: 'auth', plain: 'Verify your email address to continue.', retryable: false },
  account_locked: { kind: 'rate_limit', plain: 'Too many attempts on this account.', retryable: true },
  rate_limited: { kind: 'rate_limit', plain: 'Too many requests from this device.', retryable: true },
  forbidden: { kind: 'permission', plain: 'Your role does not allow this.', retryable: false },
  capability_denied: { kind: 'permission', plain: 'This action needs a higher seat.', retryable: false },
  not_found: { kind: 'not_found', plain: 'That record is not in your organisation.', retryable: false },
  conflict: { kind: 'conflict', plain: 'This changed while you were editing.', retryable: true },
  idempotency_conflict: { kind: 'conflict', plain: 'That change was already applied.', retryable: false },
  tap_required: { kind: 'tap', plain: 'This action is waiting for an approval.', retryable: false },
  tap_expired: { kind: 'tap', plain: 'That approval window closed. Stage it again.', retryable: false },
  tap_consumed: { kind: 'tap', plain: 'That approval was already used.', retryable: false },
  send_window_closed: { kind: 'readiness', plain: 'The org send window is closed.', retryable: true },
  cap_exhausted: { kind: 'readiness', plain: 'The daily cap for this lane is used up.', retryable: true },
  provisioning: { kind: 'readiness', plain: 'This workspace is still being prepared.', retryable: true },
  upstream_unavailable: { kind: 'upstream', plain: 'The collection lane is not answering.', retryable: true },
  internal: { kind: 'unknown', plain: 'The gateway failed this request.', retryable: true },
};

export class ApiError extends Error {
  readonly code: string;
  readonly status: number;
  readonly requestId: string;
  readonly kind: ErrorKind;
  readonly retryable: boolean;
  readonly retryAfterSeconds: number | null;
  readonly method: string;
  readonly path: string;

  constructor(args: {
    code: string;
    message: string;
    status: number;
    requestId: string;
    method: string;
    path: string;
    retryAfterSeconds?: number | null;
  }) {
    super(args.message);
    this.name = 'ApiError';
    this.code = args.code;
    this.status = args.status;
    this.requestId = args.requestId;
    this.method = args.method;
    this.path = args.path;
    this.retryAfterSeconds = args.retryAfterSeconds ?? null;
    const entry = TAXONOMY[args.code] ?? fallbackEntry(args.status);
    this.kind = entry.kind;
    this.retryable = entry.retryable;
  }

  /** The sentence a client sees. The request id is the join key into audit_log (§4). */
  get plain(): string {
    const base = TAXONOMY[this.code]?.plain ?? this.message;
    if (this.kind === 'rate_limit' && this.retryAfterSeconds) return `${base} Try again in ${this.retryAfterSeconds} s.`;
    return this.requestId ? `${base} (request ${this.requestId})` : base;
  }
}

function fallbackEntry(status: number): TaxonomyEntry {
  if (status === 0) return { kind: 'transient', plain: 'The gateway is not reachable from this device.', retryable: true };
  if (status === 401) return { kind: 'auth', plain: 'Your session ended. Sign in again.', retryable: false };
  if (status === 403) return { kind: 'permission', plain: 'Your role does not allow this.', retryable: false };
  if (status === 404) return { kind: 'not_found', plain: 'That record is not here.', retryable: false };
  if (status === 409) return { kind: 'conflict', plain: 'That change conflicts with the current state.', retryable: false };
  if (status === 422) return { kind: 'validation', plain: 'Some fields need attention.', retryable: false };
  if (status === 429) return { kind: 'rate_limit', plain: 'Too many requests.', retryable: true };
  if (status >= 500) return { kind: 'transient', plain: 'The platform had a problem with that.', retryable: true };
  return { kind: 'unknown', plain: 'The request could not be completed.', retryable: false };
}

// ---------------------------------------------------------------- session plumbing

const CSRF_COOKIE = '__Host-kalki_csrf';
const ACTIVE_ORG_KEY = 'kalki.activeOrg';

let csrfSeed: string | null = null;
let activeOrg: string | null = null;

if (typeof window !== 'undefined') {
  activeOrg = window.localStorage.getItem(ACTIVE_ORG_KEY);
}

function readCookie(name: string): string | null {
  if (typeof document === 'undefined') return null;
  for (const part of document.cookie.split(';')) {
    const [k, ...rest] = part.trim().split('=');
    if (k === name) return decodeURIComponent(rest.join('='));
  }
  return null;
}

/**
 * Double-submit value for X-Kalki-CSRF. §3 marks __Host-kalki_csrf HttpOnly, and an
 * HttpOnly cookie cannot be read by script — so a browser client can only echo it if
 * the gateway also hands the value over (we use `csrf_token` from GET /auth/me).
 * Cookie first, seed second; gap G2 needs the API builder to pick one.
 */
export function csrfToken(): string | null {
  return readCookie(CSRF_COOKIE) ?? csrfSeed;
}

export function seedCsrfToken(token: string | null): void {
  csrfSeed = token;
}

export function getActiveOrg(): string | null {
  return activeOrg;
}

export function setActiveOrg(orgId: string | null): void {
  activeOrg = orgId;
  if (typeof window !== 'undefined') {
    if (orgId) window.localStorage.setItem(ACTIVE_ORG_KEY, orgId);
    else window.localStorage.removeItem(ACTIVE_ORG_KEY);
  }
}

type LostListener = (reason: 'expired' | 'revoked') => void;
const lostListeners = new Set<LostListener>();

export function onSessionLost(fn: LostListener): () => void {
  lostListeners.add(fn);
  return () => lostListeners.delete(fn);
}

function announceLost(reason: 'expired' | 'revoked'): void {
  for (const fn of lostListeners) fn(reason);
}

function newIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) return crypto.randomUUID();
  return `k-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export interface RequestOptions {
  query?: Query;
  body?: unknown;
  signal?: AbortSignal;
  /** Passed in by optimistic callers so a retry cannot double-apply. */
  idempotencyKey?: string;
  accept?: string;
}

function buildUrl(path: string, query?: Query): string {
  const url = `${API_BASE}${path.startsWith('/') ? path : `/${path}`}`;
  if (!query) return url;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === null || value === undefined || value === '') continue;
    params.set(key, String(value));
  }
  const qs = params.toString();
  return qs ? `${url}?${qs}` : url;
}

let refreshInFlight: Promise<boolean> | null = null;

function refreshOnce(): Promise<boolean> {
  if (!refreshInFlight) {
    refreshInFlight = (async () => {
      try {
        const csrf = csrfToken();
        const res = await fetch(buildUrl('/auth/refresh'), {
          method: 'POST',
          credentials: 'include',
          headers: csrf ? { 'X-Kalki-CSRF': csrf, 'Idempotency-Key': newIdempotencyKey() } : undefined,
        });
        return res.ok;
      } catch {
        return false;
      }
    })().finally(() => {
      // Deferred clear so a burst of 401s all joins the same refresh.
      setTimeout(() => {
        refreshInFlight = null;
      }, 0);
    });
  }
  return refreshInFlight;
}

async function send(method: string, path: string, opts: RequestOptions): Promise<Response> {
  const headers: Record<string, string> = { Accept: opts.accept ?? 'application/json' };
  const csrf = csrfToken();
  if (method !== 'GET' && method !== 'HEAD') {
    if (csrf) headers['X-Kalki-CSRF'] = csrf;
    headers['Idempotency-Key'] = opts.idempotencyKey ?? newIdempotencyKey();
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
  }
  if (activeOrg) headers['X-Active-Org'] = activeOrg;

  return fetch(buildUrl(path, opts.query), {
    method,
    headers,
    credentials: 'include',
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    signal: opts.signal,
  });
}

async function toApiError(res: Response, method: string, path: string): Promise<ApiError> {
  let code = `http_${res.status}`;
  let message = res.statusText || 'The gateway rejected this request.';
  try {
    const parsed = (await res.json()) as KalkiErrorBody;
    if (parsed?.error?.code) {
      code = parsed.error.code;
      message = parsed.error.message || message;
    }
  } catch {
    // A non-JSON body comes from Caddy or a proxy timeout, not from the gateway.
  }
  const retryHeader = Number.parseInt(res.headers.get('Retry-After') ?? '', 10);
  return new ApiError({
    code,
    message,
    status: res.status,
    requestId: res.headers.get('X-Request-Id') ?? '',
    method,
    path,
    retryAfterSeconds: Number.isFinite(retryHeader) ? retryHeader : null,
  });
}

/** §4 — 401 refreshes once and replays once; a second 401 ends the session. */
export async function request<T>(method: string, path: string, opts: RequestOptions = {}): Promise<T> {
  let res: Response;
  try {
    res = await send(method, path, opts);
  } catch (err) {
    if ((err as Error)?.name === 'AbortError') throw err;
    throw new ApiError({
      code: 'network_unreachable',
      message: 'The gateway is not reachable from this device.',
      status: 0,
      requestId: '',
      method,
      path,
    });
  }

  if (res.status === 401 && !AUTH_PATHS.has(path) && !opts.signal?.aborted) {
    const refreshed = await refreshOnce();
    if (refreshed) res = await send(method, path, opts);
    if (res.status === 401) announceLost(refreshed ? 'revoked' : 'expired');
  }

  if (res.status === 204) return null as T;
  if (!res.ok) throw await toApiError(res, method, path);
  if (opts.accept === 'text/csv') return (await res.text()) as unknown as T;

  const text = await res.text();
  if (!text) return null as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError({
      code: 'bad_response',
      message: 'The gateway returned something unreadable.',
      status: res.status,
      requestId: res.headers.get('X-Request-Id') ?? '',
      method,
      path,
    });
  }
}

// ---------------------------------------------------------------- endpoint map (§5)

export type LeadSearchQuery = {
  q?: string;
  crm_stage?: string;
  entity_role?: string;
  platform?: string;
  pin_code?: string;
  state?: string;
  min_score?: number;
  enrichment_stage?: number;
  view_id?: string;
  limit?: number;
  cursor?: string;
  sort?: string;
  dir?: 'asc' | 'desc';
}

export const api = {
  auth: {
    login: (body: { email: string; password: string; totp?: string; recovery?: string }) =>
      request<LoginTicket | LoginChallenge>('POST', '/auth/login', {
        body: {
          identifier: body.email,
          password: body.password,
          ...(body.totp ? { totp: body.totp } : {}),
          ...(body.recovery ? { recovery: body.recovery } : {}),
        },
      }),
    totpVerify: (body: { code: string; recovery?: string }) =>
      request<LoginChallenge>('POST', '/auth/totp/verify', { body }),
    totpEnroll: (body: { password: string }) => request<TotpEnrollment>('POST', '/auth/totp/enroll', { body }),
    me: () => request<AuthMe>('GET', '/auth/me'),
    refresh: () => request<AuthSession>('POST', '/auth/refresh', { body: {} }),
    logout: () => request<null>('POST', '/auth/logout', { body: {} }),
    requestAccess: (body: {
      email: string;
      org_name: string;
      display_name: string;
      password: string;
      note?: string;
    }) => request<{ received: boolean; state: string; message: string }>('POST', '/auth/request-access', { body }),
    verifyEmail: (body: { token: string }) =>
      request<{ ok: boolean; message: string }>('POST', '/auth/verify-email', { body }),
    /** Gap G11 — a self-serve status read for /auth/request-access is not in §5. */
    requestStatus: (query: { request_id?: string; email?: string }) =>
      request<{ status: string; decided_at?: string | null; reviewer_note?: string }>('GET', '/auth/request-status', {
        query,
      }),
    passwordReset: (body: { email?: string; token?: string; new_password?: string }) =>
      request<{ status: string; expires_at?: string }>('POST', '/auth/password-reset', { body }),
    sessions: () => request<Page<BrowserAuthSession>>('GET', '/auth/sessions'),
    revokeSession: (jti: string) => request<null>('DELETE', `/auth/sessions/${encodeURIComponent(jti)}`),
  },

  leads: {
    search: (query: LeadSearchQuery, signal?: AbortSignal) =>
      request<Page<Lead>>('GET', '/leads/search', { query, signal }),
    get: (id: string) => request<LeadDetail>('GET', `/leads/${encodeURIComponent(id)}`),
    patch: (id: string, body: Partial<Lead>) =>
      request<Lead>('PATCH', `/leads/${encodeURIComponent(id)}`, { body }),
    bulkStage: (body: { entity_ids: string[]; crm_stage: string }) =>
      request<{ updated: number; entity_ids: string[] }>('POST', '/leads/bulk-stage', { body }),
    markCompetitor: (id: string, body: { reason?: string }) =>
      request<{ entity_id: string; entity_role: 'competitor' }>('POST', `/leads/${encodeURIComponent(id)}/mark-competitor`, { body }),
    exportCsv: (query: LeadSearchQuery) =>
      request<string>('GET', '/leads/export', { query, accept: 'text/csv' }),
    verify: (body: { entity_ids: string[] }) => request<JobAck>('POST', '/leads/verify', { body }),
  },

  enrich: {
    one: (id: string) => request<JobAck>('POST', `/enrich/${encodeURIComponent(id)}`, { body: {} }),
    bulk: (body: { entity_ids: string[] }) => request<JobAck>('POST', '/enrich/bulk', { body }),
    /** Gap G4 — §6 has enrichment_jobs, §5 exposes no read for it. */
    jobs: (query?: { status?: string; limit?: number }) =>
      request<Page<EnrichmentJobRow>>('GET', '/enrich/jobs', { query }),
  },

  signals: {
    list: () => request<Page<SignalRule>>('GET', '/signals'),
    create: (body: { name: string; platform: string; query: string; cadence_minutes: number; enabled: boolean }) =>
      request<SignalRule>('POST', '/signals', { body }),
    remove: (id: string) => request<null>('DELETE', `/signals/${encodeURIComponent(id)}`),
    pollNow: (body: { rule_ids?: string[] }) => request<JobAck>('POST', '/signals/poll-now', { body }),
    /**
     * Gap G12 — §5 gives `/signals` only as the rule CRUD set, so the collected signal rows
     * (`osint_signals`, §6) have no read path. The signals feed falls back to SSE `new_consumer`
     * plus stream-less rule counters until the API builder names this route.
     */
    feed: (query?: { hours?: number; limit?: number }) => request<Page<SignalRow>>('GET', '/signals/feed', { query }),
  },

  competitors: {
    list: () => request<Page<CompetitorRow>>('GET', '/competitors'),
    add: (body: { name: string; domain?: string; platform: string; reason: string }) =>
      request<{ watch_id: string }>('POST', '/competitors', { body }),
    remove: (id: string) => request<null>('DELETE', `/competitors/${encodeURIComponent(id)}`),
  },

  lists: {
    list: () => request<Page<ListViewRow>>('GET', '/lists'),
    create: (body: { name: string; entity_ids?: string[]; filters?: Record<string, unknown> }) =>
      request<ListViewRow>('POST', '/lists', { body }),
  },

  views: {
    list: () => request<Page<ListViewRow>>('GET', '/views'),
    create: (body: { name: string; columns: string[]; filters?: Record<string, unknown> }) =>
      request<ListViewRow>('POST', '/views', { body }),
  },

  sessions: {
    /**
     * Gap G13 — §5 lists three POSTs under /sessions and no read, but the sessions screen must
     * enumerate `browser_sessions` (§6). The console treats a 404 here as "read not built yet".
     */
    list: () => request<Page<BrowserSessionRow>>('GET', '/sessions'),
    verify: (body: { session_id: string }) => request<{ state: string }>('POST', '/sessions/verify', { body }),
    novncStart: (body: { session_id: string }) =>
      request<{ url: string; expires_at: string }>('POST', '/sessions/novnc-start', { body }),
    pause: (id: string) =>
      request<{ state: 'paused' }>('POST', `/sessions/${encodeURIComponent(id)}/pause`, { body: {} }),
  },

  crm: {
    sync: (body?: { entity_ids?: string[] }) => request<JobAck>('POST', '/crm/sync', { body: body ?? {} }),
    reconcile: () => request<JobAck>('POST', '/crm/reconcile', { body: {} }),
    webhookTest: (body: { event: string; entity_id?: string }) =>
      request<{ delivered: boolean; status: number }>('POST', '/webhooks/espocrm', { body }),
    /** Gap G5 — the screen needs a read; §5 lists three POSTs and no GET. */
    status: () => request<CrmSyncStatus>('GET', '/crm/status'),
    /**
     * Gap G14 — the mirror ledger (`crm_mirror`, §6) has no §5 read. `events` inside /crm/status is
     * the fallback the screen uses first, so this call only runs when the status payload omits them.
     */
    events: (query?: { limit?: number; state?: string }) => request<Page<CrmEventRow>>('GET', '/crm/events', { query }),
  },

  taps: {
    list: () => request<Page<TapRow>>('GET', '/taps'),
    /** §8.1 documents the stage step; §5 lists only the two consume routes. */
    stage: (body: { action: string; path: string; body: Record<string, unknown> }) =>
      request<{ tap_id: string; expires_at: string; body_sha256: string }>('POST', '/taps', { body }),
    approve: (id: string) =>
      request<{ tap_id: string; executed: boolean }>('POST', `/taps/${encodeURIComponent(id)}/approve`, { body: {} }),
    reject: (id: string) =>
      request<{ tap_id: string; status: 'rejected' }>('POST', `/taps/${encodeURIComponent(id)}/reject`, { body: {} }),
  },

  org: {
    settings: () => request<OrgSettings>('GET', '/org/settings'),
    saveSettings: (body: OrgSettings) => request<OrgSettings>('PUT', '/org/settings', { body }),
    brand: () => request<OrgBrand>('GET', '/org/brand'),
    saveBrand: (body: OrgBrand) => request<OrgBrand>('PUT', '/org/brand', { body }),
    credentials: () => request<{ items: CredentialMeta[] }>('GET', '/org/credentials'),
    saveCredential: (body: { provider: string; value: string }) =>
      request<{ provider: string; set: boolean }>('POST', '/org/credentials', { body }),
    deleteCredential: (provider: string) =>
      request<null>('DELETE', '/org/credentials', { body: { provider } }),
    members: () => request<Page<MemberRow>>('GET', '/org/members'),
    invite: (body: { email: string; role: Role }) => request<{ invite_id: string }>('POST', '/org/invites', { body }),
    invites: () => request<Page<InviteRow>>('GET', '/org/invites'),
  },

  platform: {
    orgs: () => request<Page<Org>>('GET', '/orgs'),
    approveOrg: (id: string, body?: { plan_id?: string }) =>
      request<Org>('POST', `/orgs/${encodeURIComponent(id)}/approve`, { body: body ?? {} }),
    suspendOrg: (id: string, body?: { reason?: string }) =>
      request<Org>('POST', `/orgs/${encodeURIComponent(id)}/suspend`, { body: body ?? {} }),
    impersonate: (id: string, body?: { role?: 'founder' | 'operator' | 'viewer'; reason?: string }) =>
      request<{ child_session_jti?: string; redirect_to?: string }>(
        'POST',
        `/orgs/${encodeURIComponent(id)}/impersonate`,
        { body: body ?? {} },
      ),
    abandonImpersonation: (id: string) =>
      request<null>('POST', `/orgs/${encodeURIComponent(id)}/abandon-impersonation`, { body: {} }),
    /** Gap G3 — §6 has org_requests, §5 has no read for pending requests. */
    requests: () => request<Page<OrgRequestRow>>('GET', '/orgs/requests'),
    /** Gap G6 — §6 has plans, §5 has no plan read. */
    plans: () => request<Page<Plan>>('GET', '/plans'),
    /** Gap G7 — audit reader for two required screens; §6 has audit_log, §5 has no GET. */
    audit: (query?: { org_id?: string; action?: string; limit?: number }) =>
      request<Page<AuditEntry>>('GET', '/audit', { query }),
  },

  map: {
    india: (query?: { window_minutes?: number }) => request<MapPayload>('GET', '/map/india', { query }),
    signals: (query?: {
      platform?: string;
      signal_type?: 'comment' | 'review' | 'hiring';
      hours?: number;
      min_score?: number;
      pin_code?: string;
      limit?: number;
      strict_both?: boolean;
    }) => request<MapSignalsPayload>('GET', '/map/signals', { query }),
  },

  ops: {
    health: () => request<OpsHealth>('GET', '/ops/health'),
    canaryProbe: () => request<JobAck>('POST', '/ops/canary-probe', { body: {} }),
    splinkRun: () => request<JobAck>('POST', '/ops/splink-run', { body: {} }),
    /** Gap G8 — the overview funnel reads daily_counters (§6) with no §5 path. */
    counters: (query?: { days?: number }) => request<{ items: DailyCounter[] }>('GET', '/ops/counters', { query }),
  },

  streamUrl: () => `${API_BASE}/stream`,
};

export type ApiClient = typeof api;
