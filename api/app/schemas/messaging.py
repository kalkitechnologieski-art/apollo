"""Wire models for the connect / WhatsApp / outreach / inbox lane.

Two rules shape every model here:

* **Nothing secret-shaped is an output field.** A credential answers with id, label, kind, provider,
  version and the timestamps — never a preview, never a ciphertext, never the handshake state that
  the input carries. The only secret-shaped field on the whole surface is the *input* the completed
  handshake hands to the callback, and it is consumed by the vault in the same statement it arrives.
* **A refusal is structured, never a bare sentence.** Every refusal the lane can produce is a code
  from `messaging_store.REFUSAL_CODES`, a sentence and the first instant the act becomes legal, so
  the console can say "you may send again at 09:00" instead of "failed".
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.schemas.common import ApiModel

CapabilityName = Literal["whatsapp_messaging", "email_smtp", "cold_outreach", "crm_sync", "calendar",
                         "payments", "social_read"]
FlowState = Literal["staged", "redirected", "awaiting_verify", "bound", "failed", "expired", "revoked"]
ConversationStatus = Literal["open", "pending_human", "bot", "closed", "archived"]
TemplateStatus = Literal["draft", "pending", "approved", "rejected", "paused", "disabled"]

STATE_RE = r"^[0-9a-f]{64}$"
REF_NAME = r"^[a-z0-9_]{1,120}$"
REF_LANG = r"^[a-z]{2}(_[A-Z]{2})?$"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


class RefusalOut(ApiModel):
    code: str
    reason: str
    next_allowed_at: int | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class CredentialPublic(ApiModel):
    """What a credential is allowed to look like on the wire (CONTRACT §8.3's white-label rule)."""

    id: str = Field(max_length=64)
    label: str = Field(default="", max_length=120)
    kind: str = Field(default="", max_length=32)
    provider: str = Field(default="", max_length=64)
    version: int = 1
    created_at: int = 0
    revoked_at: int = 0


class BindingOut(ApiModel):
    id: str = Field(default="", max_length=64)
    binding_kind: str = Field(default="cloud_api", max_length=16)
    account_ref: str = Field(default="", max_length=120)
    phone_number_ref: str = Field(default="", max_length=120)
    phone_tail: str | None = Field(default=None, max_length=4)
    display_name: str = Field(default="", max_length=200)
    verified_business: bool = False
    limit_tier: str = Field(default="", max_length=24)
    limit_daily: int | None = None
    quality_rating: str = Field(default="", max_length=12)
    status: str = Field(default="pending", max_length=16)
    credential_ref: str = Field(default="", max_length=64)
    webhook_state: str = Field(default="unverified", max_length=16)
    last_error_code: str = Field(default="", max_length=48)
    connected_at: int = 0
    disconnected_at: int = 0
    created_at: int = 0
    updated_at: int = 0
    #: The number this lane could verify, and why it could not. `phone_e164` is deliberately absent
    #: from the model: the schema stores it, the console shows `phone_tail`, and a full MSISDN has no
    #: reason to travel to a browser.
    verification: str = Field(default="", max_length=160)


class ConnectFlowOut(ApiModel):
    capability: CapabilityName
    state: FlowState
    flow_id: str = Field(default="", max_length=64)
    started_at: int = 0
    expires_at: int = 0
    bound_label: str = Field(default="", max_length=200)
    credential_id: str = Field(default="", max_length=64)
    failure_code: str = Field(default="", max_length=48)


class HandoffOut(ApiModel):
    """Whether a browser handoff URL exists for this flow, and what is missing when it does not.

    This is the seam CONTRACT §8.3 describes: the API stores and verifies the handshake, and the
    provider's own consent screen is reached through the adapter module — which this lane does not
    build, because the Tap Law forbids opening an outbound provider connection from a route.
    """

    available: bool = False
    missing: str = Field(default="", max_length=300)
    next_step: str = Field(default="", max_length=300)


class ConnectCapabilityOut(ApiModel):
    capability: CapabilityName
    connected: bool = False
    implemented: bool = True
    state: FlowState | None = None
    flow: ConnectFlowOut | None = None
    credential: CredentialPublic | None = None


class ConnectStateOut(ApiModel):
    org8: str = Field(default="", max_length=8)
    capabilities: list[ConnectCapabilityOut] = Field(default_factory=list)
    binding: BindingOut | None = None


class ConnectStartOut(ApiModel):
    capability: CapabilityName
    state: FlowState
    flow_id: str = Field(default="", max_length=64)
    callback_url: str = Field(default="", max_length=300)
    redirect_after: str = Field(default="", max_length=500)
    #: The hosted onboarding URL to send the founder's browser to when a connector adapter is
    #: configured. Empty = no adapter (staged only). Never a secret and never a provider brand name.
    authorize_url: str = Field(default="", max_length=2000)
    expires_in: int = 0
    stored: list[str] = Field(default_factory=list)
    handoff: HandoffOut = Field(default_factory=HandoffOut)


class ConnectCallbackIn(ApiModel):
    """The completed handshake. `secret` is the only field on this entire surface that carries
    credential material, it goes straight into the envelope, and no response ever repeats it."""

    state: str = Field(pattern=STATE_RE, max_length=64)
    secret: str = Field(min_length=8, max_length=3000)
    label: str = Field(default="", max_length=120)
    account_ref: str = Field(default="", max_length=120)
    phone_number_ref: str = Field(default="", max_length=120)
    display_name: str = Field(default="", max_length=200)


class ConnectCallbackOut(ApiModel):
    capability: CapabilityName
    state: FlowState
    credential: CredentialPublic
    binding: BindingOut | None = None
    pending: list[str] = Field(default_factory=list)


class ConnectRevokeOut(ApiModel):
    capability: CapabilityName
    revoked: bool
    credential_id: str = Field(default="", max_length=64)
    bindings_disconnected: int = 0
    note: str = Field(default="", max_length=300)


class BindingClaimIn(ApiModel):
    """The refs the owner can actually see in the provider's console. No phone number field exists on
    purpose: a number this lane cannot verify would become a `connected` row the DDL forbids."""

    account_ref: str = Field(min_length=1, max_length=120)
    phone_number_ref: str = Field(default="", max_length=120)
    display_name: str = Field(default="", max_length=200)
    binding_kind: Literal["cloud_api", "embedded_signup", "bsp_hosted", "onprem_gateway"] = "cloud_api"


class TemplateOut(ApiModel):
    id: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=120)
    language: str = Field(default="en", max_length=16)
    category: str = Field(default="", max_length=24)
    status: TemplateStatus = "draft"
    rejection_reason: str | None = Field(default=None, max_length=400)
    variable_count: int = 0
    body_hash: str = Field(default="", max_length=64)
    body_preview: str | None = Field(default=None, max_length=700)
    remote_ref: str = Field(default="", max_length=120)
    last_synced_at: int = 0


