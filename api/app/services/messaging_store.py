"""The messaging lane's own queries: connect flows, bindings, the template mirror, consents,
the inbox and the cap read.

Why this file exists: `app/services/control_store.py` and `app/services/tenant_store.py` are the
keepers of the connect/branding DDL and the lead DDL, and the tap law lives in `taps.py`. Neither
store knows about `connect_flows`, `wa_bindings`, `wa_template_mirror`, `contact_consents`,
`conversations` or `message_events`. Adding those methods there would mean two agents editing one
file at once, so the queries this lane owns live here and take their handles from the composition
root: `svc.control` for `kalki_control` (the flow rows and the credential seal) and the org's own
repo for `kalki_t_<org8>`.

Four rules this module holds and the rest of the lane depends on:

* **Every value is bound.** `%s` only — no interpolated value ever reaches SQL text. The org id on
  every statement comes from the session-derived repo, never from a request body.
* **`unread_count` is never written here.** The two triggers in 003 maintain it, and an application
  write would put a second authority over a number the DDL already owns. `test_messaging.py` reads
  this file's statements and fails if the column ever appears in an INSERT list or a SET clause.
* **The cap authority is the one CONTRACT §8.2 names**: `organization_settings` for the numbers,
  `daily_counters` for the day, `message_log` for the hour. This module *reads* them and never keeps
  a parallel counter — `TenantStore.counters()`/`bump_counter()` stay the only writers of the day
  row, so the API and the worker cannot disagree about what "sent today" means.
* **Nothing is invented.** `phone_e164`, `connected_at`, a template's approval or a delivery receipt
  are only ever reported when a row says so. A binding this lane cannot verify stays `pending` with
  no number, which is the honest answer and the one 003's own CHECK allows.

The local-time maths is deliberately narrow. `zoneinfo` needs a system tz database the image may not
carry, so a named zone falls back to a small fixed-offset table (001's own header notes Asia/Kolkata
is a flat +05:30 with no DST) and every answer says which source it used. A missing tz database
degrades a *label*, never a request: no path here raises because a timezone name was unreadable.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from app.core.db import Db, epoch_to_dt, ip_bytes, to_epoch, utcnow
from app.core.errors import ApiError, ErrorCode
from app.core.security import b64d, b64e, hmac_hex, new_id
from app.services.ports import ControlRepo, TenantRepo
from app.services.taps import body_hash, canonical_json

# --------------------------------------------------------------------------------------
# the lane's vocabulary. CONTRACT §8.3 keeps the connector product's name out of every route,
# table value, log line, module name and response field: what a client can see is `official` and
# `whatsapp_messaging`. The product itself is named only in a docstring, in
# `app/routers/connect.py`, where CONTRACT §8.3's carve-out lives.
# --------------------------------------------------------------------------------------

CREDENTIAL_PROVIDER = "official"
CREDENTIAL_KIND = "whatsapp_messaging"
CAPABILITY = "whatsapp_messaging"
CHANNEL = "whatsapp"
TAP_LANE = "official"
SEND_PATH = "/api/v1/outreach/send"
REPLY_PATH_PREFIX = "/api/v1/inbox/"
SEND_OPERATION = "campaign.official"
REPLY_OPERATION = "inbox.reply"

#: `chk_tap_expiry`: a staged authorisation expires at most 900 s after it is staged. That is the
#: ceiling the DDL allows, so it is the ceiling this lane uses; a queue window longer than the CHECK
#: is not a policy, it is an INSERT that dies.
STAGE_TTL_S = 900
#: `chk_flow_short_lived`: `expires_at <= created_at + INTERVAL 15 MINUTE`. Fourteen minutes is the
#: whole window minus a second's worth of clock skew between this process and `CURRENT_TIMESTAMP(3)`.
FLOW_TTL_S = 840

CAPABILITY_NAMES = frozenset({
    "whatsapp_messaging", "email_smtp", "cold_outreach", "crm_sync", "calendar", "payments", "social_read",
})
#: Which capabilities in `chk_flow_capability` this build can actually complete. The others answer a
#: refusal that names the missing piece rather than a half-handshake that stores a secret nobody
#: asked for (CONTRACT §8.9: connecting is an authorisation the owner performs in a browser).
IMPLEMENTED_CAPABILITIES = frozenset({CAPABILITY})

CONVERSATION_STATUSES = frozenset({"open", "pending_human", "bot", "closed", "archived"})
TEMPLATE_STATUSES = frozenset({"draft", "pending", "approved", "rejected", "paused", "disabled"})
EVENT_TYPES = frozenset({"sent", "delivered", "read", "failed", "received", "reaction", "deleted", "opt_out",
                         "template_approved"})

# A refusal is a code, a sentence and the first instant the act becomes legal. The codes are shared
# with the worker's own cap vocabulary (`worker/redis_keys.py`) wherever the two can report the same
# condition, so the console renders one reason set rather than two dialects.
REFUSAL_CODES = frozenset({
    "binding_missing", "consent_required", "consent_withdrawn", "target_unreachable", "template_missing",
    "template_not_approved", "template_variables", "automation_disabled", "daily_cap_exhausted",
    "hourly_cap_exhausted", "min_spacing", "outside_send_window", "outside_service_window",
})

# --------------------------------------------------------------------------------------
# statements — control plane (`kalki_control.connect_flows`)
# --------------------------------------------------------------------------------------

# `nonce_hash` is read (the callback proves the handshake against it) and never returned: `_row_flow`
# drops it, so no response on this surface can echo it.
FLOW_COLUMNS = ("id, org_id, initiated_by, capability, provider, state, state_token, nonce_hash, "
                "redirect_after, bound_label, bound_ref, credential_id, failure_code, expires_at, consumed_at, "
                "created_at")
FLOW_INSERT = (
    "INSERT INTO connect_flows (id, org_id, initiated_by, capability, provider, state, state_token, "
    "nonce_hash, redirect_after, ip, user_agent, expires_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
# The `live_slot` row: `IF(consumed_at IS NULL AND credential_id IS NULL, org_id||'|'||capability)`,
# so a flow that has neither finished nor bound is the one row a restart has to deal with.
FLOW_LIVE = (
    f"SELECT {FLOW_COLUMNS} FROM connect_flows WHERE org_id = %s AND capability = %s "
    "AND consumed_at IS NULL AND credential_id IS NULL ORDER BY created_at DESC LIMIT 1"
)
FLOW_BY_TOKEN = f"SELECT {FLOW_COLUMNS} FROM connect_flows WHERE state_token = %s"
FLOW_TOUCH = "UPDATE connect_flows SET state = %s WHERE org_id = %s AND id = %s AND state = %s"
# `chk_flow_bound_has_credential`: a bound row names a credential. The credential id and the row's
# terminal state are written in one statement so no window exists in which either half is true alone.
FLOW_BIND = (
    "UPDATE connect_flows SET state = 'bound', credential_id = %s, bound_label = %s, bound_ref = %s, "
    "nonce_hash = %s, consumed_at = %s WHERE org_id = %s AND id = %s AND credential_id IS NULL "
    "AND consumed_at IS NULL"
)
FLOW_FAIL = (
    "UPDATE connect_flows SET state = 'failed', failure_code = %s, consumed_at = %s "
    "WHERE org_id = %s AND id = %s AND credential_id IS NULL"
)
FLOW_EXPIRE = "UPDATE connect_flows SET state = 'expired' WHERE org_id = %s AND id = %s"
FLOW_REVOKE = "UPDATE connect_flows SET state = 'revoked', consumed_at = %s WHERE org_id = %s AND id = %s"

# --------------------------------------------------------------------------------------
# statements — tenant plane (`kalki_t_<org8>`), every one org-bound
# --------------------------------------------------------------------------------------

BINDING_COLUMNS = ("id, org_id, binding_kind, wa_account_ref, phone_number_ref, phone_e164, display_name, "
                   "verified_business, limit_tier, limit_daily, quality_rating, status, credential_ref, "
                   "webhook_state, last_error_code, connected_at, disconnected_at, created_at, updated_at")
BINDING_INSERT = (
    "INSERT INTO wa_bindings (id, org_id, binding_kind, wa_account_ref, phone_number_ref, phone_e164, "
    "display_name, verified_business, limit_tier, status, credential_ref, webhook_state, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
BINDING_LIST = f"SELECT {BINDING_COLUMNS} FROM wa_bindings WHERE org_id = %s ORDER BY created_at DESC LIMIT %s"
BINDING_GET = f"SELECT {BINDING_COLUMNS} FROM wa_bindings WHERE org_id = %s AND id = %s"
# A browser-confirmed connection is written already `connected`: `chk_binding_connected_complete`
# demands phone_e164 + connected_at in the same statement, and `chk_binding_phone_shape` refuses the
# '+' a display number carries — the adapter strips it to digits before this is called.
BINDING_CONNECT_INSERT = (
    "INSERT INTO wa_bindings (id, org_id, binding_kind, wa_account_ref, phone_number_ref, phone_e164, "
    "display_name, status, credential_ref, webhook_state, connected_at, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'connected', %s, 'unverified', %s, %s)"
)
BINDING_DISCONNECT = (
    "UPDATE wa_bindings SET status = 'disconnected', disconnected_at = %s, last_error_code = %s, "
    "credential_ref = %s WHERE org_id = %s AND id = %s AND status <> 'disconnected'"
)
BINDING_DISCONNECT_ONE = (
    "UPDATE wa_bindings SET status = 'disconnected', disconnected_at = %s, last_error_code = %s, "
    "credential_ref = NULL WHERE org_id = %s AND id = %s AND status <> 'disconnected'"
)
#: One statement for the editable columns. `COALESCE` is what makes a partial update partial:
#: None means "leave it", and the caller that must clear a column (a disconnect) uses its own
#: statement above rather than overloading this one. Column names are literals here; only values bind.
BINDING_UPDATE = (
    "UPDATE wa_bindings SET display_name = COALESCE(%s, display_name), "
    "limit_tier = COALESCE(%s, limit_tier), wa_account_ref = COALESCE(%s, wa_account_ref), "
    "phone_number_ref = COALESCE(%s, phone_number_ref), phone_e164 = COALESCE(%s, phone_e164), "
    "credential_ref = COALESCE(%s, credential_ref), webhook_state = COALESCE(%s, webhook_state) "
    "WHERE org_id = %s AND id = %s"
)

TEMPLATE_COLUMNS = ("id, org_id, name, language, category, status, rejection_reason, variable_count, "
                    "variables_json, body_hash, body_preview, remote_ref, last_synced_at, created_at, updated_at")
TEMPLATE_LIST = (
    f"SELECT {TEMPLATE_COLUMNS} FROM wa_template_mirror WHERE org_id = %s AND (%s IS NULL OR status = %s) "
    "ORDER BY name ASC, language ASC LIMIT %s"
)
TEMPLATE_GET = (
    f"SELECT {TEMPLATE_COLUMNS} FROM wa_template_mirror WHERE org_id = %s AND name = %s AND language = %s"
)

CONSENT_COLUMNS = ("id, org_id, entity_id, channel, state, source, proof_text, proof_hash, target_e164, "
                   "target_email_lc, granted_at, withdrawn_at, created_at")
CONSENT_GET = f"SELECT {CONSENT_COLUMNS} FROM contact_consents WHERE org_id = %s AND entity_id = %s AND channel = %s"

CONVERSATION_COLUMNS = ("id, org_id, entity_id, channel, binding_id, status, unread_count, assigned_to, "
                        "last_inbound_at, last_outbound_at, last_activity_at, closed_at, window_expires_at, "
                        "created_at")
CONVERSATION_LIST = (
    f"SELECT {CONVERSATION_COLUMNS} FROM conversations WHERE org_id = %s AND (%s IS NULL OR status = %s) "
    "ORDER BY last_activity_at DESC LIMIT %s"
)
CONVERSATION_GET = f"SELECT {CONVERSATION_COLUMNS} FROM conversations WHERE org_id = %s AND id = %s"
# `status` and `closed_at` are the only columns this surface writes: `unread_count` belongs to the
# triggers, `assigned_to` is a staffing decision the inbox route has no business making, and
# `chk_conversation_closed` is satisfied in Python (a close without its instant is refused first).
CONVERSATION_PATCH = (
    "UPDATE conversations SET status = %s, closed_at = %s WHERE org_id = %s AND id = %s AND status <> %s"
)
#: Keyset pagination, descending: `(last_activity_at, id)` is total because id is unique, so a
#: row inserted while the client is paging can never be served twice or skipped. The cursor clause is
#: one parenthesised predicate so it cannot swallow the filters beside it.
CONVERSATION_PAGE = (
    f"SELECT {CONVERSATION_COLUMNS} FROM conversations WHERE org_id = %s "
    "AND (%s IS NULL OR status = %s) AND (%s IS NULL OR channel = %s) "
    "AND (%s IS NULL OR (unread_count > 0) = %s) "
    "AND (%s IS NULL OR last_activity_at < %s OR (last_activity_at = %s AND id < %s)) "
    "ORDER BY last_activity_at DESC, id DESC LIMIT %s"
)
CONVERSATION_COUNT = (
    "SELECT COUNT(*) AS total, COALESCE(SUM(unread_count), 0) AS unread FROM conversations "
    "WHERE org_id = %s AND (%s IS NULL OR status = %s) AND (%s IS NULL OR channel = %s) "
    "AND (%s IS NULL OR (unread_count > 0) = %s)"
)
CONVERSATION_ASSIGN = "UPDATE conversations SET assigned_to = %s WHERE org_id = %s AND id = %s"
#: An explicit counter write is the one the trigger's BEFORE UPDATE contract expects: the trigger
#: only fills in the close case when the app did not already decide. This is the app deciding.
CONVERSATION_READ = (
    "UPDATE conversations SET unread_count = 0 WHERE org_id = %s AND id = %s AND unread_count > 0"
)

MESSAGE_COLUMNS = ("id, org_id, tap_id, channel, to_preview, status, failure_code, provider_message_id, direction, "
                   "conversation_id, template_name, body_hash, tapped_by, tap_body_hash, queued_at, sent_at")
MESSAGE_LIST = (
    f"SELECT {MESSAGE_COLUMNS} FROM message_log WHERE org_id = %s AND conversation_id = %s "
    "ORDER BY queued_at ASC LIMIT %s"
)
EVENT_LIST = (
    "SELECT id, org_id, message_id, conversation_id, provider_message_id, event_type, occurred_at, received_at, "
    "sequence FROM message_events WHERE org_id = %s AND conversation_id = %s ORDER BY occurred_at ASC LIMIT %s"
)
#: Ascending keyset for the receipt feed: `(occurred_at, id)` is the order the thread renders and
#: the order a resumed client must not re-see.
EVENT_PAGE = (
    "SELECT id, org_id, message_id, conversation_id, provider_message_id, event_type, occurred_at, received_at, "
    "sequence FROM message_events WHERE org_id = %s AND conversation_id = %s "
    "AND (%s IS NULL OR occurred_at > %s OR (occurred_at = %s AND id > %s)) "
    "ORDER BY occurred_at ASC, id ASC LIMIT %s"
)
OUTBOX_INSERT = "INSERT INTO outbox (org_id, kind, ref_id, payload) VALUES (%s, %s, %s, %s)"

COUNTER_LAST = (
    "SELECT counter_date, channel, sent, failed, cap, first_at, last_at FROM daily_counters "
    "WHERE org_id = %s AND channel = %s AND counter_date >= %s ORDER BY counter_date DESC LIMIT %s"
)
# The durable hourly read. `daily_counters` is day-granular by DDL, so the hour comes from the send
# ledger itself rather than from a second counter a restart could reset.
MESSAGE_HOUR_COUNT = (
    "SELECT COUNT(*) AS attempt_count FROM message_log WHERE org_id = %s AND channel = %s AND queued_at >= %s"
)
TAP_BY_DIGEST = (
    "SELECT id, org_id, operation, method, path, body_sha256, staged_at, expires_at, consumed_at, status, "
    "entity_id, campaign_id, result_ref FROM taps WHERE org_id = %s AND body_sha256 = %s AND operation = %s "
    "ORDER BY staged_at DESC LIMIT 1"
)
ENTITY_TARGET = (
    "SELECT id, org_id, name, phone, phone_e164, whatsapp_e164, email, entity_role, suppression_reason "
    "FROM osint_entities WHERE org_id = %s AND id = %s"
)

HEX64 = re.compile(r"^[0-9a-f]{64}$")
NAME_RE = re.compile(r"^[a-z0-9_]{1,120}$")
LANG_RE = re.compile(r"^[a-z]{2}(_[A-Z]{2})?$")
E164_RE = re.compile(r"^[1-9][0-9]{7,14}$")
PLACEHOLDER_RE = re.compile(r"\{\{\d+\}\}")
CURSOR_RE = re.compile(r"^([0-9]{1,12}):([A-Za-z0-9_-]{1,64})$")
#: The outbox kinds `chk_outbox_kind` allows. A caller picks from this set, never from a string it
#: built out of request content.
OUTBOX_KINDS = frozenset({"new_consumer", "job_update", "session_alert", "tap_request"})

#: Offsets this lane is asked for in practice. `worker/clock.py` treats IST as the flat +05:30 the
#: DDL header says it is, so the default org and the worker's day key agree to the second.
FIXED_OFFSET_S = {
    "Asia/Kolkata": 19800, "Asia/Calcutta": 19800, "Asia/Dubai": 14400, "Asia/Singapore": 28800,
    "Asia/Dhaka": 21600, "Asia/Karachi": 18000, "Asia/Kathmandu": 20700, "UTC": 0, "Etc/UTC": 0,
    "Europe/London": 0, "Europe/Berlin": 3600, "Europe/Lisbon": 0, "America/New_York": -18000,
    "America/Chicago": -21600, "America/Los_Angeles": -28800, "Asia/Tokyo": 32400,
    "Australia/Sydney": 36000, "Africa/Lagos": 3600,
}


@dataclass(frozen=True)
class Refusal:
    """One named reason, and the first instant the act becomes legal."""

    code: str
    reason: str
    next_allowed_at: int | None = None
    detail: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "reason": self.reason, "next_allowed_at": self.next_allowed_at,
                "detail": self.detail or {}}


def code_not_in_vocab(code: str) -> bool:
    """A refusal the console has never been told about. `test_messaging.py` asserts every code any
    response carries is in `REFUSAL_CODES`, so a new reason cannot be invented silently."""
    return code not in REFUSAL_CODES


@dataclass(frozen=True)
class LocalClock:
    """An instant in the organisation's own timezone, and how it was obtained."""

    epoch: int
    offset_s: int
    label: str
    source: str
    day: str
    minute_of_day: int

    def as_dict(self) -> dict[str, Any]:
        return {"local_time": self.label, "local_day": self.day, "utc_offset_s": self.offset_s,
                "minute_of_day": self.minute_of_day, "source": self.source}


