"""Proofs for the WhatsApp / outreach / inbox surface.

Two layers, following `test_industry_signals.py`:

* the HTTP half runs the real routing, cookie, CSRF, origin, tenancy, role and audit path over
  dict-backed persistence (`create_app(overrides=...)` swaps persistence and nothing else), so
  "another tenant's conversation is a 404" means the real router and the real store were pointed
  at a second tenant, not that a fake answered;
* the pure half pins what has no request to hang on: the strict input models, the cursor codec and
  the digest determinism both `/outreach/preview` and the tap executor rely on.

The fakes are deliberately thin, but they record every statement they receive, which is how the
read-only promise of `/outreach/preview` and the org binding of every write are asserted as SQL.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from unittest import mock

import pytest
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.testclient import TestClient

from app.core.audit import AuditEntry, AuditWriter
from app.core.config import Settings
from app.core.db import DbUnavailable, derive_org8, to_epoch
from app.core.errors import ApiError, ErrorCode
from app.core.ratelimit import Bucket, RateLimiter
from app.core.security import TokenService, new_id
from app.core.tenancy import Tenancy
from app.main import create_app
from app.schemas.messaging import (BindingWriteIn, ConversationPatchIn, OutreachPreviewIn,
                                   OutreachSendIn)
from app.services.messaging_store import (REPLY_OPERATION, SEND_OPERATION, SEND_PATH, LocalClock,
                                          decode_cursor, encode_cursor, grant_digest, render_body,
                                          reply_grant_body, send_grant_body)
from app.services.tenant_store import (_TAP_STATUS, _decode_job_cursor, _encode_job_cursor,
                                       _row_enrichment_job, _row_tap)

ORG_A = "aaaaaaaa-0000-4000-8000-00000000000a"
ORG_B = "bbbbbbbb-0000-4000-8000-00000000000b"
USER_A = "11111111-0000-4000-8000-000000000a01"
USER_B = "22222222-0000-4000-8000-000000000b01"
VIEWER_B = "33333333-0000-4000-8000-000000000b02"
ORIGIN = "https://app.kalki.test"
CSRF = "testcsrf" + "0" * 24
NOW = int(time.time())
TEMPLATE = "order_update"
PHONE = "919876543210"


# --------------------------------------------------------------------------------------
# fakes: control plane
# --------------------------------------------------------------------------------------


class FakeControl:
    """`kalki_control` over dicts: the rows the auth chain, the budget and this lane read."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.orgs: dict[str, dict[str, Any]] = {}
        self.settings: dict[str, dict[str, Any]] = {}
        self.branding: dict[str, dict[str, Any]] = {}
        self.members: dict[str, list[dict[str, Any]]] = {}
        self.credentials: list[dict[str, Any]] = []
        self.audit: list[dict[str, Any]] = []

    async def get_session(self, jti: str) -> dict[str, Any] | None:
        return self.sessions.get(jti)

    async def get_user(self, user_id: str) -> dict[str, Any] | None:
        return self.users.get(user_id)

    async def find_org_by_org8(self, org8: str) -> dict[str, Any] | None:
        return self.orgs.get(org8)

    async def append_audit(self, row: dict[str, Any]) -> None:
        self.audit.append(row)

    async def bucket_get(self, key: str, capacity: int, window_s: int, now: int) -> Bucket:
        return Bucket(0, now + window_s)

    async def bucket_fail(self, key: str, capacity: int, window_s: int, now: int, *,
                          base_lock_s: int, max_lock_s: int) -> Bucket:
        return Bucket(0, now + window_s)

    async def bucket_reset(self, key: str) -> None:
        return None

    async def get_settings(self, org8: str) -> dict[str, Any] | None:
        return dict(self.settings.get(org8) or {})

    async def get_brand(self, org8: str) -> dict[str, Any] | None:
        row = self.branding.get(org8)
        return dict(row) if row else None

    async def put_brand(self, org8: str, values: dict[str, Any], at: Any = None) -> dict[str, Any]:
        row = {**self.branding.get(org8, {}), **values, "org8": org8}
        self.branding[org8] = row
        return dict(row)

    async def list_members(self, org_id: str) -> list[dict[str, Any]]:
        return [dict(m) for m in self.members.get(org_id, [])]

    async def list_credentials(self, org8: str) -> list[dict[str, Any]]:
        return [dict(c) for c in self.credentials if c["org8"] == org8]

    async def get_credential_by_id(self, org_id: str, credential_id: str) -> dict[str, Any] | None:
        for row in self.credentials:
            if row["id"] == credential_id and row["org_id"] == org_id and not row.get("revoked_at"):
                return dict(row)
        return None

    async def delete_credential(self, org8: str, credential_id: str) -> bool:
        for row in self.credentials:
            if row["id"] == credential_id and row["org8"] == org8 and not row.get("revoked_at"):
                row["revoked_at"] = NOW
                return True
        return False

    async def add_credential(self, row: dict[str, Any]) -> dict[str, Any]:
        stored = {**row, "revoked_at": 0, "created_at": NOW}
        self.credentials.append(stored)
        return {key: value for key, value in row.items() if key != "sealed"}


class RecordingSink:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    async def append(self, entry: AuditEntry) -> None:
        self.entries.append(entry)


class FakeIdempotency:
    def __init__(self) -> None:
        self.claims: dict[tuple[str, str], str] = {}

    async def claim(self, scope: str, key: str, fingerprint: str, ttl_s: int) -> str:
        seen = self.claims.get((scope, key))
        if seen is None:
            self.claims[(scope, key)] = fingerprint
            return "new"
        return "same" if seen == fingerprint else "conflict"

    async def release(self, scope: str, key: str) -> None:
        self.claims.pop((scope, key), None)


# --------------------------------------------------------------------------------------
# fakes: tenant plane (one per org, and the Db handle is the same object)
# --------------------------------------------------------------------------------------


