"""Tenant data models: leads (entities), competitors, lists, views, enrichment."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.schemas.common import EMAIL_MAX_LEN, EMAIL_PATTERN, ID_PATTERN, UUID_PATTERN

EntityRole = Literal["consumer", "competitor", "bot", "suppressed"]
EnrichStage = Literal[0, 1, 2, 3, 4]
SourceTier = Literal["official_gov", "platform_primary", "cross_match", "inferred"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class LeadOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    name: str
    entity_role: EntityRole
    consumer_score: int | None = None
    enrichment_stage: int = 0
    crm_stage: str | None = None
    espo_lead_id: str | None = None
    phone: str | None = None
    email: str | None = None
    company: str | None = None
    pin_code: str | None = None
    lat: float | None = None
    lng: float | None = None
    source_tier: str | None = None
    confidence: int | None = None
    notes: str | None = None
    # Why this contact is quenched. `messaging_store.assess` refuses a send on this column, so the
    # console needs it to explain a lead that will not message — absence here means "not suppressed".
    suppression_reason: str | None = None
    updated_at: int = 0


class LeadSearchOut(Strict):
    items: list[LeadOut]
    limit: int
    offset: int
    total: int


class LeadPatch(Strict):
    # `entity_role` is declared before `suppression_reason` on purpose: the pair rule below reads the
    # fields already parsed, and `chk_entity_suppression_reason` is a rule about the *pair*.
    entity_role: EntityRole | None = None
    consumer_score: int | None = Field(default=None, ge=0, le=100)
    crm_stage: str | None = Field(default=None, max_length=40)
    notes: str | None = Field(default=None, max_length=4000)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, pattern=EMAIL_PATTERN, max_length=EMAIL_MAX_LEN)
    company: str | None = Field(default=None, max_length=160)
    pin_code: str | None = Field(default=None, pattern=r"^\d{6}$")
    # VARCHAR(64) ascii in the DDL: a reason is a code-like label (`opt_out`, `competitor_dispute`),
    # not a free-text note — the prose belongs in `notes`, and keeping it out of this column is what
    # lets the refusal in `messaging_store` echo it to an operator without leaking a whole complaint.
    # `validate_default=True`: without it an omitted key skips the validator, so a body of
    # `{"entity_role": "suppressed"}` would pass here and die on the CHECK as a 500 downstream.
    suppression_reason: str | None = Field(default=None, min_length=2, max_length=64, validate_default=True)

    @field_validator("suppression_reason")
    @classmethod
    def _suppressed_needs_a_reason(cls, value: str | None, info: ValidationInfo) -> str | None:
        """`chk_entity_suppression_reason`: role='suppressed' demands a non-empty reason."""
        if info.data.get("entity_role") == "suppressed" and not (value or "").strip():
            raise ValueError("suppressing a lead requires a suppression_reason")
        return value


class BulkItem(Strict):
    """One staged row. `source_url` is required so provenance is never inferred from absence."""

    name: str = Field(min_length=1, max_length=180)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, pattern=EMAIL_PATTERN, max_length=EMAIL_MAX_LEN)
    company: str | None = Field(default=None, max_length=160)
    pin_code: str | None = Field(default=None, pattern=r"^\d{6}$")
    entity_role: EntityRole = "consumer"
    source_url: str = Field(min_length=8, max_length=512)
    source_tier: SourceTier = "inferred"
    confidence: int = Field(default=40, ge=0, le=100)
    notes: str = Field(default="", max_length=2000)


class BulkStageRequest(Strict):
    items: list[BulkItem] = Field(min_length=1, max_length=500)
    list_id: str | None = Field(default=None, pattern=ID_PATTERN)


class BulkStageOut(Strict):
    accepted: int
    duplicates: int
    tap_id: str | None = Field(default=None, pattern=ID_PATTERN)
    item_ids: list[str] = Field(default_factory=list, max_length=500)


class VerifyRequest(Strict):
    ids: list[str] = Field(min_length=1, max_length=500)
    channels: list[Literal["phone", "email"]] = Field(default_factory=lambda: ["phone"])


class VerifyOut(Strict):
    job_id: str = Field(pattern=ID_PATTERN)
    #: CONTRACT §4 — a 202 that queues work hands back where to ask about it.
    status_url: str = Field(max_length=200)
    requested: int


class MarkCompetitorRequest(Strict):
    reason: str = Field(default="", max_length=400)
    watch: bool = True


class SuppressRequest(Strict):
    """The Blacklist / Restore action as one named call.

    `reason` is short and code-like because `messaging_store` echoes it inside the send refusal, and
    the column is VARCHAR(64) ascii. `undo` restores the lead: it must also clear the reason, because
    the outreach gate reads `suppression_reason` and not `entity_role` — a restored row that kept its
    reason would stay silently un-messagable forever.
    """

    reason: str = Field(min_length=2, max_length=64)
    undo: bool = False
    restore_role: EntityRole = "consumer"

    @field_validator("restore_role")
    @classmethod
    def _restore_cannot_restore_the_quench(cls, value: str, info: ValidationInfo) -> str:
        """`undo` clears the reason, and a reason is mandatory for role='suppressed' — so that pair of
        inputs asks for a row the schema cannot hold. Refused by name instead of as a server error."""
        if info.data.get("undo") and value == "suppressed":
            raise ValueError("restoring a lead cannot keep it suppressed")
        return value



class ExportRequest(Strict):
    """Export is *read*, but it leaves the building: it is capped and audited, never tap-free by
    accident — the row ceiling is the control."""

    fmt: Literal["csv", "jsonl"] = "csv"
    limit: int = Field(default=5_000, ge=1, le=50_000)
    entity_role: EntityRole | None = None


class CompetitorOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    name: str
    domain: str | None = None
    handle: str | None = None
    watch_reason: str | None = None
    created_at: int = 0


class CompetitorPost(Strict):
    name: str = Field(min_length=1, max_length=180)
    domain: str | None = Field(default=None, max_length=253)
    handle: str | None = Field(default=None, max_length=120)
    watch_reason: str | None = Field(default=None, max_length=400)


class ListOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    name: str = Field(max_length=120)
    kind: str
    size: int = 0
    created_at: int = 0


class ListPost(Strict):
    name: str = Field(min_length=2, max_length=120)
    kind: Literal["segment", "suppression", "campaign"] = "segment"


class ViewPost(Strict):
    name: str = Field(min_length=2, max_length=120)
    columns: list[str] = Field(min_length=1, max_length=40)
    filters: dict[str, str] = Field(default_factory=dict)
    kind: Literal["table", "map", "board"] = "table"


class ViewOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    name: str
    kind: str
    columns: list[str]
    filters: dict[str, str]


class EnrichRequest(Strict):
    stages: list[Literal["identity", "contact", "firmographic", "social"]] = Field(
        default_factory=lambda: ["identity", "contact"], max_length=4)


class EnrichBulkRequest(Strict):
    ids: list[str] = Field(min_length=1, max_length=500)
    stages: list[Literal["identity", "contact", "firmographic", "social"]] = Field(
        default_factory=lambda: ["identity", "contact"], max_length=4)
    # Outbound collector traffic costs money and quota, so bulk enrichment is a staged op.
    require_tap: bool = True
