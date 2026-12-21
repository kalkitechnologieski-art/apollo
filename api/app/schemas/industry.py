"""Industry layer models: packs, playbooks, footprint targets, CRM field definitions.

These mirror `db/tenant/002-signals-industry.sql` column for column, and the mirroring is the point.
Every bound the DDL enforces with a CHECK is reproduced here as a field constraint, so a write that
the schema would refuse comes back as a 422 that names the field instead of error 4025 surfacing as a
500 nobody can act on. Where this file is *narrower* than the DDL it is narrower on purpose and says
why; where it is deliberately **not** narrower is the platform vocabulary: `platform` is an open
label (`^[a-z0-9_]{1,32}$`), because a new industry's surface is configuration — see
`collectors/validate.py::platform`, which learned this the hard way.

Nothing here is a request the platform can act on: this whole surface is declaration. No model in
this file can send, publish, spend or provision anything.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, ValidationInfo, field_validator

from app.schemas.common import ApiModel, ID_PATTERN, UUID_PATTERN

# ---- the shapes the DDL declares -------------------------------------------------------------
#
# `industry_packs.code` is `chk_pack_code CHECK (code REGEXP '^[a-z0-9][a-z0-9_-]{1,47}$')`.
PACK_CODE = r"^[a-z0-9][a-z0-9_-]{1,47}$"
# `signal_playbooks.platform` is a free VARCHAR(32) with only a length CHECK. The pattern below is
# the shape every platform column in the tenant schema can hold (ascii, 1-32) minus the separators
# that would collide with a Redis cap key. It is NOT a list of known platforms and must never become
# one: `whatsapp_channel`, `app_store` and `search_trends` are already rows in the Zealer seed.
PLATFORM = r"^[a-z0-9_]{1,32}$"
# `signal_playbooks.signal_kind` / `signal_rules.signal_kind`: ascii VARCHAR(48), length CHECK 2..48.
SIGNAL_KIND = r"^[a-z][a-z0-9_]{1,47}$"
# `entity_field_defs.code` is `chk_field_code`, `footprint_metrics.metric` is `chk_metric_name`, and
# both spell the same rule.
FIELD_CODE = r"^[a-z][a-z0-9_]{1,47}$"
# `entity_field_defs.required_for_stage` is a nullable ascii VARCHAR(32); stage keys in this system
# are lowercase snake (`new`, `qualified`, `won`), so the shape is what the wire can round-trip.
STAGE_KEY = r"^[a-z][a-z0-9_]{0,31}$"
# `footprint_targets.handle` is ascii VARCHAR(191) with a 1..191 length CHECK. A handle is a public
# account label: urlsafe characters and nothing else, so a display string never becomes a handle.
HANDLE = r"^[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]{1,191}$"

# `chk_pack_family` is a closed IN list in the DDL, and it is a *taxonomy*, not a surface: adding a
# vertical family is a schema decision, adding a platform is a row.
PackFamily = Literal["services_marketplace", "professional_services", "d2c_retail", "saas_b2b",
                     "manufacturing", "real_estate", "education", "healthcare", "finance", "logistics",
                     "other"]
# `chk_playbook_tier` and `chk_playbook_review`.
TierPolicy = Literal["auto", "prefer_t0", "prefer_t1", "force_t2"]
ReviewState = Literal["active", "no_yield", "blocked", "retired"]
# `chk_target_kind`, `chk_target_tier`, `chk_target_state`.
TargetKind = Literal["competitor", "brand", "marketplace", "channel", "partner"]
CaptureTier = Literal["t0", "t1", "t2", "t3"]
WatchState = Literal["watching", "paused", "blocked", "archived"]
# `chk_field_type`, verbatim: fifteen types is a grid the client can actually render.
ValueType = Literal["text", "longtext", "number", "currency", "date", "bool", "enum", "multi_enum",
                    "url", "phone", "email", "pincode"]
# `chk_metric_tier` shares the provenance vocabulary with `osint_provenance`.
SourceTier = Literal["official_gov", "platform_primary", "cross_match", "inferred"]

# `chk_playbook_cap`, `chk_playbook_cadence`, `chk_playbook_weight`, `chk_target_priority`,
# `entity_field_defs.position` (SMALLINT UNSIGNED). Bound in the model so the refusal names the field.
CAP_MIN, CAP_MAX = 1, 5000
CADENCE_MIN, CADENCE_MAX = 15, 10_080
WEIGHT_MIN, WEIGHT_MAX = 0, 100
PRIORITY_MIN, PRIORITY_MAX = 0, 9
POSITION_MAX = 65_535
EPOCH_MIN, EPOCH_MAX = 1_600_000_000, 2_200_000_000


# ---- industry_packs ---------------------------------------------------------------------------

class PackOut(ApiModel):
    """A vertical this tenant sells into, plus the shape of a good lead inside it."""

    id: str = Field(pattern=UUID_PATTERN)
    code: str = Field(pattern=PACK_CODE)
    label: str = Field(min_length=2, max_length=120)
    family: PackFamily
    icp: dict[str, Any] | None = None
    weights: dict[str, int] | None = None
    lexicon: dict[str, Any] | None = None
    is_default: bool = False
    enabled: bool = True
    notes: str | None = None
    playbook_count: int = 0
    created_at: int = 0
    updated_at: int = 0


class PackCreate(ApiModel):
    # `code` is the key the console patches by, so it is required and immutable (there is no patch
    # path for it: renaming a code orphans every `osint_entities.pack_id` explanation).
    code: str = Field(pattern=PACK_CODE)
    label: str = Field(min_length=2, max_length=120)
    family: PackFamily
    icp: dict[str, Any] | None = None
    weights: dict[str, int] | None = None
    lexicon: dict[str, Any] | None = None
    is_default: bool = False
    enabled: bool = True
    notes: str | None = Field(default=None, max_length=500)


class PackPatch(ApiModel):
    """Identified by `code` — `PATCH /org/packs` has no id in the path (CONTRACT §5)."""

    code: str = Field(pattern=PACK_CODE)
    label: str | None = Field(default=None, min_length=2, max_length=120)
    family: PackFamily | None = None
    icp: dict[str, Any] | None = None
    weights: dict[str, int] | None = None
    lexicon: dict[str, Any] | None = None
    is_default: bool | None = None
    enabled: bool | None = None
    notes: str | None = Field(default=None, max_length=500)


# ---- signal_playbooks --------------------------------------------------------------------------

class PlaybookOut(ApiModel):
    """One switch on the board: this pack watches this platform for this kind of signal."""

    id: str = Field(pattern=UUID_PATTERN)
    pack_id: str = Field(pattern=UUID_PATTERN)
    pack_code: str = ""
    platform: str = Field(pattern=PLATFORM)
    signal_kind: str = Field(pattern=SIGNAL_KIND)
    selector_text: str | None = None
    params: dict[str, Any] | None = None
    tier_policy: TierPolicy = "auto"
    enabled: bool = True
    weight: int = 10
    poll_interval_minutes: int = 240
    daily_entity_cap: int = 200
    yield_7d: int = 0
    last_yield_at: int = 0
    review_state: ReviewState = "active"
    # The proof the last reconcile did its job. NULL means "this switch has never been materialised",
    # which is exactly what a client needs to see before it can trust the collector to run it.
    rule_id: str | None = Field(default=None, pattern=ID_PATTERN)
    created_at: int = 0
    updated_at: int = 0


class PlaybookCreate(ApiModel):
    """A new switch. `(pack, platform, signal_kind)` is unique, so all three are required."""

    pack_code: str = Field(pattern=PACK_CODE)
    platform: str = Field(pattern=PLATFORM)
    signal_kind: str = Field(pattern=SIGNAL_KIND)
    selector_text: str | None = Field(default=None, max_length=4000)
    params: dict[str, Any] | None = None
    tier_policy: TierPolicy = "auto"
    enabled: bool = True
    weight: int = Field(default=10, ge=WEIGHT_MIN, le=WEIGHT_MAX)
    poll_interval_minutes: int = Field(default=240, ge=CADENCE_MIN, le=CADENCE_MAX)
    daily_entity_cap: int = Field(default=200, ge=CAP_MIN, le=CAP_MAX)


class PlaybookPatch(ApiModel):
    """Collection policy only.

    `platform`, `signal_kind` and `pack_id` are absent on purpose: they are the row's identity
    (`uq_playbook`), and editing them in place would silently re-point the derived rule at a
    different observation. Retire the switch and create the new one.

    Nothing in this model reaches `osint_signals`: an edit changes what we collect from now on,
    never what was already collected (CONTRACT §5).
    """

    enabled: bool | None = None
    weight: int | None = Field(default=None, ge=WEIGHT_MIN, le=WEIGHT_MAX)
    poll_interval_minutes: int | None = Field(default=None, ge=CADENCE_MIN, le=CADENCE_MAX)
    daily_entity_cap: int | None = Field(default=None, ge=CAP_MIN, le=CAP_MAX)
    tier_policy: TierPolicy | None = None
    review_state: ReviewState | None = None
    selector_text: str | None = Field(default=None, max_length=4000)
    params: dict[str, Any] | None = None


class DerivedRuleOut(ApiModel):
    """A `signal_rules` row this lane materialised, for the reconcile summary."""

    id: str = Field(pattern=ID_PATTERN)
    name: str
    platform: str = ""
    signal_kind: str = ""


class ReconcileOut(ApiModel):
    """What the rewrite did. Reconciling twice returns `created: 0, updated: 0` — that is the proof."""

    playbooks: int = 0
    rules: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    retired: int = 0
    # `signal_rules` rows nobody owns: made by hand or left behind by something that is not this
    # console. Surfaced, never silently respected or deleted.
    orphans: list[DerivedRuleOut] = Field(default_factory=list)


# ---- entity_field_defs -------------------------------------------------------------------------

class FieldDefOut(ApiModel):
    id: str = Field(pattern=UUID_PATTERN)
    code: str = Field(pattern=FIELD_CODE)
    label: str
    value_type: ValueType
    options: list[str] | None = None
    section: str = "general"
    required_for_stage: str | None = None
    searchable: bool = False
    position: int = 100
    enabled: bool = True
    created_at: int = 0
    updated_at: int = 0


class FieldDefPost(ApiModel):
    """One column definition. `options` is the enum vocabulary, and the DDL binds it to the type."""

    code: str = Field(pattern=FIELD_CODE)
    label: str = Field(min_length=1, max_length=120)
    # Declared before `options` on purpose: pydantic hands a field validator the fields already
    # parsed, and `chk_field_options_shape` is a rule about the *pair*.
    value_type: ValueType = "text"
    # `validate_default=True` is load-bearing, not decoration: pydantic v2 does not run field validators
    # on a field the payload omitted, so without it the `{}`-less request below sailed through and the
    # pair rule only ever fired when a client explicitly sent `"options": null`.
    options: list[str] | None = Field(default=None, max_length=200, validate_default=True)
    section: str = Field(default="general", min_length=1, max_length=64)
    required_for_stage: str | None = Field(default=None, pattern=STAGE_KEY)
    searchable: bool = False
    position: int = Field(default=100, ge=0, le=POSITION_MAX)
    enabled: bool = True

    @field_validator("options")
    @classmethod
    def _enum_needs_options(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        """`chk_field_options_shape`: an enum or multi_enum must carry a non-null options document.

        Raised on the field rather than the model so the refusal names `options` — an unnamed 422 on a
        grid definition is the kind of error a client cannot fix. An empty list passes, because the
        CHECK passes it (`JSON_VALID('[]')`) and refusing what the schema accepts would be inventing a
        rule the database does not have.
        """
        if info.data.get("value_type") in ("enum", "multi_enum") and value is None:
            raise ValueError("an enum field needs its option list")
        return value


class FieldsPut(ApiModel):
    """`PUT /org/fields` — upsert by code.

    A field is never deleted, only disabled: values live in `osint_entities.custom_fields` under the
    code, and dropping the definition would orphan them with nothing left to render them. So a code
    this payload omits is disabled when `prune_missing` is set and left alone otherwise.
    """

    fields: list[FieldDefPost] = Field(min_length=1, max_length=200)
    prune_missing: bool = False


# ---- footprint_targets -------------------------------------------------------------------------

class FootprintOut(ApiModel):
    """An account worth watching. One row per (platform, account), never per person."""

    id: str = Field(pattern=UUID_PATTERN)
    platform: str = Field(pattern=PLATFORM)
    handle: str
    entity_id: str | None = Field(default=None, pattern=ID_PATTERN)
    profile_url: str | None = None
    display_name: str | None = None
    target_kind: TargetKind = "competitor"
    capture_tier: CaptureTier = "t1"
    watch_state: WatchState = "watching"
    priority: int = 5
    # Read-only telemetry: the collector writes these, and an operator who could set them would be
    # editing the record of what we actually managed to read.
    last_status: str | None = None
    last_error_code: str | None = None
    last_captured_at: int = 0
    next_capture_at: int = 0
    consecutive_failures: int = 0
    created_at: int = 0
    updated_at: int = 0


class FootprintPost(ApiModel):
    platform: str = Field(pattern=PLATFORM)
    handle: str = Field(pattern=HANDLE)
    entity_id: str | None = Field(default=None, pattern=UUID_PATTERN)
    profile_url: str | None = Field(default=None, max_length=600)
    display_name: str | None = Field(default=None, max_length=200)
    target_kind: TargetKind = "competitor"
    capture_tier: CaptureTier = "t1"
    watch_state: WatchState = "watching"
    priority: int = Field(default=5, ge=PRIORITY_MIN, le=PRIORITY_MAX)
    # Omitted means "due now": `chk_target_due` refuses a watching row with no plan to look, and an
    # empty schedule is not a plan.
    next_capture_at: int | None = Field(default=None, ge=EPOCH_MIN, le=EPOCH_MAX)


class FootprintPatch(ApiModel):
    """The state machine the DDL allows: pause, resume, reprioritise, reschedule, retier."""

    watch_state: WatchState | None = None
    priority: int | None = Field(default=None, ge=PRIORITY_MIN, le=PRIORITY_MAX)
    capture_tier: CaptureTier | None = None
    next_capture_at: int | None = Field(default=None, ge=EPOCH_MIN, le=EPOCH_MAX)
    profile_url: str | None = Field(default=None, max_length=600)
    display_name: str | None = Field(default=None, max_length=200)
    entity_id: str | None = Field(default=None, pattern=UUID_PATTERN)


# ---- the time series ---------------------------------------------------------------------------

class MetricPointOut(ApiModel):
    at: int = 0
    value: float | None = None
    text: str | None = None
    unit: str | None = None
    source_tier: SourceTier = "platform_primary"
    confidence: int = 0


class MetricSeriesOut(ApiModel):
    metric: str
    # Where the point came from, so a chart can label the difference between a recorded metric and a
    # by-product of collection instead of blending the two into one line.
    source: Literal["footprint_metrics", "osint_signals"] = "footprint_metrics"
    unit: str | None = None
    points: list[MetricPointOut] = Field(default_factory=list)


class FootprintMetricsOut(ApiModel):
    """What we actually read about this account, by day. Empty is a real answer; a made-up point is not."""

    target_id: str = Field(pattern=ID_PATTERN)
    platform: str = Field(pattern=PLATFORM)
    handle: str
    watch_state: WatchState = "watching"
    days: int = 30
    from_at: int = 0
    to_at: int = 0
    last_captured_at: int = 0
    next_capture_at: int = 0
    consecutive_failures: int = 0
    last_status: str | None = None
    last_error_code: str | None = None
    series: list[MetricSeriesOut] = Field(default_factory=list)
    # Honest absences, in words, so the console renders a reason rather than a blank panel.
    gaps: list[str] = Field(default_factory=list)