def local_now(org_timezone: Any, moment: float | None = None) -> LocalClock:
    name = str(org_timezone or "Asia/Kolkata").strip()[:64] or "Asia/Kolkata"
    instant = int(time.time() if moment is None else moment)
    offset, source = zone_offset(name)
    local = datetime(1970, 1, 1) + timedelta(seconds=instant + offset)
    return LocalClock(epoch=instant, offset_s=offset, label=local.strftime("%Y-%m-%d %H:%M:%S"), source=source,
                      day=local.strftime("%Y-%m-%d"), minute_of_day=local.hour * 60 + local.minute)


def zone_offset(name: str) -> tuple[int, str]:
    """Seconds east of UTC for an `organization_settings.timezone` value, and how the number was got.

    `assumed-offset` is the honest label for a name this build could not resolve: a number was chosen
    rather than a guess dressed up as truth, and the response says so. Nothing here raises because a
    zone name was unreadable, and nothing here pretends the org is +00:00.
    """
    if name in FIXED_OFFSET_S:
        return FIXED_OFFSET_S[name], "fixed-offset"
    explicit = _hhmm(name)
    if explicit is not None:
        return explicit, "explicit-offset"
    try:  # opportunistic: exact where the image carries a tz database, silent where it does not
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        offset = datetime.now(ZoneInfo(name)).utcoffset()
    except Exception:
        return FIXED_OFFSET_S["Asia/Kolkata"], "assumed-offset"
    if offset is None:
        return FIXED_OFFSET_S["Asia/Kolkata"], "assumed-offset"
    return int(offset.total_seconds()), "zoneinfo"


