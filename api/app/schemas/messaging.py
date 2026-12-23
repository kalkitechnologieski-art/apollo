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

import re
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator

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
#: E.164 as a caller may type it: optional '+', no leading zero, 8-15 digits total. The router
#: normalises through `wa_verifier.normalize_e164` before anything is stored; this is only shape.
PHONE_PATTERN = r"^\+?[1-9][0-9]{7,14}$"
#: One template substitution. Bounded because the tap digest is over these bytes and the rendered
#: body is capped at 700: a 1 MB variable is a body nobody can review.
VariableText = Annotated[str, Field(min_length=1, max_length=300)]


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


class BindingStateOut(ApiModel):
    """The console's one read for the messaging lane: masked account, credential metadata, caps.

    `BindingOut` deliberately has no `phone_e164` field and `CredentialPublic` has no ciphertext
    field, so the token can not be in this response even by accident.
    """

    binding: BindingOut | None = None
    credential: CredentialPublic | None = None
    caps: dict[str, Any] = Field(default_factory=dict)
    templates: dict[str, int] = Field(default_factory=dict)
    note: str = Field(default="", max_length=300)


class BindingWriteIn(ApiModel):
    """Create/update the org's sending account.

    The secret, when one is supplied, is a `SecretStr` so a repr or an access log of the model shows
    `**********`, and the handler seals it with `CredentialVault` before any row is written. The
    response never repeats it.
    """

    account_ref: str = Field(min_length=1, max_length=120)
    phone_number_ref: str = Field(default="", max_length=120)
    display_name: str = Field(default="", max_length=200)
    binding_kind: Literal["cloud_api", "embedded_signup", "bsp_hosted", "onprem_gateway"] = "cloud_api"
    phone: str | None = Field(default=None, pattern=PHONE_PATTERN, max_length=20)
    limit_tier: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,24}$")
    label: str = Field(default="", max_length=120)
    credential: SecretStr | None = None
    webhook_state: Literal["unverified", "verified", "failing"] | None = None

    @field_validator("phone", mode="before")
    @classmethod
    def _phone_normalise(cls, value: str | None) -> str | None:
        """A console user pastes what the provider shows: `+91 98765 43210`. Strip the display
        punctuation, then let the E.164 pattern be strict about what remains."""
        if value is None:
            return None
        return re.sub(r"[\s()\-.]", "", str(value))

    @field_validator("account_ref", "phone_number_ref", "display_name", "label")
    @classmethod
    def _printable(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("field must not contain control characters")
        return value

    @field_validator("credential")
    @classmethod
    def _credential_shape(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if not 8 <= len(raw) <= 3000 or any(ord(ch) < 32 for ch in raw):
            raise ValueError("credential must be 8-3000 printable characters")
        return value


class BindingDeleteOut(ApiModel):
    disconnected: bool = False
    binding_id: str = Field(default="", max_length=64)
    credential_id: str = Field(default="", max_length=64)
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
    #: Positional substitutions for {{1}}, {{2}}, ... The count must equal the mirror's
    #: `variable_count`; the policy gate refuses a mismatch rather than sending a message with a hole.
    variables: list[VariableText] = Field(default_factory=list, max_length=8)
    campaign_id: str | None = Field(default=None, pattern=ID_PATTERN, max_length=64)

    @field_validator("variables")
    @classmethod
    def _variables_printable(cls, values: list[str]) -> list[str]:
        """A control character in a substitution is a second line the owner never approved."""
        for value in values:
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError("template variables must not contain control characters")
        return values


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
    #: sha256 of `render` exactly as returned. The owner can re-hash what they were shown, and the
    #: value is stable across calls because nothing in it depends on row order or the clock.
    render_sha256: str = Field(default="", max_length=64)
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
    state: Literal["staged", "dispatched"] = "staged"
    status_url: str = Field(default="", max_length=200)
    body_sha256: str = Field(default="", max_length=64)
    action: str = Field(default="", max_length=64)
    path: str = Field(default="", max_length=200)
    expires_at: int = 0
    reused: bool = False
    sends: bool = False
    next: str = Field(default="", max_length=300)
    #: Set only on the `dispatched` branch: the tap was approved and consumed, and a worker job is
    #: the only thing that may act on it. Empty on the staged answer, which is the normal one.
    job_id: str = Field(default="", max_length=64)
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


class MessagePageOut(ApiModel):
    """A cursor page of the thread's event feed (`message_events`), oldest first.

    Events, not `message_log`: the receipt stream is what the thread renders live, it carries the
    inbound replies (`event_type='received'`) and the delivery states, and its `(occurred_at, id)` is
    the stable order a client can resume from. Message bodies are not stored in this schema, so the
    page never pretends to carry one.
    """

    items: list["EventOut"] = Field(default_factory=list)
    limit: int = 50
    next_cursor: str | None = Field(default=None, max_length=200)
    has_more: bool = False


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
    """One cursor page of threads. `offset` stays for clients that never learned the cursor; the
    cursor is `(last_activity_at, id)` descending and `next_cursor` is absent on the last page."""

    items: list[ConversationOut] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0
    unread_total: int = 0
    status_source: str = Field(default="conversations", max_length=40)
    next_cursor: str | None = Field(default=None, max_length=200)
    has_more: bool = False


class ConversationDetailOut(ApiModel):
    conversation: ConversationOut
    messages: list[MessageOut] = Field(default_factory=list)
    events: list[EventOut] = Field(default_factory=list)


class ConversationPatchIn(ApiModel):
    """The inbox's whole write vocabulary: state, staffing and the read receipt.

    Every field is optional, but at least one must be present, and the inherited
    ``extra="forbid"`` is the allowlist: a body naming ``unread_count``, ``entity_id`` or ``org_id``
    is refused before any statement runs. ``assigned_to=null`` is meaningful (unassign) and is
    distinguished from an absent field by ``model_fields_set``.
    """

    status: ConversationStatus | None = None
    assigned_to: str | None = Field(default=None, pattern=ID_PATTERN, max_length=64)
    read: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "ConversationPatchIn":
        if not self.model_fields_set:
            raise ValueError("name at least one of status, assigned_to, read")
        return self


class ConversationReplyIn(ApiModel):
    text: str = Field(min_length=1, max_length=4096)
    note: str = Field(default="", max_length=400)
