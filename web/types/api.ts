import type { SourceTier } from '../lib/tokens';

/**
 * Hand-mirrored from CONTRACT.md §4–§6. Nothing here is invented: field names follow
 * the column inventory in §6, verbs and paths follow §5. Where the contract is silent
 * on a response field the type marks it optional and the gap is listed in the build report.
 */

// ---------------------------------------------------------------- envelopes

export interface KalkiErrorBody {
  error: {
    code: string;
    message: string;
    request_id: string;
  };
}

/** §4 — every async op answers 202 with a job id. */
export interface JobAck {
  job_id: string;
  status: 'queued' | 'running';
  eta_seconds?: number;
}

export interface Page<T> {
  items: T[];
  next_cursor?: string | null;
  total?: number | null;
}

export type Role = 'platform_admin' | 'founder' | 'operator' | 'viewer';

export type OrgStatus = 'pending' | 'active' | 'suspended';

// ---------------------------------------------------------------- identity

export interface AuthMe {
  user_id: string;
  email: string;
  display_name: string;
  /** Control-plane role. `platform_admin` is a role in kalki_control, not a bypass. */
  role: Role | null;
  /** The control-plane role as the gateway reports it; `role` above is the tenant role. */
  control_role?: Role | null;
  org8: string | null;
  active_org_id: string | null;
  email_verified: boolean;
  mfa_enrolled: boolean;
  memberships: Membership[];
  impersonation?: Impersonation | null;
  /**
   * Double-submit token. CONTRACT §3 marks all three cookies HttpOnly, which the
   * browser cannot read — so the client needs it echoed here. Confirm with the API.
   */
  csrf_token?: string | null;
}

export interface Impersonation {
  org_id: string;
  org_name: string;
  started_at: string;
  /** Role the child session carries inside the tenant. Confirm with the API. */
  role?: Role;
  request_id?: string;
}

export interface Membership {
  org_id: string;
  org_name: string;
  org8: string;
  role: Exclude<Role, 'platform_admin'> | 'platform_admin';
  status: 'active' | 'invited' | 'revoked';
}

export interface LoginChallenge {
  /** The API must not reveal whether an email exists, so both failures collapse here. */
  state: 'totp_required' | 'mfa_enrollment_required' | 'email_verify_required' | 'authenticated';
  session?: AuthSession | null;
  expires_at?: string;
}

export interface AuthSession {
  access_token_expiry: string;
  refresh_expires: string;
}

export interface LoginTicket {
  challenge_token: string;
}

export interface BrowserAuthSession {
  jti: string;
  user_id?: string;
  email?: string;
  ip: string;
  user_agent: string;
  created_at: string;
  last_seen_at: string;
  expires_at: string;
  current: boolean;
  mfa_used: boolean;
  city?: string | null;
}

/** POST /auth/totp/enroll (201) - the otpauth URI arrives as text; the gateway renders no QR image. */
export interface TotpEnrollment {
  secret: string;
  otpauth: string;
  recovery_codes: string[];
  /** Accepted code steps either side of now (1 = the current and adjacent 30 s windows). */
  window: number;
  algorithm: string;
  digits: number;
  period: number;
  /** Gateway sentence: the codes are shown once and enrolment completes after a verify. */
  note: string;
}

export interface OrgRequestResult {
  request_id: string;
  status: 'pending' | 'active' | 'suspended';
  reviewer_note?: string;
}

// ---------------------------------------------------------------- tenants

export interface Org {
  org_id: string;
  org8: string;
  name: string;
  status: OrgStatus;
  plan_id: string;
  plan_name?: string;
  created_at: string;
  seats_used?: number;
  seats_limit?: number;
  leads_total?: number;
}

export interface OrgRequestRow {
  request_id: string;
  org_id?: string | null;
  org_name: string;
  domain: string;
  requester_email: string;
  requester_name: string;
  note?: string;
  status: 'pending' | 'approved' | 'suspended' | 'rejected';
  created_at: string;
  decided_at?: string | null;
  decided_by?: string | null;
}

export interface Plan {
  plan_id: string;
  name: string;
  seats: number;
  daily_cold_email_cap: number;
  daily_whatsapp_cap: number;
  retention_days: number;
  price_paise?: number;
}

export interface OrgSettings {
  org_id: string;
  timezone: string;
  send_window_start: string;
  send_window_end: string;
  cold_email_cap_per_day: number;
  whatsapp_cap_per_day: number;
  whatsapp_cap_per_hour: number;
  whatsapp_min_spacing_minutes: number;
  competitor_visibility: 'RIVAL_BLACKLIST' | 'hidden';
  updated_at?: string;
}

export interface OrgBrand {
  org_name: string;
  logo_data_url: string | null;
  accent: string;
  support_email: string;
  wordmark?: string;
}