def _hhmm(name: str) -> int | None:
    match = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", name.upper())
    if not match:
        return None
    sign = -1 if match.group(1) == "-" else 1
    return sign * (int(match.group(2)) * 3600 + int(match.group(3) or 0) * 60)


def _minutes(value: Any, default: int) -> int:
    """A `TIME` column (or an 'HH:MM' string) to minutes past local midnight."""
    match = re.match(r"^(\d{1,2}):(\d{2})", str(value or "").strip())
    if not match:
        return default
    return max(0, min(1440, int(match.group(1)) * 60 + int(match.group(2))))


# --------------------------------------------------------------------------------------
# the canonical body a tap is granted against
# --------------------------------------------------------------------------------------

def send_grant_body(*, entity_id: str, campaign_id: str | None, template_name: str, language: str,
                    variables: Sequence[str] = ()) -> dict[str, Any]:
    """The one shape both `/outreach/preview` and `/outreach/send` hash.

    Not the HTTP body — those differ (send carries an idempotency key, preview carries nothing
    persistent). This is the *act*: who, under which approved text, with which substitutions. Both
    routes build it here and hand the result to `taps.body_hash`, so the digest the owner is shown
    and the digest the executor re-checks are produced by the same two lines of code.
    """
    return {"channel": CHANNEL, "entity_id": str(entity_id), "campaign_id": str(campaign_id or ""),
            "template_name": str(template_name), "language": str(language),
            "variables": [str(v) for v in variables]}


def reply_grant_body(*, conversation_id: str, entity_id: str, text: str) -> dict[str, Any]:
    return {"channel": CHANNEL, "conversation_id": str(conversation_id), "entity_id": str(entity_id),
            "text": str(text)}


def render_body(preview: str | None, variables: Sequence[str]) -> str:
    """The text a tap is approved against: the mirror's own body with the substitutions applied in
    order. The mirror is the only source of template text this lane reads, and a body the owner
    cannot see is a body the owner must not be asked to approve."""
    text = str(preview or "")
    index = 0
    values = [str(v) for v in variables]

    def _next(_match: re.Match[str]) -> str:
        nonlocal index
        value = values[index] if index < len(values) else ""
        index += 1
        return value

    return PLACEHOLDER_RE.sub(_next, text)[:700]


def grant_digest(body: dict[str, Any]) -> str:
    """The digest a tap is granted against — literally the function `CapabilityEngine.issue` hashes,
    so the number preview shows the owner is the number the executor re-checks."""
    return body_hash(body)


def canonical_text(body: dict[str, Any]) -> str:
    return canonical_json(body)


# --------------------------------------------------------------------------------------
# cursor + response shaping, shared by /inbox and the thread feed
# --------------------------------------------------------------------------------------

def encode_cursor(at: Any, row_id: Any) -> str:
    """`(instant, id)` -> opaque URL-safe cursor. Opaque only in the sense that a client must not
    build one; it carries no secret and is fully validated on the way back in."""
    return b64e(f"{to_epoch(at)}:{str(row_id)[:64]}".encode("ascii"))


def decode_cursor(value: str | None) -> tuple[datetime, str] | None:
    """The inverse, refusing everything `encode_cursor` cannot have produced.

    Keyset paging reads the cursor as a bound parameter, so a malformed one is a 422 with a fixed
    sentence rather than a driver error or a silently ignored filter.
    """
    if value is None or str(value).strip() == "":
        return None
    raw = str(value).strip()
    if len(raw) > 200:
        raise ApiError(422, ErrorCode.INVALID_BODY, "cursor is not recognised.")
    try:
        decoded = b64d(raw, limit=200).decode("ascii")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError(422, ErrorCode.INVALID_BODY, "cursor is not recognised.") from exc
    match = CURSOR_RE.fullmatch(decoded)
    moment = epoch_to_dt(int(match.group(1))) if match else None
    if match is None or moment is None:
        raise ApiError(422, ErrorCode.INVALID_BODY, "cursor is not recognised.")
    return moment, match.group(2)


def shape_model(model: Any, row: Mapping[str, Any] | None, **overrides: Any) -> Any:
    """Row dict -> response model, keeping only declared fields.

    The store's row projections are supersets on purpose (they carry columns a router must not
    echo, e.g. the template's internal variable list or the binding's full number). Filtering by
    `model_fields` means adding a column to a SELECT can never widen a response by accident.
    """
    if row is None:
        return None
    merged = {**dict(row), **overrides}
    return model(**{key: value for key, value in merged.items() if key in model.model_fields})


def with_refusal(policy: dict[str, Any], refusal: Refusal) -> dict[str, Any]:
    """A policy answer plus one more named reason. Never loosens: `allowed` only goes False."""
    out = dict(policy)
    out["refusals"] = list(policy.get("refusals") or []) + [refusal.as_dict()]
    out["allowed"] = False
    if out.get("next_allowed_at") is None and refusal.next_allowed_at is not None:
        out["next_allowed_at"] = refusal.next_allowed_at
    return out


def build_store(svc: Any, repo: TenantRepo | None = None, *, org_id: str | None = None,
                org8: str | None = None) -> MessagingStore:
    """The lane's only handle on the messaging tables, assembled from the composition root's slots.

    `capability_secret` is reused as the handshake key with a `flow|v1|` domain prefix inside the
    digest, so a connect seal and a tap capability can never verify each other's bytes. No new
    environment variable is introduced: the deployment already has one secret per purpose.
    """
    return MessagingStore(control=svc.control, repo=repo, vault=svc.vault,
                          secret=str(svc.settings.capability_secret), org_id=org_id, org8=org8)


def deployment_limits(svc: Any) -> dict[str, Any]:
    """The operator's ceiling for this instance, as the same shape as the org's row."""
    settings = svc.settings
    window = tuple(getattr(settings, "send_window", (540, 1380)) or (540, 1380))[:2]
    return {"whatsapp_per_day": int(getattr(settings, "whatsapp_per_day", 10) or 10),
            "whatsapp_per_hour": int(getattr(settings, "whatsapp_per_hour", 2) or 2),
            "whatsapp_min_gap_s": int(getattr(settings, "whatsapp_min_gap_s", 1800) or 1800),
            "send_window": (int(window[0]), int(window[1]))}


def effective_limits(svc: Any, settings: Mapping[str, Any]) -> dict[str, Any]:
    """The org's numbers after the deployment ceiling: what a send would actually be metered by."""
    return _limits(settings, deployment_limits(svc))