class TemplateListOut(ApiModel):
    items: list[TemplateOut] = Field(default_factory=list)
    source: str = Field(default="mirror", max_length=40)
    writable: bool = False
    note: str = Field(default="", max_length=300)


class OutreachPreviewIn(ApiModel):
    entity_id: str = Field(pattern=ID_PATTERN, max_length=64)
    template_name: str = Field(pattern=REF_NAME, max_length=120)
    language: str = Field(pattern=REF_LANG, default="en", max_length=16)
    variables: list[str] = Field(default_factory=list, max_length=8)
    campaign_id: str | None = Field(default=None, pattern=ID_PATTERN, max_length=64)


class OutreachSendIn(OutreachPreviewIn):
    note: str = Field(default="", max_length=400)


class PolicyOut(ApiModel):
    allowed: bool
    refusals: list[RefusalOut] = Field(default_factory=list)
    budget: dict[str, Any] = Field(default_factory=dict)
    clock: dict[str, Any] = Field(default_factory=dict)
    next_allowed_at: int | None = None


class ConsentOut(ApiModel):
    entity_id: str = Field(default="", max_length=64)
    channel: str = Field(default="whatsapp", max_length=16)
    state: str = Field(default="unknown", max_length=16)
    has_permission: bool = False
    source: str = Field(default="", max_length=32)
    proof_text: str | None = Field(default=None, max_length=500)
    proof_hash: str = Field(default="", max_length=64)
    target_tail: str | None = Field(default=None, max_length=4)
    granted_at: int = 0
    withdrawn_at: int = 0