class FakeTenant:
    """`TenantRepo` + the statement handle `MessagingStore` reads from it.

    Every lookup is scoped to this instance's own dictionaries, and every recorded statement
    carries this instance's `org_id` in its bind list. A row created under one handle is
    invisible to the other, which is the property the real `kt_<org8>` grant provides.
    """

    def __init__(self, org_id: str, org8: str) -> None:
        self.org_id = org_id
        self.org8 = org8
        self.db = self
        self.entities: dict[str, dict[str, Any]] = {}
        self.templates: dict[tuple[str, str], dict[str, Any]] = {}
        self.bindings: list[dict[str, Any]] = []
        self.consents: dict[str, dict[str, Any]] = {}
        self.conversations: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.counter_rows: list[dict[str, Any]] = []
        self.hour_count = 0
        self.taps: dict[str, dict[str, Any]] = {}
        self.outbox: list[dict[str, Any]] = []
        self.activity: dict[str, dict[str, int]] = {}
        self.jobs: list[dict[str, Any]] = []
        self.statements: list[tuple[str, str, tuple[Any, ...]]] = []

    # -- Db ----------------------------------------------------------------------------

    async def fetch(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        params = tuple(params)
        self.statements.append(("fetch", sql, params))
        if "FROM osint_entities" in sql:
            row = self.entities.get(params[1])
            return [row] if row else []
        if "FROM wa_template_mirror" in sql:
            if "AND name = %s" in sql:
                row = self.templates.get((params[1], params[2]))
                return [row] if row else []
            wanted = params[1]
            rows = [r for r in self.templates.values() if wanted is None or r["status"] == wanted]
            return rows[: int(params[-1])]
        if "FROM wa_bindings" in sql:
            rows = sorted(self.bindings, key=lambda r: r["created_at"], reverse=True)
            if "AND id = %s" in sql:
                rows = [r for r in rows if r["id"] == params[1]]
            return rows[: int(params[-1])] if "LIMIT %s" in sql else rows
        if "FROM contact_consents" in sql:
            row = self.consents.get(params[1])
            return [row] if row else []
        if "FROM conversations" in sql:
            rows = sorted(self.conversations.values(),
                          key=lambda r: (to_epoch(r["last_activity_at"]), r["id"]), reverse=True)
            status, channel, unread = params[1], params[3], params[5]
            rows = [r for r in rows
                    if (status is None or r["status"] == status)
                    and (channel is None or r["channel"] == channel)
                    and (unread is None or bool(int(r["unread_count"])) == bool(unread))]
            if params[7] is not None:
                key = (to_epoch(params[7]), str(params[10]))
                rows = [r for r in rows if (to_epoch(r["last_activity_at"]), r["id"]) < key]
            return rows[: int(params[-1])]
        if "FROM message_events" in sql:
            rows = [e for e in self.events if e["conversation_id"] == params[1]]
            rows.sort(key=lambda e: (to_epoch(e["occurred_at"]), int(e["id"])))
            if params[2] is not None:
                key = (to_epoch(params[2]), int(params[5]))
                rows = [e for e in rows if (to_epoch(e["occurred_at"]), int(e["id"])) > key]
            return rows[: int(params[-1])]
        if "FROM daily_counters" in sql:
            return self.counter_rows[: int(params[-1])]
        if "FROM message_log" in sql:
            return [{"attempt_count": self.hour_count}]
        if "FROM taps" in sql:
            row = next((t for t in self.taps.values()
                        if t.get("body_sha256") == params[1] and t.get("operation") == params[2]), None)
            return [row] if row else []
        return []

    async def fetch_one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        params = tuple(params)
        self.statements.append(("fetch_one", sql, params))
        if "FROM osint_entities" in sql:
            return self.entities.get(params[1])
        if "FROM wa_template_mirror" in sql:
            return self.templates.get((params[1], params[2]))
        if "FROM contact_consents" in sql:
            return self.consents.get(params[1])
        if "COUNT(*) AS total" in sql:
            rows = [r for r in self.conversations.values()
                    if (params[1] is None or r["status"] == params[1])
                    and (params[3] is None or r["channel"] == params[3])
                    and (params[5] is None or bool(int(r["unread_count"])) == bool(params[5]))]
            return {"total": len(rows), "unread": sum(int(r["unread_count"]) for r in rows)}
        if "FROM conversations" in sql:
            return self.conversations.get(params[1])
        if "FROM wa_bindings" in sql:
            return next((b for b in self.bindings if b["id"] == params[1]), None)
        if "FROM taps" in sql:
            if "body_sha256" in sql:
                return next((t for t in self.taps.values()
                             if t.get("body_sha256") == params[1] and t.get("operation") == params[2]), None)
            return self.taps.get(params[1])
        return None

    async def execute(self, sql: str, params: Any = ()) -> int:
        params = tuple(params)
        self.statements.append(("execute", sql, params))
        if "INSERT INTO wa_bindings" in sql:
            if "verified_business" in sql:
                row = {"id": params[0], "org_id": params[1], "binding_kind": params[2],
                       "wa_account_ref": params[3], "phone_number_ref": params[4],
                       "phone_e164": params[5], "display_name": params[6],
                       "verified_business": params[7], "limit_tier": params[8], "status": params[9],
                       "credential_ref": params[10], "webhook_state": params[11],
                       "connected_at": None, "disconnected_at": None, "created_at": NOW,
                       "updated_at": NOW, "limit_daily": None, "quality_rating": None,
                       "last_error_code": None}
                self.bindings.append(row)
                return 1
            row = {"id": params[0], "org_id": params[1], "binding_kind": params[2],
                   "wa_account_ref": params[3], "phone_number_ref": params[4], "phone_e164": params[5],
                   "display_name": params[6], "status": "connected", "credential_ref": params[7],
                   "webhook_state": "unverified", "connected_at": params[8], "created_at": NOW,
                   "updated_at": NOW, "verified_business": 0, "limit_tier": None,
                   "limit_daily": None, "quality_rating": None, "disconnected_at": None,
                   "last_error_code": None}
            self.bindings.append(row)
            return 1
        if "UPDATE wa_bindings SET display_name" in sql:
            row = next((b for b in self.bindings if b["id"] == params[-1]), None)
            if row is None:
                return 0
            for key, value in zip(("display_name", "limit_tier", "wa_account_ref", "phone_number_ref",
                                  "phone_e164", "credential_ref", "webhook_state"), params):
                if value is not None:
                    row[key] = value
            return 1
        if "UPDATE wa_bindings SET status = 'disconnected'" in sql:
            row = next((b for b in self.bindings if b["id"] == params[-1]), None)
            if row is None or row["status"] == "disconnected":
                return 0
            row.update(status="disconnected", credential_ref=None, last_error_code=params[1])
            return 1
        if "INSERT INTO outbox" in sql:
            self.outbox.append({"kind": params[1], "ref_id": params[2], "payload": params[3]})
            return 1
        if "UPDATE conversations SET status" in sql:
            row = self.conversations.get(params[3])
            if row is None or row["status"] == params[0]:
                return 0
            row["status"] = params[0]
            row["closed_at"] = params[1]
            return 1
        if "UPDATE conversations SET assigned_to" in sql:
            self.conversations[params[2]]["assigned_to"] = params[0] or ""
            return 1
        if "UPDATE conversations SET unread_count = 0" in sql:
            row = self.conversations.get(params[1])
            if row is None or not row["unread_count"]:
                return 0
            row["unread_count"] = 0
            return 1
        return 0

    # -- TenantRepo ------------------------------------------------------------------

    async def counters(self, day: str) -> dict[str, int]:
        for row in self.counter_rows:
            if str(row["counter_date"]) == day:
                return {"whatsapp": int(row.get("sent", 0)) + int(row.get("failed", 0))}
        return {}

    async def create_tap(self, row: dict[str, Any]) -> dict[str, Any]:
        stored = {**row, "org_id": self.org_id, "status": "staged",
                  "body_sha256": row.get("body_hash") or row.get("body_sha256")}
        self.taps[stored["id"]] = stored
        return dict(stored)

    async def get_tap(self, tap_id: str) -> dict[str, Any] | None:
        row = self.taps.get(tap_id)
        return _row_tap(dict(row)) if row is not None else None

    async def claim_tap(self, tap_id: str, claim_token: str = "") -> bool:
        row = self.taps.get(tap_id)
        if row is None or row.get("status") != "approved":
            return False
        row["status"] = "consumed"
        row["consumed_at"] = NOW
        return True

    async def list_taps(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        wanted = _TAP_STATUS.get(str(status), str(status)) if status else None
        rows = sorted(self.taps.values(), key=lambda r: (to_epoch(r.get("staged_at")), str(r["id"])),
                      reverse=True)
        return [_row_tap(dict(r)) for r in rows if wanted is None or r.get("status") == wanted][:limit]

    async def set_tap(self, tap_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        row = self.taps.get(tap_id)
        if row is None:
            return None
        from_status = _TAP_STATUS.get(str(patch.get("from_status") or "staged"), "staged")
        if row.get("status") != from_status:
            return None
        row.update(status=_TAP_STATUS.get(str(patch.get("status")), str(patch.get("status"))),
                   approved_by=patch.get("decided_by"), capability_hash=patch.get("capability_hash"),
                   expires_at=patch.get("expires_at"))
        return _row_tap(dict(row))

    async def ops_counters(self, since: datetime) -> list[dict[str, Any]]:
        floor = since.date().isoformat()
        return [{"day": day, **values} for day, values in sorted(self.activity.items()) if day >= floor]

    async def pending_approvals(self) -> int:
        return sum(1 for row in self.taps.values() if row.get("status") == "staged")

    async def list_enrichment_jobs(self, limit: int, cursor: str | None = None
                                   ) -> tuple[list[dict[str, Any]], str | None]:
        key = None
        if cursor:
            key = _decode_job_cursor(cursor)
            if key is None:
                raise ApiError(422, ErrorCode.INVALID_BODY, "cursor is not one this endpoint issued.")
        rows = sorted(self.jobs, key=lambda r: (r["created_at"], str(r["id"])), reverse=True)
        if key is not None:
            rows = [r for r in rows if (r["created_at"], str(r["id"])) < key]
        page = rows[:limit]
        next_cursor = _encode_job_cursor(page[-1]) if len(rows) > limit and page else None
        return [_row_enrichment_job(r) for r in page], next_cursor

    # -- test helpers ----------------------------------------------------------------

    def writes(self) -> list[tuple[str, str, tuple[Any, ...]]]:
        return [s for s in self.statements if s[0] == "execute"]


class FakeAccess:
    def __init__(self) -> None:
        self.repos: dict[str, FakeTenant] = {}
        self.opened_keys: list[str] = []

    async def repo(self, org_id: str, org8: str) -> FakeTenant:
        if derive_org8(org_id) != org8:
            raise PermissionError("org8 does not belong to this organisation id")
        self.opened_keys.append(org8)
        return self.repos.setdefault(org_id, FakeTenant(org_id, org8))


# --------------------------------------------------------------------------------------
# harness
# --------------------------------------------------------------------------------------


def _org_settings() -> dict[str, Any]:
    """A full-day window and no spacing so the policy answer depends on the rows, not the clock."""
    return {"whatsapp_daily_cap": 10, "whatsapp_hourly_cap": 2, "whatsapp_min_spacing_seconds": 0,
            "send_window_start_local": "00:00:00", "send_window_end_local": "24:00:00",
            "timezone": "Asia/Kolkata", "automation_enabled": 1, "tap_ttl_seconds": 60}


class Harness:
    def __init__(self) -> None:
        self.settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
        # A fixed noon clock: the send-window arithmetic is real, its input is not the wall clock.
        # Patched on the store module, which is where `evaluate` and `outreach_context` look it up.
        self.clock = LocalClock(epoch=NOW, offset_s=19800,
                                label=time.strftime("%Y-%m-%d 12:00:00", time.gmtime(NOW + 19800)),
                                source="test",
                                day=time.strftime("%Y-%m-%d", time.gmtime(NOW + 19800)),
                                minute_of_day=720)
        self._clock_patch = mock.patch("app.services.messaging_store.local_now",
                                       return_value=self.clock)
        self._clock_patch.start()
        self.control = FakeControl()
        self.access = FakeAccess()
        self.sink = RecordingSink()
        self.idempotency = FakeIdempotency()
        self.tokens = TokenService(self.settings.jwt_secret)
        self.app = create_app(self.settings, overrides={
            "control": self.control,
            "tenants": self.access,
            "tokens": self.tokens,
            "tenancy": Tenancy(self.settings, self.control, self.tokens, self.access),
            "limiter": RateLimiter(self.control, self.settings),
            "audit": AuditWriter(self.sink),
            "idempotency": self.idempotency,
            "extras": {},
        })
        self.client: TestClient = TestClient(self.app, base_url="http://testserver",
                                             raise_server_exceptions=True)
        self.client.__enter__()
        for org in (ORG_A, ORG_B):
            org8 = derive_org8(org)
            self.control.orgs[org8] = {"id": org, "org8": org8, "status": "active"}
            self.control.settings[org8] = _org_settings()
        for user, org in ((USER_A, ORG_A), (USER_B, ORG_B), (VIEWER_B, ORG_B)):
            self.control.users[user] = {"id": user, "org_id": org, "status": "active", "role": "user",
                                        "totp_verified_at": NOW}
        self.control.members[ORG_A] = [{"user_id": USER_A, "role": "founder", "status": "active"}]
        self.control.members[ORG_B] = [{"user_id": USER_B, "role": "founder", "status": "active"},
                                       {"user_id": VIEWER_B, "role": "viewer", "status": "active"}]
        self.who_a = self.login(USER_A, ORG_A, "founder")
        self.who_b = self.login(USER_B, ORG_B, "founder")
        self.viewer_b = self.login(VIEWER_B, ORG_B, "viewer")

    def close(self) -> None:
        self._clock_patch.stop()
        self.client.__exit__(None, None, None)

    def login(self, user_id: str, org_id: str, role: str) -> dict[str, str]:
        org8 = derive_org8(org_id)
        jti = new_id()
        token = self.tokens.issue(sub=user_id, jti=jti, typ="access", ttl=900, org8=org8, role=role)
        self.control.sessions[jti] = {"jti": jti, "sub": user_id, "typ": "access", "org8": org8,
                                      "role": role, "kind": "user", "expires_at": NOW + 900,
                                      "revoked_at": None}
        return {"user_id": user_id, "org_id": org_id, "org8": org8, "token": token, "csrf": CSRF}

    def call(self, method: str, url: str, who: dict[str, str], *, json_body: Any = None,
             params: Any = None, headers: dict[str, str] | None = None) -> Any:
        merged = {"origin": ORIGIN, "x-kalki-csrf": who["csrf"],
                  "cookie": f"{self.settings.COOKIE_ACCESS}={who['token']}; "
                            f"{self.settings.COOKIE_CSRF}={who['csrf']}"}
        merged.update(headers or {})
        return self.client.request(method, url, json=json_body, params=params, headers=merged)

    def repo(self, org_id: str) -> FakeTenant:
        return self.access.repos.setdefault(org_id, FakeTenant(org_id, derive_org8(org_id)))


@pytest.fixture
def h() -> Iterator[Harness]:
    harness = Harness()
    try:
        yield harness
    finally:
        harness.close()


# --------------------------------------------------------------------------------------
# seeding
# --------------------------------------------------------------------------------------


def seed_whatsapp(h: Harness, org_id: str = ORG_A, *, suffix: str = "1",
                  window_expires_at: int = NOW + 3600) -> dict[str, str]:
    """One consenting lead, one approved template, one connected binding, one open thread."""
    tenant = h.repo(org_id)
    entity_id = f"ent_{suffix}"
    binding_id = f"bind_{suffix}"
    conversation_id = f"conv_{suffix}"
    tenant.entities[entity_id] = {
        "id": entity_id, "org_id": org_id, "name": f"Ravi {suffix}", "phone": f"+{PHONE}",
        "phone_e164": None, "whatsapp_e164": PHONE, "email": None, "entity_role": "consumer",
        "suppression_reason": None}
    tenant.templates[(TEMPLATE, "en")] = {
        "id": f"tpl_{suffix}", "org_id": org_id, "name": TEMPLATE, "language": "en",
        "category": "utility", "status": "approved", "rejection_reason": None, "variable_count": 1,
        "variables_json": ["name"], "body_hash": "a" * 64,
        "body_preview": "Hello {{1}}, your order is ready.", "remote_ref": "r1",
        "last_synced_at": NOW, "created_at": NOW, "updated_at": NOW}
    tenant.bindings.append({
        "id": binding_id, "org_id": org_id, "binding_kind": "cloud_api", "wa_account_ref": "acct",
        "phone_number_ref": "num", "phone_e164": PHONE, "display_name": "Main line",
        "verified_business": 1, "limit_tier": "TIER_1K", "limit_daily": 1000,
        "quality_rating": "GREEN", "status": "connected", "credential_ref": None,
        "webhook_state": "verified", "last_error_code": None, "connected_at": NOW,
        "disconnected_at": None, "created_at": NOW, "updated_at": NOW})
    tenant.consents[entity_id] = {
        "id": f"consent_{suffix}", "org_id": org_id, "entity_id": entity_id, "channel": "whatsapp",
        "state": "granted", "source": "form", "proof_text": "checked the box", "proof_hash": "b" * 64,
        "target_e164": PHONE, "granted_at": NOW, "withdrawn_at": None, "created_at": NOW}
    tenant.conversations[conversation_id] = {
        "id": conversation_id, "org_id": org_id, "entity_id": entity_id, "channel": "whatsapp",
        "binding_id": binding_id, "status": "open", "unread_count": 2, "assigned_to": "",
        "last_inbound_at": NOW, "last_outbound_at": NOW, "last_activity_at": NOW,
        "closed_at": None, "window_expires_at": window_expires_at, "created_at": NOW}
    tenant.events.extend([
        {"id": 1, "org_id": org_id, "message_id": 5, "conversation_id": conversation_id,
         "provider_message_id": "p1", "event_type": "received", "occurred_at": NOW,
         "received_at": NOW, "sequence": 0},
        {"id": 2, "org_id": org_id, "message_id": 5, "conversation_id": conversation_id,
         "provider_message_id": "p1", "event_type": "read", "occurred_at": NOW + 1,
         "received_at": NOW + 1, "sequence": 1},
    ])
    return {"tenant": tenant, "entity_id": entity_id, "binding_id": binding_id,
            "conversation_id": conversation_id}


# --------------------------------------------------------------------------------------
# authentication and roles
# --------------------------------------------------------------------------------------


def test_every_new_route_requires_a_session(h: Harness) -> None:
    cases = (("GET", "/api/v1/whatsapp/binding", None), ("POST", "/api/v1/whatsapp/binding", {}),
             ("DELETE", "/api/v1/whatsapp/binding", None), ("GET", "/api/v1/whatsapp/templates", None),
             ("POST", "/api/v1/outreach/preview", {}), ("POST", "/api/v1/outreach/send", {}),
             ("GET", "/api/v1/inbox", None), ("GET", "/api/v1/inbox/x/messages", None),
             ("POST", "/api/v1/inbox/x/messages", {"text": "hi"}),
             ("PATCH", "/api/v1/inbox/x", {"status": "open"}))
    for method, path, body in cases:
        response = h.client.request(method, path, json=body)
        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["error"]["code"] in {"unauthenticated", "session_expired"}


def test_a_viewer_reads_the_lane_and_is_refused_every_write(h: Harness) -> None:
    seed_whatsapp(h, ORG_B, suffix="b")
    read = h.call("GET", "/api/v1/whatsapp/binding", h.viewer_b)
    assert read.status_code == 200
    # The masked number is the only form a viewer (or anyone) receives.
    assert read.json()["binding"]["phone_tail"] == "3210"
    assert PHONE not in read.text
    assert h.call("GET", "/api/v1/whatsapp/templates", h.viewer_b).status_code == 200
    assert h.call("GET", "/api/v1/inbox", h.viewer_b).status_code == 200
    for method, path, body in (
            ("POST", "/api/v1/whatsapp/binding", {"account_ref": "a"}),
            ("DELETE", "/api/v1/whatsapp/binding", None),
            ("POST", "/api/v1/outreach/send",
             {"entity_id": "ent_b", "template_name": TEMPLATE, "variables": ["x"]}),
            ("POST", "/api/v1/inbox/conv_b/messages", {"text": "hi"}),
            ("PATCH", "/api/v1/inbox/conv_b", {"status": "closed"})):
        refused = h.call(method, path, h.viewer_b, json_body=body)
        assert refused.status_code == 403, (method, path, refused.text)
        assert refused.json()["error"]["code"] == "forbidden"


# --------------------------------------------------------------------------------------
# tenancy
# --------------------------------------------------------------------------------------


def test_a_foreign_thread_is_absent_not_forbidden(h: Harness) -> None:
    seeded = seed_whatsapp(h, ORG_A)
    cid = seeded["conversation_id"]

    assert h.call("GET", "/api/v1/inbox", h.who_b).json()["items"] == []
    for method, path, body in (
            ("GET", f"/api/v1/inbox/{cid}/messages", None),
            ("POST", f"/api/v1/inbox/{cid}/messages", {"text": "hello"}),
            ("PATCH", f"/api/v1/inbox/{cid}", {"status": "closed"})):
        response = h.call(method, path, h.who_b, json_body=body)
        assert response.status_code == 404, (method, response.text)
        assert response.json()["error"]["code"] == "not_found"

    # A's own thread still reads and still belongs to A.
    mine = h.call("GET", "/api/v1/inbox", h.who_a).json()
    assert [item["id"] for item in mine["items"]] == [cid]
    assert h.call("GET", f"/api/v1/inbox/{cid}/messages", h.who_a).status_code == 200
    assert h.repo(ORG_A).conversations[cid]["status"] == "open"
    assert h.repo(ORG_A).conversations[cid]["org_id"] == ORG_A


def test_every_tenant_statement_is_bound_to_the_sessions_org(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    assert h.call("GET", "/api/v1/inbox", h.who_a).status_code == 200
    assert h.call("GET", "/api/v1/inbox/conv_1/messages", h.who_a).status_code == 200
    for kind, sql, params in h.repo(ORG_A).statements:
        assert ORG_A in params, (kind, sql, params)
        assert ORG_B not in params
    # ...and the other tenant's handle was never even opened for A's requests.
    assert derive_org8(ORG_B) not in h.access.opened_keys


def test_an_org_id_in_a_body_is_refused_before_any_sql(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    before = len(h.repo(ORG_A).statements)
    for path, body in (
            ("/api/v1/outreach/preview",
             {"entity_id": "ent_1", "template_name": TEMPLATE, "org_id": ORG_B}),
            ("/api/v1/inbox/conv_1", {"status": "open", "org_id": ORG_B}),
            ("/api/v1/whatsapp/binding", {"account_ref": "a", "org_id": ORG_B})):
        response = h.call("POST" if path != "/api/v1/inbox/conv_1" else "PATCH", path, h.who_a,
                          json_body=body)
        assert response.status_code == 422, (path, response.text)
        assert response.json()["error"]["code"] == "invalid_body"
    assert len(h.repo(ORG_A).statements) == before


# --------------------------------------------------------------------------------------
# input allowlists
# --------------------------------------------------------------------------------------


def test_outreach_inputs_are_strict() -> None:
    ok = OutreachPreviewIn(entity_id="ent_1", template_name=TEMPLATE, variables=["Ravi"])
    assert ok.language == "en"
    for bad in (
            {"entity_id": "bad id", "template_name": TEMPLATE},
            {"entity_id": "ent_1", "template_name": "Bad-Name"},
            {"entity_id": "ent_1", "template_name": TEMPLATE, "language": "english"},
            {"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["nine"] * 9},
            {"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["x" * 301]},
            {"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["line\nbreak"]},
            {"entity_id": "ent_1", "template_name": TEMPLATE, "campaign_id": "../etc"},
            {"entity_id": "ent_1", "template_name": TEMPLATE, "org_id": ORG_A}):
        with pytest.raises(ValidationError):
            OutreachPreviewIn(**bad)
    with pytest.raises(ValidationError):
        OutreachSendIn(entity_id="ent_1", template_name=TEMPLATE, note="n" * 401)


def test_inbox_patch_is_an_allowlist_with_at_least_one_field() -> None:
    with pytest.raises(ValidationError):
        ConversationPatchIn()
    with pytest.raises(ValidationError):
        ConversationPatchIn(unread_count=3)
    with pytest.raises(ValidationError):
        ConversationPatchIn(org_id=ORG_A)
    with pytest.raises(ValidationError):
        ConversationPatchIn(status="sleeping")
    patch = ConversationPatchIn(assigned_to=None)
    assert "assigned_to" in patch.model_fields_set
    assert ConversationPatchIn(status="closed", read=True).status == "closed"


def test_binding_payload_validates_phone_and_secret() -> None:
    with pytest.raises(ValidationError):
        BindingWriteIn(account_ref="a", phone="12345")
    with pytest.raises(ValidationError):
        BindingWriteIn(account_ref="a", phone="0123456789")
    # Display punctuation is normalised away before the strict E.164 pattern sees it.
    assert BindingWriteIn(account_ref="a", phone="+91 98765-43210").phone == "+919876543210"
    with pytest.raises(ValidationError):
        BindingWriteIn(account_ref="a", credential="short")
    with pytest.raises(ValidationError):
        BindingWriteIn(account_ref="a", credential="x" * 3001)
    with pytest.raises(ValidationError):
        BindingWriteIn(account_ref="a", binding_kind="carrier_pigeon")
    model = BindingWriteIn(account_ref="a", credential="a-real-secret-value")
    assert "a-real-secret-value" not in repr(model)


# --------------------------------------------------------------------------------------
# preview: deterministic, hashed, read-only
# --------------------------------------------------------------------------------------


def test_preview_renders_the_exact_body_and_a_stable_hash(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    body = {"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]}
    first = h.call("POST", "/api/v1/outreach/preview", h.who_a, json_body=body)
    second = h.call("POST", "/api/v1/outreach/preview", h.who_a, json_body=body)
    assert first.status_code == 200, first.text
    one, two = first.json(), second.json()
    assert one["render"] == "Hello Ravi, your order is ready."
    assert one["render_sha256"] == hashlib.sha256(one["render"].encode("utf-8")).hexdigest()
    assert one["render_sha256"] == two["render_sha256"]
    expected = grant_digest(send_grant_body(entity_id="ent_1", campaign_id=None,
                                           template_name=TEMPLATE, language="en", variables=["Ravi"]))
    assert one["grant"]["body_sha256"] == expected == two["grant"]["body_sha256"]
    assert one["grant"]["canonical_body"]["variables"] == ["Ravi"]
    assert one["policy"]["allowed"] is True, one["policy"]
    assert one["sends"] is False and one["staged"] is False
    # Different substitution, different digest.
    other = h.call("POST", "/api/v1/outreach/preview", h.who_a,
                   json_body={**body, "variables": ["Sita"]})
    assert other.json()["grant"]["body_sha256"] != expected
    # Read-only: not one INSERT/UPDATE reached the tenant.
    assert not [s for s in h.repo(ORG_A).statements if s[0] == "execute"], h.repo(ORG_A).statements
    assert h.repo(ORG_A).taps == {} and h.repo(ORG_A).outbox == []


def test_preview_reports_a_missing_consent_instead_of_sending(h: Harness) -> None:
    seeded = seed_whatsapp(h, ORG_A)
    del seeded["tenant"].consents["ent_1"]
    answer = h.call("POST", "/api/v1/outreach/preview", h.who_a,
                    json_body={"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]})
    assert answer.status_code == 200
    policy = answer.json()["policy"]
    assert policy["allowed"] is False
    codes = {refusal["code"] for refusal in policy["refusals"]}
    assert "consent_required" in codes


def test_cursor_codec_round_trips_and_refuses_garbage() -> None:
    encoded = encode_cursor(NOW, "conv_1")
    moment, row_id = decode_cursor(encoded)  # type: ignore[misc]
    assert int(moment.timestamp()) == NOW and row_id == "conv_1"
    assert decode_cursor(None) is None
    for bad in ("not-base64!!", "Zm9v", "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA="):
        with pytest.raises(ApiError) as caught:
            decode_cursor(bad)
        assert caught.value.status == 422


# --------------------------------------------------------------------------------------
# send: stages, never sends; refuses before consuming
# --------------------------------------------------------------------------------------


def _staged(h: Harness) -> tuple[dict[str, Any], dict[str, Any], str]:
    seeded = seed_whatsapp(h, ORG_A)
    response = h.call("POST", "/api/v1/outreach/send", h.who_a,
                      json_body={"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]})
    assert response.json()["sends"] is False
    tap = response.json()
    row = h.repo(ORG_A).taps[tap["tap_id"]]
    return seeded, tap, row["body_sha256"]


def test_send_stages_one_tap_and_is_idempotent_by_digest(h: Harness) -> None:
    _seeded, first, digest = _staged(h)
    assert first["state"] == "staged"
    assert first["action"] == SEND_OPERATION and first["path"] == SEND_PATH
    assert first["body_sha256"] == digest
    outbox = h.repo(ORG_A).outbox
    assert len(outbox) == 1 and outbox[0]["kind"] == "tap_request"
    assert json.loads(outbox[0]["payload"])["tap_id"] == first["tap_id"]

    again = h.call("POST", "/api/v1/outreach/send", h.who_a,
                   json_body={"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]})
    assert again.status_code == 202
    assert again.json()["tap_id"] == first["tap_id"] and again.json()["reused"] is True
    assert len(h.repo(ORG_A).taps) == 1
    assert len(h.repo(ORG_A).outbox) == 1


def test_send_with_a_capability_refuses_before_burning_it_without_a_provider(h: Harness) -> None:
    _seeded, staged, digest = _staged(h)
    tap_id = staged["tap_id"]
    row = h.repo(ORG_A).taps[tap_id]
    row["status"] = "approved"
    capability, _ = h.app.state.svc.caps.issue(
        tap_id=tap_id, method="POST", path=SEND_PATH, action=SEND_OPERATION,
        body=send_grant_body(entity_id="ent_1", campaign_id=None, template_name=TEMPLATE,
                             language="en", variables=["Ravi"]))
    refused = h.call("POST", "/api/v1/outreach/send", h.who_a,
                     json_body={"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]},
                     headers={"x-kalki-capability": capability})
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "provider_not_configured"
    assert h.repo(ORG_A).taps[tap_id]["status"] == "approved", "the approval was consumed by a refusal"

    # A lane that exists is only a marker in this build: the gateway still never calls it, it
    # consumes the tap and records the handoff in the outbox for the worker.
    h.app.state.svc.extras["outreach_provider"] = object()
    dispatched = h.call("POST", "/api/v1/outreach/send", h.who_a,
                        json_body={"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]},
                        headers={"x-kalki-capability": capability})
    assert dispatched.status_code == 202, dispatched.text
    assert dispatched.json()["state"] == "dispatched"
    assert h.repo(ORG_A).taps[tap_id]["status"] == "consumed"
    assert h.repo(ORG_A).outbox[-1]["kind"] == "job_update"


def test_send_refuses_a_policy_answer_instead_of_staging(h: Harness) -> None:
    seeded = seed_whatsapp(h, ORG_A)
    seeded["tenant"].consents["ent_1"]["state"] = "withdrawn"
    refused = h.call("POST", "/api/v1/outreach/send", h.who_a,
                     json_body={"entity_id": "ent_1", "template_name": TEMPLATE, "variables": ["Ravi"]})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "consent_withdrawn"
    assert h.repo(ORG_A).taps == {}


# --------------------------------------------------------------------------------------
# binding: masked, sealed, revocable
# --------------------------------------------------------------------------------------


def test_binding_write_seals_the_secret_and_never_echoes_it(h: Harness) -> None:
    secret = "super-secret-provider-token"
    created = h.call("POST", "/api/v1/whatsapp/binding", h.who_a,
                     json_body={"account_ref": "acct_1", "display_name": "Main line",
                                "phone": "+91 98765 43210", "credential": secret, "label": "primary"})
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["binding"]["phone_tail"] == "3210"
    assert secret not in created.text and PHONE not in created.text
    stored = h.control.credentials
    assert len(stored) == 1 and stored[0]["kind"] == "whatsapp_messaging"
    assert secret not in json.dumps([{k: v for k, v in row.items() if k != "sealed"} for row in stored])
    assert h.repo(ORG_A).bindings[0]["phone_e164"] == PHONE
    assert h.repo(ORG_A).bindings[0]["status"] == "pending"

    read = h.call("GET", "/api/v1/whatsapp/binding", h.who_a)
    assert read.status_code == 200
    assert read.json()["binding"]["phone_tail"] == "3210"
    assert secret not in read.text and PHONE not in read.text

    deleted = h.call("DELETE", "/api/v1/whatsapp/binding", h.who_a)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["disconnected"] is True
    assert h.repo(ORG_A).bindings[0]["status"] == "disconnected"
    assert h.control.credentials[0]["revoked_at"] is not None


def test_a_second_live_credential_is_a_conflict_not_a_silent_rotation(h: Harness) -> None:
    first = h.call("POST", "/api/v1/whatsapp/binding", h.who_a,
                   json_body={"account_ref": "acct_1", "credential": "first-secret-value"})
    assert first.status_code == 200, first.text
    second = h.call("POST", "/api/v1/whatsapp/binding", h.who_a,
                    json_body={"account_ref": "acct_1", "credential": "second-secret-value"})
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "conflict"
    assert len(h.control.credentials) == 1


def test_binding_metadata_updates_in_place_without_a_second_row(h: Harness) -> None:
    assert h.call("POST", "/api/v1/whatsapp/binding", h.who_a,
                  json_body={"account_ref": "acct_1", "display_name": "Old name"}).status_code == 200
    updated = h.call("POST", "/api/v1/whatsapp/binding", h.who_a,
                     json_body={"account_ref": "acct_1", "display_name": "New name",
                                "limit_tier": "TIER_1K"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["binding"]["display_name"] == "New name"
    assert updated.json()["binding"]["limit_tier"] == "TIER_1K"
    assert len(h.repo(ORG_A).bindings) == 1


def test_templates_are_the_mirror_and_read_only(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    tenant = h.repo(ORG_A)
    tenant.templates[("promo", "en")] = {**tenant.templates[(TEMPLATE, "en")], "id": "tpl_2",
                                         "name": "promo", "status": "rejected",
                                         "rejection_reason": "variable too long"}
    approved = h.call("GET", "/api/v1/whatsapp/templates", h.who_a, params={"status": "approved"})
    assert approved.status_code == 200
    assert [item["name"] for item in approved.json()["items"]] == [TEMPLATE]
    assert approved.json()["writable"] is False
    everything = h.call("GET", "/api/v1/whatsapp/templates", h.who_a).json()
    assert {item["status"] for item in everything["items"]} == {"approved", "rejected"}
    assert h.call("GET", "/api/v1/whatsapp/templates", h.who_a,
                  params={"status": "sending"}).status_code == 422
    mounted = {route.path for route in h.app.routes if isinstance(route, APIRoute)}
    assert "/api/v1/whatsapp/templates" in mounted
    assert not [route for route in h.app.routes
                if isinstance(route, APIRoute) and route.path == "/api/v1/whatsapp/templates"
                and route.methods - {"GET"}]


# --------------------------------------------------------------------------------------
# inbox: cursor page, patch allowlist, staged reply
# --------------------------------------------------------------------------------------


def test_inbox_pages_by_cursor_and_filters(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    tenant = h.repo(ORG_A)
    tenant.conversations["conv_2"] = {**tenant.conversations["conv_1"], "id": "conv_2",
                                      "last_activity_at": NOW + 10, "status": "closed"}
    first = h.call("GET", "/api/v1/inbox", h.who_a, params={"limit": 1})
    assert first.status_code == 200, first.text
    page = first.json()
    assert [item["id"] for item in page["items"]] == ["conv_2"]
    assert page["has_more"] is True and page["next_cursor"]
    second = h.call("GET", "/api/v1/inbox", h.who_a,
                    params={"limit": 1, "cursor": page["next_cursor"]})
    assert [item["id"] for item in second.json()["items"]] == ["conv_1"]
    closed = h.call("GET", "/api/v1/inbox", h.who_a, params={"status": "closed", "channel": "whatsapp"})
    assert [item["id"] for item in closed.json()["items"]] == ["conv_2"]
    assert h.call("GET", "/api/v1/inbox", h.who_a, params={"cursor": "garbage"}).status_code == 422


def test_thread_feed_pages_events_oldest_first(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    first = h.call("GET", "/api/v1/inbox/conv_1/messages", h.who_a, params={"limit": 1})
    assert first.status_code == 200, first.text
    page = first.json()
    assert [item["event_type"] for item in page["items"]] == ["received"]
    assert page["has_more"] is True and page["next_cursor"]
    second = h.call("GET", "/api/v1/inbox/conv_1/messages", h.who_a,
                    params={"limit": 1, "cursor": page["next_cursor"]})
    assert [item["event_type"] for item in second.json()["items"]] == ["read"]


def test_patch_assigns_closes_and_marks_read(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    assigned = h.call("PATCH", "/api/v1/inbox/conv_1", h.who_a,
                      json_body={"assigned_to": USER_A})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assigned_to"] == USER_A

    read = h.call("PATCH", "/api/v1/inbox/conv_1", h.who_a, json_body={"read": True})
    assert read.json()["unread_count"] == 0
    assert h.call("PATCH", "/api/v1/inbox/conv_1", h.who_a,
                  json_body={"read": False}).status_code == 422

    closed = h.call("PATCH", "/api/v1/inbox/conv_1", h.who_a, json_body={"status": "closed"})
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert h.repo(ORG_A).conversations["conv_1"]["closed_at"] is not None

    stranger = h.call("PATCH", "/api/v1/inbox/conv_1", h.who_a,
                      json_body={"assigned_to": "99999999-0000-4000-8000-000000000999"})
    assert stranger.status_code == 404
    assert h.call("PATCH", "/api/v1/inbox/conv_1", h.who_a,
                  json_body={"unread_count": 9}).status_code == 422


def test_reply_stages_a_tap_inside_the_window_and_refuses_outside_it(h: Harness) -> None:
    seed_whatsapp(h, ORG_A)
    staged = h.call("POST", "/api/v1/inbox/conv_1/messages", h.who_a,
                    json_body={"text": "On it, Ravi.", "note": "answer the order question"})
    assert staged.status_code == 202, staged.text
    answer = staged.json()
    assert answer["sends"] is False and answer["state"] == "staged"
    tap = h.repo(ORG_A).taps[answer["tap_id"]]
    assert tap["operation"] == REPLY_OPERATION
    assert tap["path"] == "/api/v1/inbox/conv_1/messages"
    assert tap["body_sha256"] == grant_digest(reply_grant_body(
        conversation_id="conv_1", entity_id="ent_1", text="On it, Ravi."))
    assert h.repo(ORG_A).outbox[-1]["kind"] == "tap_request"

    h.repo(ORG_A).conversations["conv_1"]["window_expires_at"] = NOW - 1
    refused = h.call("POST", "/api/v1/inbox/conv_1/messages", h.who_a,
                     json_body={"text": "One more thing."})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "outside_service_window"


# --------------------------------------------------------------------------------------
# render/digest helpers: the same text, the same number, every time
# --------------------------------------------------------------------------------------


def test_render_and_digest_are_deterministic_across_key_order() -> None:
    preview = "Hi {{1}}, invoice {{2}} is due."
    assert render_body(preview, ["Ravi", "42"]) == "Hi Ravi, invoice 42 is due."
    assert render_body(preview, ["Ravi"]) == "Hi Ravi, invoice  is due."
    left = {"entity_id": "e1", "template_name": TEMPLATE, "variables": ["Ravi"],
            "campaign_id": "c1", "language": "en"}
    right = {"language": "en", "campaign_id": "c1", "variables": ["Ravi"],
             "template_name": TEMPLATE, "entity_id": "e1"}
    assert grant_digest(left) == grant_digest(right)
    assert grant_digest(left) != grant_digest({**left, "variables": ["Sita"]})


# --------------------------------------------------------------------------------------
# taps / enrichment queue / ops counters / branding
# --------------------------------------------------------------------------------------


def _utc(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None)


def _ist_today() -> str:
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()


def _seed_tap(h: Harness, org_id: str, tap_id: str, *, status: str = "staged",
              staged_at: int = NOW, operation: str = "email.send") -> dict[str, Any]:
    row = {"id": tap_id, "org_id": org_id, "operation": operation, "method": "POST",
           "path": "/api/v1/outreach/send", "body_sha256": hashlib.sha256(tap_id.encode()).hexdigest(),
           "capability_hash": None, "staged_at": _utc(staged_at), "expires_at": _utc(staged_at + 600),
           "consumed_at": None, "rejected_at": None, "approved_by": None, "status": status,
           "recipient_preview": "Ravi · 3210", "entity_id": None, "campaign_id": None,
           "result_ref": None, "reject_reason": None}
    h.repo(org_id).taps[tap_id] = row
    return row


def _seed_job(h: Harness, org_id: str, job_id: str, *, created_at: int, hop: int = 2) -> None:
    h.repo(org_id).jobs.append({
        "id": job_id, "org_id": org_id, "entity_id": f"ent_{job_id}", "status": "running",
        "ram_peak_mb": 128, "hop": hop, "started_at": _utc(created_at), "finished_at": None,
        "error_text": None, "created_at": _utc(created_at)})


def test_the_four_console_reads_require_a_session(h: Harness) -> None:
    for path in ("/api/v1/org/brand", "/api/v1/taps", "/api/v1/ops/counters", "/api/v1/enrich/jobs"):
        response = h.client.get(path)
        assert response.status_code == 401, (path, response.text)
        assert response.json()["error"]["code"] in {"unauthenticated", "session_expired"}


def test_an_unopenable_tenant_database_is_a_503_not_a_500(h: Harness) -> None:
    async def refuse(org_id: str, org8: str) -> Any:
        raise DbUnavailable(f"tenant pool {org8}")

    h.access.repo = refuse  # type: ignore[method-assign]
    response = h.call("GET", "/api/v1/taps", h.who_a)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "service_unavailable"


def test_brand_reads_the_control_row_and_stays_inside_the_org(h: Harness) -> None:
    h.control.branding[h.who_a["org8"]] = {"org8": h.who_a["org8"], "name": "Acme",
                                           "accent": "#112233", "wordmark": "AC",
                                           "logo_data_url": None}
    mine = h.call("GET", "/api/v1/org/brand", h.who_a)
    assert mine.status_code == 200, mine.text
    assert mine.json()["name"] == "Acme" and mine.json()["accent"] == "#112233"
    # B has no branding row: the store's absence is the router's 409, never A's row.
    assert h.call("GET", "/api/v1/org/brand", h.who_b).status_code == 409

    saved = h.call("PUT", "/api/v1/org/brand", h.who_a,
                   json_body={"name": "Acme Two", "accent": "#445566", "wordmark": "A2",
                              "logo_data_url": ""})
    assert saved.status_code == 200, saved.text
    assert saved.json()["name"] == "Acme Two" and saved.json()["accent"] == "#445566"
    assert h.call("PUT", "/api/v1/org/brand", h.viewer_b,
                  json_body={"name": "Nope", "accent": "", "wordmark": "",
                             "logo_data_url": ""}).status_code == 403


def test_tap_list_is_org_scoped_and_speaks_the_ddl_status(h: Harness) -> None:
    _seed_tap(h, ORG_A, "tap_a1")
    _seed_tap(h, ORG_B, "tap_b1")
    mine = h.call("GET", "/api/v1/taps", h.who_a)
    assert mine.status_code == 200, mine.text
    assert [tap["id"] for tap in mine.json()] == ["tap_a1"]
    assert mine.json()[0]["status"] == "staged"
    assert [tap["id"] for tap in h.call("GET", "/api/v1/taps", h.who_b).json()] == ["tap_b1"]

    # `pending` is an alias the query accepts; the answer never echoes it back.
    alias = h.call("GET", "/api/v1/taps", h.who_a, params={"status": "pending"})
    assert [tap["id"] for tap in alias.json()] == ["tap_a1"]
    assert h.call("GET", "/api/v1/taps", h.who_a, params={"status": "bogus"}).status_code == 422
    assert h.call("GET", "/api/v1/taps", h.who_a, params={"limit": 0}).status_code == 422


def test_a_staged_tap_is_decidable_and_a_second_decision_is_a_conflict(h: Harness) -> None:
    _seed_tap(h, ORG_A, "tap_a1")
    first = h.call("POST", "/api/v1/taps/tap_a1/approve", h.who_a, json_body={"reason": "looks right"})
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "approved"
    second = h.call("POST", "/api/v1/taps/tap_a1/approve", h.who_a, json_body={"reason": "again"})
    assert second.status_code == 409, second.text
    assert h.repo(ORG_A).taps["tap_a1"]["status"] == "approved"


def test_enrich_jobs_are_org_scoped_and_page_by_keyset(h: Harness) -> None:
    for index in range(3):
        _seed_job(h, ORG_A, f"job_a{index}", created_at=NOW - index)
    _seed_job(h, ORG_B, "job_b0", created_at=NOW, hop=1)

    first = h.call("GET", "/api/v1/enrich/jobs", h.who_a, params={"limit": 2})
    assert first.status_code == 200, first.text
    page = first.json()
    assert [row["job_id"] for row in page["items"]] == ["job_a0", "job_a1"]
    assert page["items"][0]["stage"] == 1
    assert page["next_cursor"]

    second = h.call("GET", "/api/v1/enrich/jobs", h.who_a,
                    params={"limit": 2, "cursor": page["next_cursor"]})
    assert [row["job_id"] for row in second.json()["items"]] == ["job_a2"]
    assert second.json()["next_cursor"] is None
    assert [row["job_id"] for row in h.call("GET", "/api/v1/enrich/jobs", h.who_b).json()["items"]] == ["job_b0"]

    assert h.call("GET", "/api/v1/enrich/jobs", h.who_a, params={"cursor": "garbage"}).status_code == 422
    assert h.call("GET", "/api/v1/enrich/jobs", h.who_a, params={"limit": 51}).status_code == 422


def test_ops_counters_fill_the_window_and_keep_the_snapshot_out_of_totals(h: Harness) -> None:
    today = _ist_today()
    yesterday = (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    h.repo(ORG_A).activity = {
        today: {"leads": 4, "consumers_found": 4, "sent": 3, "replies": 2, "hot": 1,
                "enriched": 2, "verified": 1, "taps_staged": 2, "taps_approved": 1, "crm_written": 1},
        yesterday: {"leads": 1, "consumers_found": 1, "sent": 1},
    }
    _seed_tap(h, ORG_A, "tap_waiting")

    response = h.call("GET", "/api/v1/ops/counters", h.who_a, params={"days": 2})
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["day"] for item in body["items"]] == [today, yesterday]
    assert body["items"][0]["leads"] == 4 and body["items"][0]["consumers_found"] == 4
    assert body["items"][0]["replies"] == 2 and body["items"][0]["hot"] == 1
    assert body["items"][0]["approvals_pending"] == 1
    assert body["items"][1]["leads"] == 1 and body["items"][1]["sent"] == 1
    assert body["items"][1]["approvals_pending"] == 1  # snapshot, repeated for a one-row renderer
    assert body["totals"]["leads"] == 5 and body["totals"]["approvals_pending"] == 1
    assert body["days"] == 2

    # B has no rows, but the window is still complete and every number is zero.
    other = h.call("GET", "/api/v1/ops/counters", h.who_b, params={"days": 2}).json()
    assert [item["day"] for item in other["items"]] == [today, yesterday]
    assert all(item["leads"] == 0 and item["approvals_pending"] == 0 for item in other["items"])
    for bad in ({"days": 0}, {"days": 32}):
        assert h.call("GET", "/api/v1/ops/counters", h.who_a, params=bad).status_code == 422