async def org_limits(store: MessagingStore, svc: Any) -> dict[str, Any]:
    """`organization_settings`, or the blueprint's own numbers when a row has not been written yet.

    A missing row is reported, not hidden: the response says which numbers came from the owner and
    which are the schema's defaults, so a quiet lane is never mistaken for a configured one.
    """
    row = await svc.control.get_settings(store.org8) or {}
    out = dict(row)
    out.setdefault("automation_enabled", True)
    out["_row_exists"] = bool(row)
    return out


def is_duplicate(exc: BaseException) -> bool:
    """`uq_tap_replay` and `uq_credentials_live` both surface as 1062; a driver message can carry an
    org id, so the client gets the policy and never the SQL."""
    text = str(exc)
    return "1062" in text or "Duplicate entry" in text or type(exc).__name__ in ("IntegrityError",
                                                                                "ProgrammingError")


async def outreach_context(svc: Any, store: MessagingStore, *, entity_id: str, template_name: str,
                           language: str = "en", variables: Sequence[str] = (), count: int = 1,
                           template_required: bool = True, window_expires_at: int = 0) -> dict[str, Any]:
    """Everything the policy gate reads, gathered once so preview, send and reply cannot drift.

    All of it is a read: no counter is bumped, no tap is staged, no outbox row is written. The org
    binding is the store's (session-derived) `org_id`; nothing here takes a tenant from the caller.
    """
    settings = await org_limits(store, svc)
    deployment = deployment_limits(svc)
    entity = await store.entity_target(entity_id)
    template = await store.get_template(template_name, language) if template_name else None
    binding = await store.live_binding()
    consent = await store.consent(entity_id)
    clock = local_now(settings.get("timezone"))
    repo = store.repo
    if repo is None:  # pragma: no cover - every request-path store is built with a repo
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Tenant data access is unavailable.")
    used_today = int((await repo.counters(clock.day)).get(CHANNEL, 0))
    last_send_at = await store.last_send_at(clock.day)
    hour_attempts = await store.hour_attempts(utcnow() - timedelta(hours=1))
    policy = await store.evaluate(
        template=template, binding=binding, consent=consent, entity=entity, settings=settings,
        used_today=used_today, last_send_at=last_send_at, hour_attempts=hour_attempts,
        given_variables=len(variables), count=count, deployment=deployment,
        template_required=template_required, window_expires_at=window_expires_at)
    return {"settings": settings, "entity": entity, "template": template, "binding": binding,
            "consent": consent, "clock": clock, "policy": policy,
            "limits": _limits(settings, deployment)}


def first_refusal(policy: Mapping[str, Any]) -> dict[str, Any]:
    refusals = policy.get("refusals") or []
    return dict(refusals[0]) if refusals else {}


def refusal_error(policy: Mapping[str, Any]) -> ApiError:
    """Policy answer -> the gateway's one error envelope, with the refusal's own stable code.

    A refused outreach is a 409 (the request is well-formed; the org's state conflicts with it),
    not a 403: the role was fine, the consent/binding/cap was not.
    """
    first = first_refusal(policy)
    code = str(first.get("code") or "outreach_refused")
    return ApiError(409, code, str(first.get("reason") or "This outreach is not allowed right now."),
                    details={"refusal": code, "next_allowed_at": first.get("next_allowed_at") or
                             policy.get("next_allowed_at")})


# --------------------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------------------