class GrantOut(ApiModel):
    """Exactly what a tap would authorise. The owner approves this digest and nothing else."""

    action: str = Field(default="", max_length=64)
    method: str = Field(default="POST", max_length=8)
    path: str = Field(default="", max_length=200)
    lane: str = Field(default="official", max_length=16)
    body_sha256: str = Field(default="", max_length=64)
    canonical_body: dict[str, Any] = Field(default_factory=dict)
    expires_in: int = 0


class OutreachPreviewOut(ApiModel):
    target: dict[str, Any] = Field(default_factory=dict)
    template: TemplateOut | None = None
    render: str = Field(default="", max_length=700)
    consent: ConsentOut | None = None
    binding: BindingOut | None = None
    grant: GrantOut
    policy: PolicyOut
    staged: bool = False
    sends: bool = False


class OutreachStagedOut(ApiModel):
    """The 202 answer. A tap id, the digest it grants, and where to ask about it — and no claim of
    any delivery, because nothing has been sent and this process never will."""

    tap_id: str = Field(pattern=ID_PATTERN, max_length=64)
    state: Literal["staged"] = "staged"
    status_url: str = Field(default="", max_length=200)
    body_sha256: str = Field(default="", max_length=64)
    action: str = Field(default="", max_length=64)
    path: str = Field(default="", max_length=200)
    expires_at: int = 0
    reused: bool = False
    sends: bool = False
    next: str = Field(default="", max_length=300)
    policy: PolicyOut


class StagedTapOut(ApiModel):
    tap_id: str = Field(default="", max_length=64)
    status: str = Field(default="", max_length=16)
    action: str = Field(default="", max_length=64)
    lane: str = Field(default="", max_length=16)
    path: str = Field(default="", max_length=200)
    body_sha256: str = Field(default="", max_length=64)
    staged_at: int = 0
    expires_at: int = 0
    consumed_at: int = 0
    approved_by: str = Field(default="", max_length=64)
    result_ref: str = Field(default="", max_length=280)
    executed_by: str = Field(default="worker", max_length=16)
    sends: bool = False
    receipt: None = None
    note: str = Field(default="", max_length=300)


class MessageOut(ApiModel):
    id: str = Field(default="", max_length=64)
    direction: str = Field(default="out", max_length=8)
    channel: str = Field(default="whatsapp", max_length=16)
    status: str = Field(default="", max_length=24)
    to_preview: str = Field(default="", max_length=160)
    template_name: str = Field(default="", max_length=120)
    body_hash: str = Field(default="", max_length=64)
    tap_id: str = Field(default="", max_length=64)
    tapped_by: str = Field(default="", max_length=64)
    tap_body_hash: str = Field(default="", max_length=64)
    failure_code: str = Field(default="", max_length=48)
    provider_message_id: str = Field(default="", max_length=191)
    queued_at: int = 0
    sent_at: int = 0
    text: None = None
    text_note: str = Field(default="", max_length=200)


class EventOut(ApiModel):
    id: str = Field(default="", max_length=64)
    message_id: str = Field(default="", max_length=64)
    event_type: str = Field(default="", max_length=16)
    provider_message_id: str = Field(default="", max_length=191)
    sequence: int = 0
    occurred_at: int = 0
    received_at: int = 0


class ConversationOut(ApiModel):
    id: str = Field(default="", max_length=64)
    entity_id: str = Field(default="", max_length=64)
    channel: str = Field(default="whatsapp", max_length=16)
    binding_id: str = Field(default="", max_length=64)
    status: ConversationStatus = "open"
    unread_count: int = 0
    assigned_to: str = Field(default="", max_length=64)
    last_inbound_at: int = 0
    last_outbound_at: int = 0
    last_activity_at: int = 0
    closed_at: int = 0
    window_expires_at: int = 0
    created_at: int = 0


class InboxOut(ApiModel):
    items: list[ConversationOut] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0
    unread_total: int = 0
    status_source: str = Field(default="conversations", max_length=40)


class ConversationDetailOut(ApiModel):
    conversation: ConversationOut
    messages: list[MessageOut] = Field(default_factory=list)
    events: list[EventOut] = Field(default_factory=list)


class ConversationPatchIn(ApiModel):
    """Conversation status, and nothing else. The DDL's own five values are the whole vocabulary."""

    status: ConversationStatus


class ConversationReplyIn(ApiModel):
    text: str = Field(min_length=1, max_length=4096)
    note: str = Field(default="", max_length=400)