export interface CredentialMeta {
  provider: string;
  /** Never the value — presence plus metadata only (CONTRACT §8.4). */
  set: boolean;
  version: number;
  updated_at: string | null;
  last_checked_at: string | null;
  last_check_result: 'ok' | 'failed' | 'unknown';
}

export interface MemberRow {
  user_id: string;
  email: string;
  display_name: string;
  role: Role;
  membership_status: 'active' | 'revoked';
  mfa_enrolled: boolean;
  last_seen_at: string | null;
}

export interface InviteRow {
  invite_id: string;
  email: string;
  role: Role;
  status: 'pending' | 'accepted' | 'expired' | 'revoked';
  /** Epoch seconds, like every gateway timestamp. */
  created_at: number;
  expires_at: number;
}

// ---------------------------------------------------------------- tenant data

export type EntityRole = 'consumer' | 'competitor' | 'bot' | 'suppressed';
export type EnrichmentStage = 0 | 1 | 2 | 3 | 4;

export interface Lead {
  entity_id: string;
  org_id?: string;
  name: string;
  handle?: string | null;
  platform: string;
  entity_role: EntityRole;
  consumer_score: number;
  enrichment_stage: EnrichmentStage;
  crm_stage: string;
  espo_lead_id: string | null;
  lat: number | null;
  lng: number | null;
  pin_code: string | null;
  city?: string | null;
  phone?: string | null;
  email?: string | null;
  notes?: string | null;
  signal_count?: number;
  last_signal_at: string | null;
  created_at: string;
  updated_at?: string;
}

export interface LeadIdentifier {
  id_type: string;
  platform: string;
  id_value: string;
  verified: boolean;
}

/**
 * Gap G10 — §5 defines `GET /leads/{id}` but not its payload. This is the shape the console
 * needs (the same row plus its identifiers, evidence chain, signals and jobs) and it is the
 * only place the drawer gets provenance from.
 */
export interface LeadDetail extends Lead {
  identifiers?: LeadIdentifier[];
  provenance?: ProvenanceRecord[];
  signals?: SignalRow[];
  jobs?: EnrichmentJobRow[];
  crm?: { lead_id: string | null; last_sync_at: string | null; drift: boolean } | null;
}

export interface ProvenanceRecord {
  provenance_id: string;
  field: string;
  source_tier: SourceTier;
  confidence: number;
  source_url: string | null;
  source_label: string;
  collected_at: string;
  rule_id?: string | null;
  job_id?: string | null;
  supersedes?: string | null;
}

/** Mirrors the gateway's `SignalOut` (api/app/schemas/ops.py): one `osint_signals` row on the wire. */
export interface SignalRow {
  id: string;
  platform: string;
  entity_id?: string | null;
  source_url?: string | null;
  kind: string;
  excerpt?: string | null;
  /** Epoch seconds, like every gateway timestamp. */
  detected_at: number;
  rule_id?: string | null;
}

export interface SignalRule {
  rule_id: string;
  name: string;
  platform: string;
  query: string;
  cadence_minutes: number;
  enabled: boolean;
  last_polled_at: string | null;
  hits_24h: number;
  created_at: string;
}

export interface CompetitorRow {
  watch_id: string;
  name: string;
  domain: string | null;
  platform: string;
  reason: string;
  /** RIVAL_BLACKLIST visibility from organization_settings decides whether the lead grid hides these. */
  blacklisted: boolean;
  added_at: string;
  signals_24h: number;
}

export interface BrowserSessionRow {
  session_id: string;
  platform: string;
  account_label: string;
  state: 'active' | 'paused' | 'needs_verify' | 'expired';
  proxy_region: string | null;
  last_collected_at: string | null;
  collected_24h: number;
  novnc_available: boolean;
}

export interface EnrichmentJobRow {
  job_id: string;
  entity_id: string | null;
  status: 'queued' | 'running' | 'done' | 'failed' | 'sniped_oom';
  stage: EnrichmentStage;
  ram_peak_mb: number | null;
  started_at: string | null;
  finished_at: string | null;
  error?: string | null;
}

export interface ListViewRow {
  view_id: string;
  name: string;
  kind: 'list' | 'view' | 'suppression';
  scope: 'personal' | 'org';
  columns: string[];
  filters: Record<string, unknown>;
  row_count: number | null;
  updated_at: string;
}

// ---------------------------------------------------------------- taps

export type TapAction = 'send_email' | 'send_whatsapp' | 'publish' | 'spend' | 'export' | 'crm_write';

export interface TapRow {
  tap_id: string;
  action: TapAction;
  method: string;
  path: string;
  /** The exact outbound body, shown verbatim before a human approves it. */
  body: Record<string, unknown>;
  body_sha256: string;
  recipients: number;
  recipients_preview: string[];
  requested_by: string;
  requested_at: string;
  expires_at: string;
  consumed_at: string | null;
  status: 'staged' | 'approved' | 'rejected' | 'expired';
  cap_remaining?: number | null;
  lane: 'official';
}