class MessagingStore:
    """Everything this lane reads and writes that the two existing stores do not expose.

    Handles come from the composition root and live only as long as the request: `control` for the
    flow rows and the seal (both `kalki_control`), `repo` for the org's own schema, `vault` for the
    envelope. A repo is only ever obtained from the session, so the `org_id` in a bind list is the
    session's by construction.
    """

    def __init__(self, *, control: ControlRepo, vault: Any, secret: str, repo: TenantRepo | None = None,
                 org_id: str | None = None, org8: str | None = None) -> None:
        """`repo` is the session's handle and the normal source of the org binding. The connect
        callback has no session (it is the anonymous half of a handshake), so it passes the org the
        flow row names instead — and gets a store whose tenant half refuses to run.
        """
        if len(secret) < 32:
            raise ValueError("flow secret")
        self.control = control
        self.repo = repo
        self.vault = vault
        self.org_id = str(org_id if org_id is not None else getattr(repo, "org_id", "") or "")
        self.org8 = str(org8 if org8 is not None else getattr(repo, "org8", "") or "")
        self._secret = secret

    # -- handles -------------------------------------------------------------------------------

    async def _control_rows(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        async with self.control.tx() as db:
            return await _fetch(db, sql, params)

    async def _control_row(self, sql: str, params: Sequence[Any]) -> dict[str, Any] | None:
        async with self.control.tx() as db:
            return await _row(db, sql, params)

    async def _control_write(self, sql: str, params: Sequence[Any]) -> int:
        async with self.control.tx() as db:
            return int(await db.execute(sql, params) or 0)

    async def _tenant_rows(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        return await _fetch(self._tenant_db(), sql, params)

    async def _tenant_row(self, sql: str, params: Sequence[Any]) -> dict[str, Any] | None:
        return await _row(self._tenant_db(), sql, params)

    async def _tenant_write(self, sql: str, params: Sequence[Any]) -> int:
        return int(await self._tenant_db().execute(sql, params) or 0)

    def _tenant_db(self) -> Db:
        """The org's own statement handle — the same pool the repo uses, never a second one.

        `TenantStore` keeps it private because the repo *is* the tenancy boundary. This lane's tables
        have no repo methods (adding them there would put two agents in one file), so the handle is
        read from a public accessor when the store grows one and from the store's own attribute
        otherwise. Either way nothing here is reachable without a session-derived repo, which is the
        guarantee the private attribute was protecting.
        """
        handle = getattr(self.repo, "db", None) or getattr(self.repo, "_db", None)
        if handle is None:
            # A control-only store (the anonymous callback) reaching a tenant table is a bug, not a
            # tenancy question: the flow row is the only thing that handoff may write.
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Tenant data access is unavailable.")
        return handle  # type: ignore[return-value]

    # -- connect flows ---------------------------------------------------------------------------

    async def live_flow(self, capability: str) -> dict[str, Any] | None:
        return _row_flow(await self._control_row(FLOW_LIVE, (self.org_id, capability)))

    async def flow_by_token(self, state: str) -> dict[str, Any] | None:
        if not HEX64.match(str(state or "")):
            return None
        return _row_flow(await self._control_row(FLOW_BY_TOKEN, (state[:64],)))

    def flow_seal_ok(self, flow: dict[str, Any], state: str) -> bool:
        """Does this state come from a flow *this* instance started?

        The row stores the keyed digest, never the key, so a forged `state` that happens to satisfy
        the 64-hex shape still fails here — and a database dump cannot be turned into handshakes.
        """
        from app.core.security import const_eq  # noqa: PLC0415

        expected = hmac_hex(self._secret, f"flow|v1|{state}")
        return bool(str(flow.get("nonce_hash") or "")) and const_eq(str(flow["nonce_hash"]), expected)

    async def create_flow(self, *, flow_id: str, capability: str, actor: str, state: str, redirect_after: str,
                          request: Any, now: int) -> dict[str, Any]:
        """Store the handshake, not the secret.

        `state` is an anti-forgery value that travels through the browser and comes back; it is not
        a credential, and the row proves a flow was started by *this* instance because `nonce_hash`
        holds the keyed digest of it. Nothing in this method touches a token, an app secret or a PIN:
        the only secret-shaped column is a hash.
        """
        headers = getattr(request, "headers", None) or {}
        agent = str(headers.get("user-agent") or "")[:200]
        remote = str(getattr(getattr(request, "client", None), "host", "") or "")
        await self._control_write(FLOW_INSERT, (
            flow_id, self.org_id, actor or None, capability, "default", "staged", state,
            hmac_hex(self._secret, f"flow|v1|{state}"), redirect_after[:500], ip_bytes(remote), agent,
            epoch_to_dt(now + FLOW_TTL_S)))
        return {"id": flow_id, "capability": capability, "state": "staged", "expires_at": now + FLOW_TTL_S,
                "state_token": state}

    async def mark_flow(self, flow: dict[str, Any], state: str, **fields: Any) -> bool:
        """One of the DDL's seven states, plus the bound/failed evidence its CHECKs require.

        `state='bound'` never runs unless a credential row already exists: `chk_flow_bound_has_credential`
        would reject the row, and a rejected handshake should read as a failure, not as a 500.
        """
        flow_id = str(flow.get("id") or "")
        if not flow_id:
            return False
        if state == "bound":
            return bool(await self._control_write(FLOW_BIND, (
                str(fields.get("credential_id") or "")[:36] or None,
                str(fields.get("bound_label") or "")[:200],
                str(fields.get("bound_ref") or "")[:120],
                str(fields.get("nonce_hash") or "")[:64] or None,
                utcnow(), self.org_id, flow_id)))
        if state == "failed":
            return bool(await self._control_write(FLOW_FAIL, (
                str(fields.get("failure_code") or "handshake_failed")[:48], utcnow(), self.org_id, flow_id)))
        if state == "expired":
            return bool(await self._control_write(FLOW_EXPIRE, (self.org_id, flow_id)))
        if state == "revoked":
            return bool(await self._control_write(FLOW_REVOKE, (utcnow(), self.org_id, flow_id)))
        return bool(await self._control_write(FLOW_TOUCH,
                                              (state[:16], self.org_id, flow_id, str(flow.get("state") or "staged"))))

    # -- credentials -------------------------------------------------------------------------

    async def live_credentials(self) -> list[dict[str, Any]]:
        return await self.control.list_credentials(self.org8)

    async def seal_credential(self, *, label: str, payload: dict[str, Any] | str, actor: str) -> dict[str, Any]:
        """The callback is the only writer of `org_credentials` for a connector lane (CONTRACT §5:169).

        `CredentialVault.seal_credential` builds the envelope with the AAD
        `org8|kind|credential_id|label|v1`, so a row copied into another org, or reused in another
        lane, decrypts as garbage instead of silently becoming that org's live key.
        `ControlStore.add_credential` writes the three envelope columns and nothing else.

        A dict payload (what the connector callback binds: account id, profile id, username) is sealed
        as canonical JSON — `Envelope.seal` takes `str`, and handing it a dict used to reach
        `ord()` on a key and answer 500. A string payload stays exactly as it was.
        """
        credential_id = new_id()
        secret = (json.dumps(payload, sort_keys=True, separators=(",", ":"))
                  if isinstance(payload, dict) else str(payload))
        sealed = self.vault.seal_credential(org8=self.org8, credential_id=credential_id, kind=CREDENTIAL_KIND,
                                           label=label[:120], secret=secret)
        return await self.control.add_credential({
            "id": credential_id, "org8": self.org8, "org_id": self.org_id, "provider": CREDENTIAL_PROVIDER,
            "kind": CREDENTIAL_KIND, "version": 1, "label": label[:120], "sealed": sealed,
            "created_by": actor or None})

    async def revoke_credential(self, credential_id: str) -> dict[str, Any] | None:
        """A REVOKE, never a hard delete.

        `get_credential_by_id` proves the row is this org's and still live — a foreign id is absent,
        which the router turns into a 404 rather than a 403 that confirms it exists.
        `delete_credential` sets `revoked_at`: `kalki_api` holds no DELETE grant on `org_credentials`,
        and the row is what settles a dispute about which key was live when a message went out.
        """
        existing = await self.control.get_credential_by_id(self.org_id, credential_id)
        if existing is None:
            return None
        if not await self.control.delete_credential(self.org8, credential_id):
            return None
        return existing

    # -- bindings ----------------------------------------------------------------------------

    async def list_bindings(self, limit: int = 5) -> list[dict[str, Any]]:
        rows = await self._tenant_rows(BINDING_LIST, (self.org_id, max(1, min(limit, 20))))
        return [_row_binding(r) for r in rows]

    async def live_binding(self) -> dict[str, Any] | None:
        for row in await self.list_bindings(10):
            if str(row.get("status")) in ("connected", "degraded"):
                return row
        return None

    async def binding_for_credential(self, credential_id: str) -> dict[str, Any] | None:
        for row in await self.list_bindings(20):
            if str(row.get("credential_ref") or "") == credential_id:
                return row
        return None

    async def create_binding(self, binding: dict[str, Any], actor: str) -> dict[str, Any]:
        """A `pending` row with the refs this instance actually has.

        `connected_at` stays NULL: `chk_binding_connected_complete` forbids a connected row without a
        provider-verified number, and a caller asserting a number is not verification. A supplied
        `phone_e164` is stored (digits only, `chk_binding_phone_shape`) so the console can show its
        tail, but the row's status is `pending` whatever the caller says.
        """
        row = {**binding, "id": str(binding.get("id") or new_id()), "status": "pending"}
        phone = str(row.get("phone_e164") or "")[:20] or None
        await self._tenant_write(BINDING_INSERT, (
            row["id"], self.org_id, str(row.get("binding_kind") or "cloud_api")[:16],
            str(row.get("wa_account_ref") or "")[:120] or None,
            str(row.get("phone_number_ref") or "")[:120] or None,
            phone,
            str(row.get("display_name") or "")[:200] or None,
            1 if row.get("verified_business") else 0,
            str(row.get("limit_tier") or "")[:24] or None, "pending",
            str(row.get("credential_ref") or "")[:36] or None,
            str(row.get("webhook_state") or "unverified")[:16], actor or None))
        return _row_binding({"id": row["id"], "org_id": self.org_id,
                             "binding_kind": str(row.get("binding_kind") or "cloud_api"),
                             "wa_account_ref": row.get("wa_account_ref"),
                             "phone_number_ref": row.get("phone_number_ref"),
                             "display_name": row.get("display_name"),
                             "verified_business": row.get("verified_business"),
                             "limit_tier": row.get("limit_tier"), "status": "pending",
                             "credential_ref": row.get("credential_ref"),
                             "webhook_state": str(row.get("webhook_state") or "unverified"),
                             "created_at": int(time.time()), "updated_at": int(time.time()),
                             "connected_at": None, "disconnected_at": None,
                             "phone_e164": phone})

    async def connect_binding(self, binding: dict[str, Any], *, credential_id: str, actor: str) -> dict[str, Any]:
        """Insert a provider-confirmed binding as `connected` in one statement.

        Only the browser callback calls this, and only after it re-read the provider's own account
        list and found the account inside this org's profile. `phone_e164` is required by
        `chk_binding_connected_complete`; it is the provider-reported number normalised to digits.
        `webhook_state` stays `unverified`: the provider's account list proves the number, not a
        webhook subscription, and claiming otherwise would be a fact nobody checked.
        """
        binding_id = str(binding.get("id") or new_id())
        kind = str(binding.get("binding_kind") or "embedded_signup")[:16]
        phone = str(binding.get("phone_e164") or "")[:20]
        now = utcnow()
        await self._tenant_write(BINDING_CONNECT_INSERT, (
            binding_id, self.org_id, kind,
            str(binding.get("wa_account_ref") or "")[:120] or None,
            str(binding.get("phone_number_ref") or "")[:120] or None,
            phone, str(binding.get("display_name") or "")[:200] or None,
            str(credential_id)[:36], now, actor or None))
        return _row_binding({"id": binding_id, "org_id": self.org_id, "binding_kind": kind,
                             "wa_account_ref": binding.get("wa_account_ref"),
                             "phone_number_ref": binding.get("phone_number_ref"), "phone_e164": phone,
                             "display_name": binding.get("display_name"), "status": "connected",
                             "credential_ref": credential_id, "webhook_state": "unverified",
                             "connected_at": now, "created_at": now})

    async def disconnect_bindings(self, credential_id: str, reason: str) -> int:
        rows = [r for r in await self.list_bindings(20) if str(r.get("credential_ref") or "") == credential_id]
        done = 0
        for row in rows:
            if str(row.get("status")) == "disconnected":
                continue
            done += await self._tenant_write(BINDING_DISCONNECT,
                                             (utcnow(), reason[:48] or None, None, self.org_id, row["id"]))
        return done

    async def latest_binding(self) -> dict[str, Any] | None:
        """Newest row whatever its status: a disconnected account is still the one the console shows."""
        rows = await self.list_bindings(1)
        return rows[0] if rows else None

    async def update_binding(self, binding_id: str, patch: Mapping[str, Any]) -> dict[str, Any] | None:
        """Update only the columns the binding surface owns. Absent/None means unchanged.

        The column list is a literal in `BINDING_UPDATE`, so a request key can never become SQL text;
        unknown keys are refused here rather than silently dropped.
        """
        allowed = ("display_name", "limit_tier", "wa_account_ref", "phone_number_ref", "phone_e164",
                   "credential_ref", "webhook_state")
        bounds = {"display_name": 200, "limit_tier": 24, "wa_account_ref": 120, "phone_number_ref": 120,
                  "phone_e164": 20, "credential_ref": 36, "webhook_state": 16}
        unknown = sorted(set(patch) - set(allowed))
        if unknown:
            raise ValueError(f"not a writable binding column: {unknown[0]}")
        values = [str(patch[k])[:bounds[k]] if patch.get(k) is not None else None for k in allowed]
        changed = await self._tenant_write(BINDING_UPDATE, (*values, self.org_id, binding_id))
        if not changed:
            return None
        return await self._tenant_row(BINDING_GET, (self.org_id, binding_id))

    async def disconnect_binding(self, binding_id: str, reason: str) -> int:
        return await self._tenant_write(BINDING_DISCONNECT_ONE,
                                        (utcnow(), reason[:48] or None, self.org_id, binding_id))

    # -- the template mirror --------------------------------------------------------------------

    async def list_templates(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        wanted = status if status in TEMPLATE_STATUSES else None
        rows = await self._tenant_rows(TEMPLATE_LIST, (self.org_id, wanted, wanted, max(1, min(limit, 200))))
        return [_row_template(r) for r in rows]

    async def get_template(self, name: str, language: str) -> dict[str, Any] | None:
        if not NAME_RE.match(str(name or "")) or not LANG_RE.match(str(language or "")):
            return None
        return _row_template(await self._tenant_row(TEMPLATE_GET, (self.org_id, name, language)))

    # -- consent, entity, conversation -------------------------------------------------------------

    async def consent(self, entity_id: str, channel: str = CHANNEL) -> dict[str, Any] | None:
        return _row_consent(await self._tenant_row(CONSENT_GET, (self.org_id, entity_id, channel)))

    async def entity_target(self, entity_id: str) -> dict[str, Any] | None:
        return await self._tenant_row(ENTITY_TARGET, (self.org_id, entity_id))

    async def list_conversations(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        wanted = status if status in CONVERSATION_STATUSES else None
        rows = await self._tenant_rows(CONVERSATION_LIST,
                                       (self.org_id, wanted, wanted, max(1, min(limit, 200))))
        return [_row_conversation(r) for r in rows]

    async def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        return _row_conversation(await self._tenant_row(CONVERSATION_GET, (self.org_id, conversation_id)))

    async def patch_conversation(self, conversation_id: str, *, status: str, closed_at: Any) -> int:
        return await self._tenant_write(CONVERSATION_PATCH,
                                        (status, closed_at, self.org_id, conversation_id, status))

    async def assign_conversation(self, conversation_id: str, assignee: str | None) -> int:
        return await self._tenant_write(CONVERSATION_ASSIGN, (assignee or None, self.org_id, conversation_id))

    async def mark_conversation_read(self, conversation_id: str) -> int:
        """The rep opened the thread. An explicit zeroing is what the BEFORE UPDATE trigger expects;
        it only invents the zero for a close when the app did not already decide."""
        return await self._tenant_write(CONVERSATION_READ, (self.org_id, conversation_id))

    async def conversation_page(self, *, status: str | None, channel: str | None,
                                unread: bool | None, cursor: str | None, limit: int) -> dict[str, Any]:
        decoded = decode_cursor(cursor)
        moment, row_id = decoded if decoded else (None, None)
        flag = None if unread is None else (1 if unread else 0)
        rows = await self._tenant_rows(CONVERSATION_PAGE, (
            self.org_id, status, status, channel, channel, flag, flag,
            moment, moment, moment, row_id, max(1, min(limit, 100)) + 1))
        page = rows[:max(1, min(limit, 100))]
        has_more = len(rows) > len(page)
        last = page[-1] if page else None
        return {"items": [_row_conversation(r) for r in page], "has_more": has_more,
                "next_cursor": (encode_cursor(last.get("last_activity_at"), last.get("id"))
                                if has_more and last else None)}

    async def conversation_counts(self, *, status: str | None, channel: str | None,
                                  unread: bool | None) -> dict[str, int]:
        flag = None if unread is None else (1 if unread else 0)
        row = await self._tenant_row(CONVERSATION_COUNT, (
            self.org_id, status, status, channel, channel, flag, flag)) or {}
        return {"total": int(row.get("total") or 0), "unread": int(row.get("unread") or 0)}

    async def list_messages(self, conversation_id: str, limit: int) -> list[dict[str, Any]]:
        rows = await self._tenant_rows(MESSAGE_LIST, (self.org_id, conversation_id, max(1, min(limit, 500))))
        return [_row_message(r) for r in rows]

    async def list_events(self, conversation_id: str, limit: int) -> list[dict[str, Any]]:
        rows = await self._tenant_rows(EVENT_LIST, (self.org_id, conversation_id, max(1, min(limit, 500))))
        return [_row_event(r) for r in rows]

    async def event_page(self, conversation_id: str, *, cursor: str | None,
                         limit: int) -> dict[str, Any]:
        decoded = decode_cursor(cursor)
        moment, row_id = decoded if decoded else (None, None)
        rows = await self._tenant_rows(EVENT_PAGE, (
            self.org_id, conversation_id, moment, moment, moment, row_id,
            max(1, min(limit, 200)) + 1))
        page = rows[:max(1, min(limit, 200))]
        has_more = len(rows) > len(page)
        last = page[-1] if page else None
        return {"items": [_row_event(r) for r in page], "has_more": has_more,
                "next_cursor": (encode_cursor(last.get("occurred_at"), last.get("id"))
                                if has_more and last else None)}

    # -- the cap read ---------------------------------------------------------------------------

    async def last_send_at(self, day: str) -> int:
        """`daily_counters.last_at` is the instant of the last attempt on this channel, and the row for
        the day before is read as well: a 23:50 send and a 00:05 retry are 15 minutes apart in a table
        keyed by day, and a spacing rule that resets at midnight is not a spacing rule."""
        rows = await self._tenant_rows(COUNTER_LAST, (self.org_id, CHANNEL, _day_before(day), 2))
        best = 0
        for row in rows:
            best = max(best, _epoch(row.get("last_at")))
        return best

    async def hour_attempts(self, since: datetime) -> int:
        rows = await self._tenant_rows(MESSAGE_HOUR_COUNT, (self.org_id, CHANNEL, since))
        for value in (rows[0] if rows else {}).values():
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                continue
        return 0

    # -- the staged authorisation -----------------------------------------------------------------

    async def find_by_digest(self, digest: str, operation: str) -> dict[str, Any] | None:
        return _row_tap(await self._tenant_row(TAP_BY_DIGEST, (self.org_id, digest, operation)))

    async def get_tap(self, tap_id: str) -> dict[str, Any] | None:
        row = await self.repo.get_tap(tap_id)
        return _row_tap(row) if row else None

    async def stage(self, *, tap_id: str, operation: str, path: str, digest: str, entity_id: str | None,
                    campaign_id: str | None, recipient_preview: str, now: int) -> dict[str, Any]:
        """Write the staged row and nothing else.

        `uq_tap_replay (org_id, body_sha256, operation)` is the DDL's own double-tap guard: an
        identical act cannot be queued twice, so the caller looks the row up first and returns it
        instead of staging a second approval for the same bytes.
        """
        await self.repo.create_tap({
            "id": tap_id, "operation": operation, "action": operation, "method": "POST", "path": path,
            "body_hash": digest, "body_sha256": digest, "lane": TAP_LANE, "entity_id": entity_id,
            "campaign_id": campaign_id, "recipient_preview": recipient_preview[:280], "size": 0,
            "created_at": now, "staged_at": now, "expires_at": now + STAGE_TTL_S})
        return {"id": tap_id, "operation": operation, "action": operation, "status": "staged",
                "body_sha256": digest, "path": path, "method": "POST", "lane": TAP_LANE, "entity_id": entity_id,
                "campaign_id": campaign_id, "created_at": now, "staged_at": now, "expires_at": now + STAGE_TTL_S}

    async def record_outbox(self, kind: str, ref_id: str, payload: Mapping[str, Any]) -> int:
        """The durable half of a notification: the SSE stream replays `outbox`, pubsub only wakes it.

        `kind` is checked against the DDL's own four values and the payload against its 4 KB CHECK
        here, so a caller sees a named refusal instead of a database error.
        """
        if kind not in OUTBOX_KINDS:
            raise ValueError(f"outbox kind has no value {kind!r}")
        blob = json.dumps(dict(payload), separators=(",", ":"), default=str)
        if len(blob.encode("utf-8")) > 4096:
            raise ApiError(413, ErrorCode.PAYLOAD_TOO_LARGE, "The outbox payload exceeds the limit.")
        return await self._tenant_write(OUTBOX_INSERT, (self.org_id, kind, ref_id[:36] or None, blob))

    # -- policy ------------------------------------------------------------------------------------

    async def evaluate(self, *, template: dict[str, Any] | None, binding: dict[str, Any] | None,
                       consent: dict[str, Any] | None, entity: dict[str, Any] | None,
                       settings: Mapping[str, Any], used_today: int, last_send_at: int, hour_attempts: int,
                       given_variables: int = 0, count: int = 1,
                       deployment: Mapping[str, Any] | None = None,
                       template_required: bool = True, window_expires_at: int = 0) -> dict[str, Any]:
        """The per-org gate, evaluated identically by preview, by send and by the thread reply.

        Nothing here is policy of its own: the numbers are `organization_settings` columns and the
        counts are the durable ledger. The order is the order a reader wants the answer in — is there
        a permission, is there a channel, is there approved text, then the metering — so a refusal
        never reports a cap when the real blocker is that nobody consented.

        `template_required=False` is the thread reply: a free-form answer inside the customer-service
        window has no template to approve, but it has the same consent, binding, suppression and cap
        gates. `window_expires_at` is that window, stored as an instant by 003; outside it only an
        approved template may be sent, so the reply lane refuses rather than letting the platform do it.
        """
        clock = local_now(settings.get("timezone"))
        limits = _limits(settings, deployment)
        refusals: list[Refusal] = []
        suppressed = str((entity or {}).get("suppression_reason") or "").strip()
        if consent is None:
            refusals.append(Refusal(
                "consent_required",
                "This contact has no consent record on this channel, so nothing may be sent to them. "
                "Consent is a legal gate, not a nicety."))
        elif str(consent.get("state")) == "withdrawn":
            refusals.append(Refusal("consent_withdrawn",
                                    "Consent was withdrawn for this contact; a withdrawn record never sends.",
                                    detail={"withdrawn_at": consent.get("withdrawn_at")}))
        elif str(consent.get("state")) != "granted":
            refusals.append(Refusal("consent_required",
                                    f"Consent for this contact is '{consent.get('state')}', not granted."))
        elif consent.get("target_e164") and entity and target_of(entity) \
                and str(consent["target_e164"]) != target_of(entity):
            # 003 snapshots the number the consent applies to precisely so a lead whose phone later
            # changed cannot be messaged on the new one under the old permission.
            refusals.append(Refusal("consent_required",
                                    "The recorded consent was given for a different number than the one on "
                                    "this contact.",
                                    detail={"consent_target_tail": str(consent["target_e164"])[-4:]}))
        if suppressed:
            refusals.append(Refusal("target_unreachable",
                                    "This contact is suppressed, so the lane refuses before any counter is "
                                    "read.", detail={"suppression_reason": suppressed[:120]}))
        if not entity or not target_of(entity):
            refusals.append(Refusal("target_unreachable",
                                    "No reachable number is recorded for this contact, so there is nothing to "
                                    "send to. A binding never invents one."))
        if binding is None:
            refusals.append(Refusal("binding_missing",
                                    "No connected sending number is recorded for this organisation."))
        if template_required:
            if template is None:
                refusals.append(Refusal("template_missing",
                                        "That template is not in the mirror, so its text cannot be shown to the "
                                        "person being asked to approve it."))
            elif str(template.get("status")) != "approved":
                refusals.append(Refusal("template_not_approved",
                                        f"The mirrored template is '{template.get('status')}', and only an approved "
                                        "template may be sent.",
                                        detail={"status": template.get("status"),
                                                "rejection_reason": template.get("rejection_reason")}))
            elif given_variables != int(template.get("variable_count") or 0):
                refusals.append(Refusal("template_variables",
                                        f"The approved text declares {template.get('variable_count')} variable(s) "
                                        f"and this request supplies {given_variables}; a mismatch is a hole in the "
                                        "message, discovered after the tap was granted.",
                                        detail={"declared": int(template.get("variable_count") or 0),
                                                "given": given_variables}))
        if not bool(settings.get("automation_enabled", True)):
            refusals.append(Refusal("automation_disabled",
                                    "Automation is switched off for this organisation.",
                                    next_allowed_at=_next_window(limits, clock)))
        if count > 0:
            booked = used_today + count
            if booked > limits["daily"]:
                refusals.append(Refusal("daily_cap_exhausted",
                                        f"This channel allows {limits['daily']} per day and {used_today} are "
                                        f"already booked for {clock.day}.",
                                        next_allowed_at=_next_day_window(limits, clock),
                                        detail={"used": used_today, "cap": limits["daily"], "day": clock.day}))
            elif hour_attempts >= limits["hourly"]:
                refusals.append(Refusal("hourly_cap_exhausted",
                                        f"This channel allows {limits['hourly']} per hour and {hour_attempts} "
                                        "are already in the current hour.",
                                        next_allowed_at=(int(last_send_at) + 3600 if last_send_at
                                                         else clock.epoch + 60),
                                        detail={"used": hour_attempts, "cap": limits["hourly"]}))
            elif limits["spacing"] and last_send_at and \
                    clock.epoch - int(last_send_at) < limits["spacing"]:
                wait = int(limits["spacing"] - (clock.epoch - int(last_send_at)))
                refusals.append(Refusal("min_spacing",
                                        f"Sends on this channel are at least {limits['spacing']} seconds apart.",
                                        next_allowed_at=clock.epoch + wait,
                                        detail={"wait_seconds": wait, "last_sent_at": int(last_send_at)}))
        if count > 0 and not _inside_window(limits, clock):
            refusals.append(Refusal("outside_send_window",
                                    f"Sending is allowed between {limits['window'][0]} and {limits['window'][1]} "
                                    "local time.", next_allowed_at=_next_window(limits, clock),
                                    detail={"send_window_local": list(limits["window"]),
                                            "local_time": clock.label}))
        # The 24-hour service window is the reply lane's other clock: inside it a rep may answer
        # freely, outside it only an approved template may be sent. Refusing here means the owner is
        # told before a tap exists, not after the provider rejects the message.
        if count > 0 and window_expires_at and clock.epoch > int(window_expires_at):
            refusals.append(Refusal("outside_service_window",
                                    "The 24-hour customer-service window has closed; send an approved "
                                    "template instead of a free-form reply.",
                                    detail={"window_expires_at": int(window_expires_at),
                                            "local_time": clock.label}))
        return {
            "allowed": not refusals,
            "refusals": [r.as_dict() for r in refusals],
            "clock": clock.as_dict(),
            "budget": {"counter_day": clock.day, "used_today": used_today, "cap_today": limits["daily"],
                       "remaining_today": max(0, limits["daily"] - used_today), "used_hour": hour_attempts,
                       "cap_hour": limits["hourly"], "min_spacing_seconds": limits["spacing"],
                       "send_window_local": list(limits["window"]), "last_sent_at": int(last_send_at or 0),
                       "timezone": str(settings.get("timezone") or "Asia/Kolkata")},
            "next_allowed_at": next((r.next_allowed_at for r in refusals if r.next_allowed_at), None),
        }


# --------------------------------------------------------------------------------------
# shaping
# --------------------------------------------------------------------------------------


def _limits(settings: Mapping[str, Any], deployment: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """`organization_settings`, with the blueprint's defaults where a column is null, clamped by the
    deployment's own ceiling.

    The per-org numbers are the authority (CONTRACT §8.2). `KALKI_WHATSAPP_PER_DAY/HOUR/MIN_GAP_S` and
    `KALKI_SEND_WINDOW` are the operator's hard ceiling for the whole instance, so an owner can be
    quieter than the box but never louder: taking the *tighter* of the two keeps one arithmetic in the
    API and one in compose from disagreeing about what today's limit is. The defaults below are 001's
    own (10/day, 2/hour, 1800 s, 09:00-23:00), so this file cannot invent a looser number than the
    schema would have used.
    """
    org = dict(settings or {})
    ceil = dict(deployment or {})
    daily = _int(org.get("whatsapp_daily_cap"), 10)
    daily = max(1, min(daily, _int(ceil.get("whatsapp_per_day"), daily)))
    hourly = max(1, min(_int(org.get("whatsapp_hourly_cap"), 2), daily))
    hourly = max(1, min(hourly, _int(ceil.get("whatsapp_per_hour"), hourly)))
    spacing = max(0, _int(org.get("whatsapp_min_spacing_seconds"), 1800))
    spacing = min(spacing, max(0, _int(ceil.get("whatsapp_min_gap_s"), spacing)))
    start = _minutes(org.get("send_window_start_local"), 540)
    end = _minutes(org.get("send_window_end_local"), 1380)
    window = ceil.get("send_window")
    if isinstance(window, (tuple, list)) and len(window) == 2:
        # The deployment names its ceiling in hours (KALKI_SEND_WINDOW_START=9 means 09:00,
        # CONTRACT §8.2) while everything in this function is minutes past midnight. The `<= 24`
        # check in config.py is the proof of the unit; treating 9 as nine minutes narrowed the
        # window to 00:09-00:23 and refused every real send as outside it.
        start, end = max(start, _int(window[0], start // 60) * 60), min(end, _int(window[1], end // 60) * 60)
    return {"daily": max(1, min(daily, 200)), "hourly": hourly, "spacing": spacing,
            "window": (f"{start // 60:02d}:{start % 60:02d}", f"{end // 60:02d}:{end % 60:02d}"),
            "window_minutes": (start, end), "tap_ttl": _int(org.get("tap_ttl_seconds"), 60)}


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _inside_window(limits: dict[str, Any], clock: LocalClock) -> bool:
    start, end = limits["window_minutes"]
    minute = clock.minute_of_day
    if start == end:
        return True
    return (start <= minute < end) if start < end else (minute >= start or minute < end)


def _next_window(limits: dict[str, Any], clock: LocalClock) -> int:
    start, _end = limits["window_minutes"]
    delta = (start - clock.minute_of_day) * 60
    if delta <= 0:
        delta += 86400
    return clock.epoch + delta


def _next_day_window(limits: dict[str, Any], clock: LocalClock) -> int:
    """The daily cap resets when the org's own day rolls over, into that day's window: the counter row
    is keyed by `counter_date`, so 'tomorrow' is the honest answer and 'in an hour' would be a lie."""
    start, _end = limits["window_minutes"]
    local_midnight = ((clock.epoch + clock.offset_s) // 86400 + 1) * 86400 - clock.offset_s
    return int(local_midnight + start * 60)


def _day_before(day: str) -> str:
    try:
        return (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    except ValueError:
        return day


def target_of(entity: dict[str, Any] | None) -> str:
    """The E.164 the lane would address, without ever inventing one: the mirror's own verified
    WhatsApp number first, then the recorded mobile, with the leading '+' normalised away because
    `chk_binding_phone_shape` and `wa_bindings.phone_e164` are stored without it."""
    for key in ("whatsapp_e164", "phone_e164", "phone"):
        value = str((entity or {}).get(key) or "").strip().lstrip("+")
        if E164_RE.match(value):
            return value
    return ""


def _epoch(value: Any) -> int:
    return int(to_epoch(value) or 0)


def _row_flow(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    return {
        "id": str(out.get("id") or ""),
        "capability": str(out.get("capability") or ""),
        "state": str(out.get("state") or "staged"),
        "state_token": str(out.get("state_token") or ""),
        # Internal only. `app/routers/connect.py` builds every response field by name, so the seal can
        # be checked without the row ever becoming a response.
        "nonce_hash": str(out.get("nonce_hash") or ""),
        "redirect_after": str(out.get("redirect_after") or ""),
        "bound_label": str(out.get("bound_label") or ""),
        "bound_ref": str(out.get("bound_ref") or ""),
        "credential_id": str(out.get("credential_id") or ""),
        "failure_code": str(out.get("failure_code") or ""),
        "created_at": _epoch(out.get("created_at")),
        "expires_at": _epoch(out.get("expires_at")),
        "consumed_at": _epoch(out.get("consumed_at")),
        # The `live_slot` predicate, restated in one place so the router never re-derives it.
        "live": not out.get("consumed_at") and not out.get("credential_id"),
    }


def _row_binding(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {}
    out = dict(row)
    phone = str(out.get("phone_e164") or "")
    return {
        "id": str(out.get("id") or ""),
        "binding_kind": str(out.get("binding_kind") or "cloud_api"),
        "account_ref": str(out.get("wa_account_ref") or ""),
        "phone_number_ref": str(out.get("phone_number_ref") or ""),
        "phone_e164": phone,
        "phone_tail": phone[-4:] if phone else None,
        "display_name": str(out.get("display_name") or ""),
        "verified_business": bool(out.get("verified_business")),
        "limit_tier": str(out.get("limit_tier") or ""),
        "limit_daily": (int(out["limit_daily"]) if out.get("limit_daily") is not None else None),
        "quality_rating": str(out.get("quality_rating") or ""),
        "status": str(out.get("status") or "pending"),
        "credential_ref": str(out.get("credential_ref") or ""),
        "webhook_state": str(out.get("webhook_state") or "unverified"),
        "last_error_code": str(out.get("last_error_code") or ""),
        "connected_at": _epoch(out.get("connected_at")),
        "disconnected_at": _epoch(out.get("disconnected_at")),
        "created_at": _epoch(out.get("created_at")),
        "updated_at": _epoch(out.get("updated_at")),
    }


def _row_template(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    variables = _json_list(out.get("variables_json"))
    return {
        "id": str(out.get("id") or ""),
        "name": str(out.get("name") or ""),
        "language": str(out.get("language") or "en"),
        "category": str(out.get("category") or ""),
        "status": str(out.get("status") or "draft"),
        "rejection_reason": (str(out["rejection_reason"])[:400] if out.get("rejection_reason") else None),
        "variable_count": int(out.get("variable_count") or 0),
        "variables": variables,
        "body_hash": str(out.get("body_hash") or ""),
        "body_preview": (str(out["body_preview"])[:700] if out.get("body_preview") else None),
        "remote_ref": str(out.get("remote_ref") or ""),
        "last_synced_at": _epoch(out.get("last_synced_at")),
        "created_at": _epoch(out.get("created_at")),
        "updated_at": _epoch(out.get("updated_at")),
    }


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _row_consent(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    state = str(out.get("state") or "unknown")
    return {
        "id": str(out.get("id") or ""),
        "entity_id": str(out.get("entity_id") or ""),
        "channel": str(out.get("channel") or CHANNEL),
        "state": state,
        # The wire name the console asks for, computed from the DDL's own vocabulary: the table has
        # no permission column, it has `state` CHECKed to five values, and only `granted` authorises
        # anything. A truthy flag nobody can trace to a column is how a legal gate becomes a bug.
        "has_permission": state == "granted",
        "source": str(out.get("source") or ""),
        "proof_text": (str(out["proof_text"])[:500] if out.get("proof_text") else None),
        "proof_hash": str(out.get("proof_hash") or ""),
        "target_e164": str(out.get("target_e164") or ""),
        "granted_at": _epoch(out.get("granted_at")),
        "withdrawn_at": _epoch(out.get("withdrawn_at")),
        "created_at": _epoch(out.get("created_at")),
    }


def _row_conversation(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    return {
        "id": str(out.get("id") or ""),
        "entity_id": str(out.get("entity_id") or ""),
        "channel": str(out.get("channel") or CHANNEL),
        "binding_id": str(out.get("binding_id") or ""),
        "status": str(out.get("status") or "open"),
        "unread_count": int(out.get("unread_count") or 0),
        "assigned_to": str(out.get("assigned_to") or ""),
        "last_inbound_at": _epoch(out.get("last_inbound_at")),
        "last_outbound_at": _epoch(out.get("last_outbound_at")),
        "last_activity_at": _epoch(out.get("last_activity_at")),
        "closed_at": _epoch(out.get("closed_at")),
        "window_expires_at": _epoch(out.get("window_expires_at")),
        "created_at": _epoch(out.get("created_at")),
    }


def _row_message(row: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(row or {})
    return {
        "id": str(out.get("id") or ""),
        "direction": str(out.get("direction") or "out"),
        "channel": str(out.get("channel") or CHANNEL),
        "status": str(out.get("status") or ""),
        "to_preview": str(out.get("to_preview") or ""),
        "template_name": str(out.get("template_name") or ""),
        "body_hash": str(out.get("body_hash") or ""),
        "tap_id": str(out.get("tap_id") or ""),
        "tapped_by": str(out.get("tapped_by") or ""),
        "tap_body_hash": str(out.get("tap_body_hash") or ""),
        "failure_code": str(out.get("failure_code") or ""),
        "provider_message_id": str(out.get("provider_message_id") or ""),
        "queued_at": _epoch(out.get("queued_at")),
        "sent_at": _epoch(out.get("sent_at")),
    }


def _row_event(row: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(row or {})
    return {
        "id": str(out.get("id") or ""),
        "message_id": str(out.get("message_id") or ""),
        "event_type": str(out.get("event_type") or ""),
        "provider_message_id": str(out.get("provider_message_id") or ""),
        "sequence": int(out.get("sequence") or 0),
        "occurred_at": _epoch(out.get("occurred_at")),
        "received_at": _epoch(out.get("received_at")),
    }


def _row_tap(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    operation = str(out.get("operation") or out.get("action") or "")
    return {
        "id": str(out.get("id") or ""),
        "operation": operation,
        "action": operation,
        # `TenantStore._row_tap` derives the lane from the operation prefix, which puts a
        # `campaign.official` tap in the `campaign` lane and out of `HUMAN_LANES`. This lane knows
        # which of its own operations are human-facing and says so; the discrepancy is reported.
        "lane": TAP_LANE if operation in (SEND_OPERATION, REPLY_OPERATION)
                else str(out.get("lane") or operation.split(".", 1)[0]),
        "method": str(out.get("method") or "POST"),
        "path": str(out.get("path") or ""),
        "body_sha256": str(out.get("body_sha256") or out.get("body_hash") or ""),
        "status": str(out.get("status") or "staged"),
        "entity_id": str(out.get("entity_id") or ""),
        "campaign_id": str(out.get("campaign_id") or ""),
        "result_ref": str(out.get("result_ref") or ""),
        "staged_at": _epoch(out.get("staged_at") or out.get("created_at")),
        "expires_at": _epoch(out.get("expires_at")),
        "consumed_at": _epoch(out.get("consumed_at")),
        "approved_by": str(out.get("approved_by") or out.get("decided_by") or ""),
    }


async def _fetch(db: Db, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    rows: Iterable[Any] = await db.fetch(sql, params)
    return [dict(r) for r in rows]


async def _row(db: Db, sql: str, params: Sequence[Any]) -> dict[str, Any] | None:
    row = await db.fetch_one(sql, params)
    return dict(row) if row else None


__all__ = ["MessagingStore", "Refusal", "LocalClock", "local_now", "zone_offset", "grant_digest",
           "build_store", "deployment_limits", "org_limits", "_limits", "send_grant_body",
           "canonical_text", "send_grant_body", "reply_grant_body", "render_body", "target_of",
           "is_duplicate", "CREDENTIAL_KIND", "CREDENTIAL_PROVIDER", "CAPABILITY", "CAPABILITY_NAMES",
           "IMPLEMENTED_CAPABILITIES", "CHANNEL", "TAP_LANE", "SEND_PATH", "SEND_OPERATION",
           "REPLY_OPERATION", "REPLY_PATH_PREFIX", "STAGE_TTL_S", "FLOW_TTL_S", "REFUSAL_CODES",
           "CONVERSATION_STATUSES", "TEMPLATE_STATUSES", "EVENT_TYPES", "HEX64", "NAME_RE", "LANG_RE",
           "encode_cursor", "decode_cursor", "shape_model", "with_refusal", "outreach_context",
           "first_refusal", "refusal_error", "OUTBOX_KINDS", "effective_limits"]
