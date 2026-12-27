"""Signals, browser sessions, CRM, taps, ops and map models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import ID_PATTERN, UUID_PATTERN


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


# -- signals ---------------------------------------------------------------------------

class SignalOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    platform: str
    entity_id: str | None = None
    source_url: str | None = None
    kind: str
    excerpt: str | None = None
    detected_at: int = 0
    rule_id: str | None = None


class SignalFeedPage(Strict):
    """Newest-first page of collected signal rows for GET /signals/feed (the console's G12 read)."""

    items: list[SignalOut]
    next_cursor: str | None = None


class SignalCreate(Strict):
    platform: str = Field(min_length=2, max_length=40)
    kind: str = Field(min_length=2, max_length=40)
    entity_id: str | None = Field(default=None, pattern=ID_PATTERN)
    source_url: str | None = Field(default=None, max_length=512)
    excerpt: str = Field(default="", max_length=2000)
    detected_at: int | None = Field(default=None, ge=1_600_000_000, le=2_200_000_000)
    rule_id: str | None = Field(default=None, pattern=ID_PATTERN)


class PollNowRequest(Strict):
    rule_id: str | None = Field(default=None, pattern=ID_PATTERN)
    platform: str | None = Field(default=None, min_length=2, max_length=40)
    limit: int = Field(default=200, ge=1, le=2000)


# -- browser sessions -------------------------------------------------------------------

class SessionRowOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    state: Literal["idle", "live", "paused", "closed", "expired"]
    profile_label: str | None = None
    proxy_bound: bool = False
    sticky_until: int | None = None
    last_used_at: int = 0


class SessionVerifyRequest(Strict):
    session_id: str = Field(pattern=ID_PATTERN)
    challenge: str = Field(min_length=6, max_length=128)


class NoVncStartRequest(Strict):
    session_id: str = Field(pattern=ID_PATTERN)
    reason: str = Field(min_length=3, max_length=200)
    minutes: int = Field(default=15, ge=1, le=60)


# -- CRM ---------------------------------------------------------------------------------

class CrmSyncRequest(Strict):
    since: int | None = Field(default=None, ge=1_600_000_000, le=2_200_000_000)
    limit: int = Field(default=200, ge=1, le=2000)


class CrmReconcileRequest(Strict):
    scope: Literal["all", "leads", "mirror"] = "leads"
    dry_run: bool = True


class CrmWebhookPayload(Strict):
    """Body shape the CRM posts. Unknown fields are refused so a schema change is loud."""

    delivery_id: str = Field(min_length=8, max_length=64)
    webhook_id: str = Field(min_length=1, max_length=64)
    event: str = Field(min_length=2, max_length=60)
    entity_type: str = Field(min_length=1, max_length=40)
    entity_id: str = Field(min_length=1, max_length=64)
    occurred_at: int = Field(ge=1_600_000_000, le=2_200_000_000)
    data: dict[str, Any] = Field(default_factory=dict)


# -- taps ---------------------------------------------------------------------------------

class TapStageRequest(Strict):
    action: str = Field(min_length=3, max_length=60, pattern=r"^[a-z][a-z0-9._-]{2,59}$")
    method: Literal["POST"] = "POST"
    path: str = Field(min_length=4, max_length=200)
    body: dict[str, Any] = Field(default_factory=dict)
    lane: Literal["email", "official", "manual"] = "email"
    note: str = Field(default="", max_length=400)


class TapOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    action: str
    method: str
    path: str
    lane: str
    # The DDL's vocabulary (`chk_tap_status`), which is also what the console filters on and what
    # every other lane in this codebase compares a tap row against. The earlier literal said
    # `pending`, a word no column can hold, so every staged row failed response validation as a 500.
    status: Literal["staged", "approved", "rejected", "consumed", "expired"]
    body_hash: str
    size: int = 0
    note: str | None = None
    requested_by: str | None = None
    decided_by: str | None = None
    created_at: int = 0
    expires_at: int = 0
    capability: str | None = Field(default=None, description="Only ever present in the approve response.")


class TapDecisionRequest(Strict):
    reason: str = Field(default="", max_length=200)


class TapConsumeRequest(Strict):
    """The executor presents the capability plus the exact bytes it is about to send."""

    body: dict[str, Any] = Field(default_factory=dict)


# -- ops / map -----------------------------------------------------------------------------

class HealthOut(Strict):
    ok: bool
    state: Literal["live", "degraded", "starting"]
    version: str
    request_id: str
    checks: dict[str, str]
    limits: dict[str, Any]


class JobOut(Strict):
    job_id: str = Field(pattern=ID_PATTERN)
    kind: str
    state: Literal["queued", "running", "done", "failed", "sniped_oom", "unknown"]
    created_at: int = 0
    updated_at: int = 0
    progress: int = 0
    detail: dict[str, Any] = Field(default_factory=dict)


# -- enrichment queue (tenant `enrichment_jobs`) --------------------------------------------

class EnrichmentJobOut(Strict):
    """One row of the console's job list. `stage` is the 0-based ladder position the console types
    as `EnrichmentStage`; the table stores the 1-based `hop`, so the store subtracts one."""

    job_id: str = Field(pattern=ID_PATTERN)
    entity_id: str | None = Field(default=None, pattern=ID_PATTERN)
    status: Literal["queued", "running", "done", "failed", "sniped_oom"]
    stage: int = Field(default=0, ge=0, le=4)
    ram_peak_mb: int | None = Field(default=None, ge=0)
    started_at: int = 0
    finished_at: int = 0
    error: str | None = None


class EnrichmentJobsPage(Strict):
    """Keyset page: `next_cursor` is opaque and only ever comes back from this endpoint."""

    items: list[EnrichmentJobOut]
    next_cursor: str | None = None


# -- ops counters (the console's daily funnel) -----------------------------------------------

class OpsCounterDay(Strict):
    """One IST day of the console's funnel.

    The named fields are the console's own vocabulary. `consumers_found`..`crm_written` repeat the
    same facts under the names the checked-in web types read, because the two clients were written
    against different drafts of this read: `leads` is new consumers, `hot` is the subset with a
    consumer score high enough to work first, `replies` is inbound conversation events, and
    `approvals_pending` is the live queue size (a snapshot, not a per-day count).
    """

    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    leads: int = Field(default=0, ge=0)
    sent: int = Field(default=0, ge=0)
    replies: int = Field(default=0, ge=0)
    hot: int = Field(default=0, ge=0)
    approvals_pending: int = Field(default=0, ge=0)
    consumers_found: int = Field(default=0, ge=0)
    enriched: int = Field(default=0, ge=0)
    verified: int = Field(default=0, ge=0)
    taps_staged: int = Field(default=0, ge=0)
    taps_approved: int = Field(default=0, ge=0)
    crm_written: int = Field(default=0, ge=0)


class NotificationOut(Strict):
    id: str
    kind: str
    title_hi: str
    body_hi: str
    prime: bool = False
    read: bool = False
    created_at: int = 0


class NotificationsPage(Strict):
    items: list[NotificationOut]
    unread: int = 0


class NotificationReadRequest(Strict):
    all: bool = True
    ids: list[str] = Field(default_factory=list)


class AiStatusOut(Strict):
    id: str
    title_hi: str
    body_hi: str
    source: str
    prime: bool = False
    facts: dict[str, Any] = Field(default_factory=dict)


class DemandBucket(Strict):
    key: str
    count: int
    prev_count: int | None = None
    delta_pct: float = 0.0


class DemandFunnelStage(Strict):
    stage: str
    count: int
    pct_of_first: float
    conv_from_prev_pct: float


class DemandVelocity(Strict):
    recent_6h: int
    prior_6h: int
    per_hour: float
    delta_pct: float
    spike_z: float


class DemandIntentTiers(Strict):
    explicit_buy: int
    advise_seek: int
    pain: int
    info: int


class DemandContactability(Strict):
    entities_total: int
    email: int
    phone: int
    whatsapp: int
    dual: int
    email_pct: float
    phone_pct: float
    whatsapp_pct: float
    dual_pct: float


class DemandQuality(Strict):
    signals_geocoded_pct: float
    entities_enriched_pct: float
    entities_hot: int


class DemandTrend(Strict):
    previous_signals: int
    delta_pct: float


class DemandAnalyticsOut(Strict):
    window_days: int
    generated_at: int
    signals_total: int
    entities_total: int
    by_kind: list[DemandBucket]
    by_platform: list[DemandBucket]
    by_city: list[DemandBucket]
    intent_tiers: DemandIntentTiers
    contactability: DemandContactability
    quality: DemandQuality
    trend: DemandTrend
    funnel: list[DemandFunnelStage]
    velocity: DemandVelocity


class OpsCountersOut(Strict):
    items: list[OpsCounterDay]
    totals: dict[str, int] = Field(default_factory=dict)
    days: int = Field(default=1, ge=1, le=31)
    generated_at: int = 0


class CanaryRequest(Strict):
    target: Literal["collector", "gateway", "crm", "lane"] = "collector"
    depth: int = Field(default=1, ge=1, le=5)


class SplinkRequest(Strict):
    """Linking runs over tenant data: always staged, never a bare POST."""

    threshold: float = Field(default=0.8, ge=0.5, le=0.99)
    sample: int = Field(default=2_000, ge=100, le=50_000)
    require_tap: bool = True


class PinOut(Strict):
    pin: str = Field(pattern=r"^\d{6}$")
    district: str | None = None
    state: str | None = None
    region: str | None = None
    lat: float | None = None
    lng: float | None = None
    leads: int = 0


class MapOut(Strict):
    ready: bool
    pins: list[PinOut]
    total_leads: int = 0
    note: str = ""



class MapSignalOut(Strict):
    """One dot on the live Signal Map. Every field is a real column or derived from one — no fixtures."""

    signal_id: str
    entity_id: str
    signal_type: str = "comment"
    platform: str = ""
    signal_kind: str = ""
    name: str = ""
    company: str | None = None
    phone: str | None = None
    email: str | None = None
    pin_code: str | None = None
    city: str | None = None
    state: str | None = None
    lat: float
    lng: float
    score: int = 0
    entity_role: str = "consumer"
    crm_stage: str | None = None
    espo_lead_id: str | None = None
    signal_text: str = ""
    extracted_summary: str = ""
    source_url: str = ""
    source_label: str = ""
    captured_at: int = 0
    rating_stars: float | None = None
    job_title: str | None = None
    salary_band: str | None = None
    contact_tier: Literal["DUAL_GOLD", "SINGLE_READY", "HANDLE_ONLY"] = "HANDLE_ONLY"
    email_ready: bool = False
    wa_ready: bool = False
    contact_badge: str | None = None
    scenario_id: str | None = None
    scenario_label: str | None = None
    family: str | None = None
    urgency: Literal["HOT", "WARM", "COLD"] = "WARM"
    pulse_tier: Literal["sonar", "pulse", "static"] = "static"
    ai_opener: str | None = None
    dns_mx: bool | None = None
    holehe_hits: int = 0
    carrier: str | None = None
    identity_score: int = 0
    enrichment_stage: int = 0


class MapBucketOut(Strict):
    city: str
    state: str | None = None
    lat: float | None = None
    lng: float | None = None
    count: int
    latest_at: int = 0
    by_kind: dict[str, int] = Field(default_factory=dict)


class MapAggregateOut(Strict):
    hours: int
    generated_at: int
    total: int
    buckets: list[MapBucketOut]


class MapSignalsOut(Strict):
    items: list[MapSignalOut]
    total: int = 0
    hours: int = 24
    generated_at: int = 0
    note: str = ""
    strict_both: bool = False
    stats: dict[str, int] = Field(default_factory=dict)