// ---------------------------------------------------------------- ops + crm

/**
 * GET /ops/health. The gateway answers the contract's HealthOut: an overall verdict plus a
 * named checks map and a limits dump. Every field is optional here on purpose - the console
 * renders what arrived and says "Unknown" for the rest instead of throwing on a missing key.
 */
export interface OpsHealth {
  ok?: boolean;
  state?: 'live' | 'degraded' | 'starting';
  version?: string;
  request_id?: string;
  checks?: Record<string, string>;
  limits?: Record<string, unknown>;
}

export interface CrmSyncStatus {
  state: 'idle' | 'running' | 'error';
  last_sync_at: string | null;
  last_reconcile_at: string | null;
  mirrored: number;
  pending: number;
  drift: number;
  webhook: { state: 'healthy' | 'failing' | 'unknown'; last_status: number | null; last_at: string | null };
  events: CrmEventRow[];
}

export interface CrmEventRow {
  event_id: string;
  entity_id: string | null;
  direction: 'push' | 'pull' | 'inbound';
  kind: string;
  state: 'ok' | 'failed' | 'queued';
  at: string;
  detail: string | null;
}

export interface DailyCounter {
  day: string;
  consumers_found: number;
  enriched: number;
  verified: number;
  taps_staged: number;
  taps_approved: number;
  sent: number;
  crm_written: number;
}

export interface AuditEntry {
  audit_id: string;
  at: string;
  actor_email: string;
  actor_role: Role;
  org_id: string | null;
  org_name?: string | null;
  action: string;
  target: string | null;
  request_id: string;
  outcome: 'ok' | 'denied' | 'failed';
  impersonated: boolean;
}

export interface MapPin {
  pin_code: string;
  district: string;
  state: string;
  lat: number;
  lng: number;
  consumers: number;
  signals_1h: number;
  top_platform: string;
  trend: 'up' | 'flat' | 'down';
}

export interface MapPayload {
  generated_at: string;
  window_minutes: number;
  total_live: number;
  pins: MapPin[];
}

// ---------------------------------------------------------------- stream

export interface StreamEventMap {
  new_consumer: { entity_id: string; name: string; platform: string; pin_code: string | null; score: number };
  job_update: { job_id: string; kind: string; status: EnrichmentJobRow['status']; done: number; total: number };
  session_alert: { session_id: string; platform: string; state: BrowserSessionRow['state']; message: string };
  tap_request: { tap_id: string; action: TapAction; recipients: number; expires_at: string };
  counter_update: DailyCounter;
}

export type StreamEventName = keyof StreamEventMap;

export interface KalkiStreamEvent<N extends StreamEventName = StreamEventName> {
  name: N;
  data: StreamEventMap[N];
  received_at: number;
}


export type ContactTier = 'DUAL_GOLD' | 'SINGLE_READY' | 'HANDLE_ONLY';

export interface MapSignal {
  signal_id: string;
  entity_id: string;
  signal_type: 'comment' | 'review' | 'hiring';
  platform: string;
  signal_kind: string;
  name: string;
  company: string | null;
  phone: string | null;
  email: string | null;
  pin_code: string | null;
  /** Optional locality fields: newer gateway payloads include them; older ones only carry the PIN. */
  city?: string | null;
  state?: string | null;
  area?: string | null;
  lat: number;
  lng: number;
  score: number;
  entity_role: string;
  crm_stage: string | null;
  espo_lead_id: string | null;
  signal_text: string;
  extracted_summary: string;
  source_url: string;
  captured_at: number;
  rating_stars: number | null;
  job_title: string | null;
  salary_band: string | null;
  contact_tier?: ContactTier;
  email_ready?: boolean;
  wa_ready?: boolean;
  contact_badge?: string | null;
  source_label?: string;
  scenario_id?: string | null;
  scenario_label?: string | null;
  family?: string | null;
  urgency?: 'HOT' | 'WARM' | 'COLD';
  pulse_tier?: 'sonar' | 'pulse' | 'static';
  ai_opener?: string | null;
  dns_mx?: boolean | null;
  holehe_hits?: number;
  carrier?: string | null;
  identity_score?: number;
  enrichment_stage?: number;
}

export interface MapSignalsStats {
  dual_gold?: number;
  single_ready?: number;
  hot?: number;
  active_15m?: number;
  comments?: number;
  reviews?: number;
  hiring?: number;
  rera?: number;
  launches?: number;
  deep_enriched?: number;
}

export interface MapSignalsPayload {
  items: MapSignal[];
  total: number;
  hours: number;
  generated_at: number;
  note: string;
  strict_both?: boolean;
  stats?: MapSignalsStats;
}
