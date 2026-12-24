"""Organisation, membership, credential and settings models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import EMAIL_MAX_LEN, EMAIL_PATTERN, ID_PATTERN, ORG8_PATTERN, UUID_PATTERN


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class OrgOut(Strict):
    id: str = Field(pattern=UUID_PATTERN)
    org8: str = Field(pattern=ORG8_PATTERN)
    name: str
    status: Literal["pending", "active", "suspended", "archived"]
    plan_id: str | None = None
    members: int = 0
    created_at: int = 0


class OrgRequestOut(Strict):
    id: str = Field(pattern=ID_PATTERN)
    email: str
    org_name: str
    status: str
    domain: str
    created_at: int


class ApproveRequest(Strict):
    plan_id: str = Field(default="standard", pattern=r"^[a-z0-9_-]{1,32}$")


class SuspendRequest(Strict):
    reason: str = Field(default="", max_length=200)


class ImpersonateRequest(Strict):
    role: Literal["founder", "operator", "viewer"] = "founder"
    reason: str = Field(min_length=3, max_length=200)


class ImpersonateOut(Strict):
    impersonating: str = Field(pattern=ORG8_PATTERN)
    role: str
    expires_in: int
    parent_jti: str = Field(pattern=ID_PATTERN)


class SettingsOut(Strict):
    org8: str = Field(pattern=ORG8_PATTERN)
    display_name: str
    timezone: str
    send_window_ist: str
    caps: dict[str, int]
    lanes: list[str]
    updated_at: int


class SettingsPut(Strict):
    display_name: str = Field(min_length=2, max_length=80)
    timezone: str = Field(default="Asia/Kolkata", max_length=64)
    cold_email_per_day: int = Field(default=100, ge=0, le=100)
    whatsapp_per_day: int = Field(default=10, ge=0, le=100)
    whatsapp_per_hour: int = Field(default=2, ge=0, le=20)
    whatsapp_min_gap_s: int = Field(default=1800, ge=60, le=86_400)
    lanes: list[Literal["email", "official", "manual"]] = Field(default_factory=lambda: ["email", "official"])


class BrandOut(Strict):
    org8: str
    name: str
    logo_data_url: str | None = None
    accent: str | None = None
    wordmark: str | None = None


class BrandPut(Strict):
    name: str = Field(min_length=2, max_length=80)
    accent: str = Field(default="", pattern=r"^$|^#[0-9a-fA-F]{6}$")
    wordmark: str = Field(default="", max_length=40)
    logo_data_url: str = Field(default="", max_length=200_000)


class CredentialOut(Strict):
    """Never carries plaintext or ciphertext. Version + label only."""

    id: str = Field(pattern=ID_PATTERN)
    label: str
    kind: str
    version: int
    created_at: int
    secret_preview: str = ""


class CredentialPost(Strict):
    label: str = Field(min_length=2, max_length=80)
    # The same seven words `connect_flows.chk_flow_capability` allows (002-connect-branding.sql:61).
    # A second vocabulary here would be worse than no vocabulary: a seal stored as 'crm' is invisible
    # to the sync lane, which looks for 'crm_sync', so the client would configure a credential that
    # answers "connect the CRM first" forever.
    kind: Literal["whatsapp_messaging", "email_smtp", "cold_outreach", "crm_sync",
                  "calendar", "payments", "social_read"]
    secret: str = Field(min_length=1, max_length=4096)


class MemberOut(Strict):
    user_id: str
    email: str
    display_name: str
    role: str
    status: str
    mfa: bool


class InvitePost(Strict):
    email: str = Field(pattern=EMAIL_PATTERN, max_length=EMAIL_MAX_LEN)
    role: Literal["founder", "operator", "viewer"]
    days: int = Field(default=7, ge=1, le=30)


class InviteOut(Strict):
    invite_id: str
    email: str
    role: str
    expires_at: int
    accept_url_path: str


class InviteRowOut(Strict):
    """One row of GET /org/invites. `status` is derived from the timestamps, never stored."""

    invite_id: str
    email: str
    role: str
    status: Literal["pending", "accepted", "expired", "revoked"]
    created_at: int
    expires_at: int


class InvitePage(Strict):
    items: list[InviteRowOut]


class PlanOut(Strict):
    """One row of GET /plans. `plan_id` is the plan `code`: it is what the approve
    payload sends and what `plan_for_code` resolves, so the console never has to
    translate between the dropdown value and the approval body."""

    plan_id: str
    name: str
    seats: int = 0
    daily_cold_email_cap: int = 0
    daily_whatsapp_cap: int = 0
    retention_days: int = 0
    price_paise: int | None = None


class PlansPage(Strict):
    items: list[PlanOut]
    total: int = 0
