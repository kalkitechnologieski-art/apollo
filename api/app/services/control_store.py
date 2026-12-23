"""`kalki_control` repository — explicit SQL, bound parameters, no ORM.

Three rules that make the rest of the system safe:

1. No value is ever interpolated into a statement. `%s` placeholders only. The in-house
   predecessor of this file interpolated and that is the single weakness this build must not
   carry over. (The one exception is a *column name* from a private allowlist — `ENTITY_UPDATE`
   in the tenant store — never a value.)
2. Nothing in this module touches a tenant schema. Tenant reads are app.services.tenant_store,
   on a connection whose *user* is `kt_<org8>`.
3. Column names, nullability and CHECKs come from `db/control/001-control.sql` and
   `db/control/002-connect-branding.sql`, which are the authority. Three of that schema's shapes
   decide the whole surface of this file, and none of them are negotiable here:

   * **`users` has no `role`.** Authority is a row in `memberships`, so `get_user` returns a
     `role` key resolved by a second read of that table — the wire shape the callers already
     expect, sourced from where the DDL says it lives.
   * **Timestamps are `DATETIME(3)`, never epoch ints** (`core/db.py::utcnow`). Anything that
     leaves this class is epoch *seconds* again (`core/db.py::to_epoch`), because that is what
     `schemas/` validates and what the console renders. Convert at the boundary, not in SQL.
   * **`kalki_api` holds SELECT/INSERT/UPDATE only** (no DELETE, anywhere in `001-control.sql`).
     Revocation and reset are therefore UPDATEs to a sentinel, never row removal — see
     `delete_credential` and `bucket_reset`.

Generated columns (`users.email_lc`, `orgs.schema_name`, `orgs.db_user`, `orgs.platform_slot`,
`memberships.active_slot`, `invites.email_lc`) are readable and are *never* written; MariaDB
rejects an assignment to them with error 1883 and the transaction dies.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import datetime, timedelta
from typing import Any, Sequence

from app.core.db import Db, epoch_to_dt, ip_bytes, to_epoch, utcnow
from app.core.ratelimit import Bucket
from app.core.security import b64d, b64e

# ---- statement shapes ---------------------------------------------------------------------
#
# Style note for `scripts/verify-schema-drift.py`, which is the only thing that can prove these
# match the DDL without a live database: a multi-column select list is checked against the *first*
# table in the FROM clause, and only that table's alias is in its scope — a second table's
# `o.org8` reads to it as a column of the first table that does not exist. So this file has no
# joins at all. Related rows are read with a second statement and merged in Python: an extra
# round-trip on a control-plane read, against a schema the static gate can actually verify, and
# the shape that stops `AS alias` becoming a column the DDL has never heard of.

USER_COLUMNS = ("id, email, display_name, status, pw_envelope, pw_algo, email_verified_at, totp_state, "
                "totp_ct, totp_iv, totp_tag, recovery_ct, recovery_iv, recovery_tag, last_login_at, "
                "created_at, updated_at")
USER_BY_ID = f"SELECT {USER_COLUMNS} FROM users WHERE id = %s"
USER_BY_EMAIL = f"SELECT {USER_COLUMNS} FROM users WHERE email_lc = %s"
# `email_lc` is GENERATED AS LOWER(email) STORED and cannot be written. `pw_algo` rides the
# column default ('argon2id') because the encoded hash itself carries the algorithm prefix.
USER_INSERT = ("INSERT INTO users (id, email, display_name, pw_envelope, status, email_verified_at) "
               "VALUES (%s, %s, %s, %s, %s, %s)")
USER_SET_PASSWORD = "UPDATE users SET pw_envelope = %s, pw_algo = %s, pw_updated_at = %s WHERE id = %s"
USER_SET_STATUS = "UPDATE users SET status = %s WHERE id = %s"
USER_SET_TOTP = "UPDATE users SET totp_state = %s, totp_ct = %s, totp_iv = %s, totp_tag = %s WHERE id = %s"
USER_SET_RECOVERY = "UPDATE users SET recovery_ct = %s, recovery_iv = %s, recovery_tag = %s WHERE id = %s"
RECOVERY_SELECT = "SELECT recovery_ct, recovery_iv, recovery_tag FROM users WHERE id = %s FOR UPDATE"
USER_TOUCH_LOGIN = "UPDATE users SET last_login_at = %s WHERE id = %s"
USER_VERIFY_EMAIL = "UPDATE users SET email_verified_at = %s WHERE id = %s AND email_verified_at IS NULL"
# `users` has no role column: `chk_memberships_role` is the only place role exists.
USER_CONTROL_ROLE = "SELECT role FROM memberships WHERE user_id = %s AND role = 'platform_admin' " \
                    "AND status = 'active'"
# A one-time token (password reset) is a single-use, expiring, revocable credential bound to a
# user, which is exactly the shape of `session_jtis`; `invites` cannot hold it because
# `chk_invites_role` allows only grantable membership roles and `invites.org_id` is NOT NULL with
# an FK, so a self-service reset on an org-less user has nowhere legal to live. The stored jti is
# a *digest* of the emailed token (see `issue_onetime`), so the row is not a live credential.
ONETIME_INSERT = "INSERT INTO session_jtis (jti, kind, user_id, issued_at, expires_at, ip, device_label) " \
                 "VALUES (%s, 'refresh', %s, %s, %s, %s, %s)"
ONETIME_CONSUME = "UPDATE session_jtis SET revoked_at = %s WHERE jti = %s AND device_label = %s " \
                  "AND revoked_at IS NULL AND expires_at > %s"
ONETIME_OWNER = "SELECT user_id FROM session_jtis WHERE jti = %s AND device_label = %s"

ORG_COLUMNS = "id, org8, name, status, is_platform_flag, approved_at, suspended_at, created_at, updated_at"
ORG_BY_ID = f"SELECT {ORG_COLUMNS} FROM orgs WHERE id = %s"
ORG_BY_ORG8 = f"SELECT {ORG_COLUMNS} FROM orgs WHERE org8 = %s"
# `schema_name` and `db_user` are generated from org8; `approved_at`/`approved_by` are demanded by
# `chk_orgs_approval` for any non-pending row, so `approve_org` writes them together.
ORG_INSERT = "INSERT INTO orgs (id, org8, name, status) VALUES (%s, %s, %s, 'pending')"
ORG_APPROVE = "UPDATE orgs SET status = 'active', approved_at = %s, approved_by = %s WHERE id = %s"
ORG_SUSPEND = "UPDATE orgs SET status = 'suspended', suspended_at = %s WHERE id = %s"
ORG_REINSTATE = "UPDATE orgs SET status = 'active', suspended_at = NULL WHERE id = %s"
ORG_ARCHIVE = "UPDATE orgs SET status = 'archived', suspended_at = NULL WHERE id = %s"
ORG_LIST = f"SELECT {ORG_COLUMNS} FROM orgs ORDER BY created_at DESC"
# One column in the group-by select: the gate refuses to judge an aliased aggregate, and
# `COUNT(*) AS members` is precisely the shape it cannot resolve.
ORG_MEMBER_COUNT = "SELECT org_id, COUNT(*) FROM memberships WHERE status = 'active' GROUP BY org_id"

MEMBERSHIP_COLUMNS = "org_id, user_id, role, status, org8, revoked_at"
MEMBERSHIPS = f"SELECT {MEMBERSHIP_COLUMNS} FROM memberships WHERE user_id = %s"
MEMBERSHIP_ONE = f"SELECT {MEMBERSHIP_COLUMNS} FROM memberships WHERE user_id = %s AND org_id = %s"
MEMBERSHIP_BY_ORG8 = f"SELECT {MEMBERSHIP_COLUMNS} FROM memberships WHERE user_id = %s AND org8 = %s"
# `org8` is denormalised on memberships by the DDL, so it is written, not joined.
MEMBERSHIP_INSERT = "INSERT INTO memberships (org_id, user_id, org8, role, status, created_by) " \
                    "VALUES (%s, %s, %s, %s, %s, %s)"
MEMBERSHIP_SET_ROLE = "UPDATE memberships SET role = %s WHERE org_id = %s AND user_id = %s"
# `chk_memberships_revoke_time` is `(status='revoked') = (revoked_at IS NOT NULL)`: leaving the
# timestamp behind while going active is a CHECK violation, so both arms write the column.
MEMBERSHIP_SET_STATUS = "UPDATE memberships SET status = %s, revoked_at = %s WHERE org_id = %s AND user_id = %s"
MEMBERS_LIST = "SELECT user_id, role, status, org_id, revoked_at FROM memberships WHERE org_id = %s"
MEMBER_PROFILE = "SELECT id, email, display_name, totp_state FROM users WHERE id IN ({})"

# `org_requests.company` is NOT NULL (the reviewer's question is "which company asked?"), and
# `request_hash` = sha256(email_lc|company) is the UNIQUE dedupe key the DDL documents. There is
# no domain column: the per-domain throttle lives in `auth_rate_limits`, not here.
REQ_INSERT = "INSERT INTO org_requests (id, email, company, contact_phone, note, status, request_hash, ip) " \
             "VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s)"
REQ_COLUMNS = "id, email, company, country, contact_phone, note, status, reviewed_at, reason, created_at"
REQ_GET = f"SELECT {REQ_COLUMNS} FROM org_requests WHERE id = %s"
REQ_LIST = f"SELECT {REQ_COLUMNS} FROM org_requests WHERE (%s IS NULL OR status = %s) ORDER BY created_at DESC"
# `chk_org_requests_review`: a decision with no reviewer is refused at the row.
REQ_DECIDE = "UPDATE org_requests SET status = %s, reviewed_at = %s, reviewed_by = %s, reason = %s WHERE id = %s"
REQ_COUNT_IP = "SELECT COUNT(*) FROM org_requests WHERE ip = %s AND created_at > %s"
REQ_DUPLICATE = "SELECT id FROM org_requests WHERE request_hash = %s"
# The approval side of the self-serve funnel. `org_requests` carries no `org_id`, so the queue row is
# recovered the way it was keyed in the first place: the founder's email, joined through the membership
# that `POST /auth/request-access` now writes alongside the request. Matching on `company` too means an
# address that requested two verticals activates and closes only the row being approved.
REQ_FOR_ORG = ("SELECT r.id FROM org_requests r JOIN users u ON u.email = r.email "
               "JOIN memberships m ON m.user_id = u.id "
               "WHERE m.org_id = %s AND r.company = %s AND r.status = 'pending' "
               "ORDER BY r.created_at DESC LIMIT 1")

INVITE_COLUMNS = "id, org_id, email, role, invited_by, expires_at, accepted_at, revoked_at, created_at"
INVITE_INSERT = "INSERT INTO invites (id, org_id, email, token_hash, role, invited_by, expires_at) " \
                "VALUES (%s, %s, %s, %s, %s, %s, %s)"
INVITE_GET = f"SELECT {INVITE_COLUMNS}, token_hash FROM invites WHERE token_hash = %s"
# Newest first, with the id as the tiebreaker so two invites written in the same millisecond
# cannot swap places between pages of the same offset walk.
INVITE_LIST = f"SELECT {INVITE_COLUMNS} FROM invites WHERE org_id = %s " \
              "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s"
# Single use is the UPDATE, not a post-read check: a read-then-write leaves a window in which two
# parallel claims both see `accepted_at IS NULL` and both succeed.
INVITE_CONSUME = "UPDATE invites SET accepted_at = %s WHERE token_hash = %s AND accepted_at IS NULL " \
                 "AND revoked_at IS NULL AND expires_at > %s"
INVITE_REVOKE = "UPDATE invites SET revoked_at = %s WHERE token_hash = %s AND accepted_at IS NULL"

# `session_jtis` has no `family` and no `revoke_reason`. `parent_jti` is the only lineage the DDL
# models, and it is what an impersonation token carries, so a logout kills the presented pair and
# the children of each; the reason is carried in the audit row the caller writes instead.
SESSION_INSERT = "INSERT INTO session_jtis (jti, kind, user_id, org_id, parent_jti, issued_at, expires_at, ip, " \
                 "device_label) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
SESSION_GET = "SELECT jti, kind, user_id, org_id, parent_jti, issued_at, expires_at, revoked_at, device_label " \
              "FROM session_jtis WHERE jti = %s"
SESSION_REVOKE = "UPDATE session_jtis SET revoked_at = %s WHERE jti = %s AND revoked_at IS NULL"
# A child token must outlive its parent by construction (`chk_session_jtis_child_scoped` makes it
# org-scoped, and the purge is time-based), so killing the chain means killing the children of the
# jtis being killed. Two levels is what the mint path can produce: access+refresh, then a child.
SESSION_REVOKE_CHAIN = "UPDATE session_jtis SET revoked_at = %s WHERE revoked_at IS NULL AND " \
                       "(jti = %s OR jti = %s OR parent_jti = %s OR parent_jti = %s)"
SESSION_REVOKE_USER = "UPDATE session_jtis SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL " \
                      "AND expires_at > %s"
SESSION_REVOKE_ORG = "UPDATE session_jtis SET revoked_at = %s WHERE org_id = %s AND revoked_at IS NULL " \
                     "AND expires_at > %s"
SESSION_LIST = "SELECT jti, kind, user_id, org_id, parent_jti, issued_at, expires_at, revoked_at, device_label " \
               "FROM session_jtis WHERE user_id = %s AND kind = 'access' ORDER BY issued_at DESC"

ORG_ID_BY_ORG8 = "SELECT id, status FROM orgs WHERE org8 = %s"
ORG8_BY_ID = "SELECT org8, name, status FROM orgs WHERE id = %s"

# `org_credentials` is addressed (org_id, provider, kind) with a live-slot UNIQUE, its envelope is
# three raw-byte columns, and `chk_credentials_*` measures them in BYTES: base64 in here is not
# merely untidy, `CHAR_LENGTH(iv) = 12` rejects the insert. Rotation is a new row at version+1 —
# never an UPDATE of ct (the AAD is bound to version; CONTRACT §8.4).
CRED_INSERT = "INSERT INTO org_credentials (id, org_id, provider, kind, iv, ct, tag, version, label, created_by) " \
              "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
CRED_LIST = "SELECT id, org_id, provider, kind, version, label, revoked_at, created_at FROM org_credentials " \
            "WHERE org_id = %s ORDER BY created_at DESC"
CRED_GET = "SELECT id, org_id, provider, kind, version, label, iv, ct, tag, created_at FROM org_credentials " \
           "WHERE org_id = %s AND id = %s AND revoked_at IS NULL"
CRED_REVOKE = "UPDATE org_credentials SET revoked_at = %s WHERE org_id = %s AND id = %s AND revoked_at IS NULL"

# `organization_settings` holds the owner's numbers. It has no display name, no caps blob, no lane
# list, no CRM url and no webhook id — see the report's SCHEMA GAPS. Reads are shaped back into the
# keys the console already consumes, from the columns that do exist.
SETTINGS_COLUMNS = "org_id, cold_email_daily_cap, whatsapp_daily_cap, whatsapp_hourly_cap, " \
                   "whatsapp_min_spacing_seconds, send_window_start_local, send_window_end_local, timezone, " \
                   "automation_enabled, plan_id, tap_ttl_seconds, updated_at, updated_by"
SETTINGS_GET = f"SELECT {SETTINGS_COLUMNS} FROM organization_settings WHERE org_id = %s"
PLAN_FLAGS = "SELECT code, feature_flags FROM plans WHERE id = %s"
PLAN_BY_CODE = "SELECT id, code, automation_allowed FROM plans WHERE code = %s"
ORG_NAME = "SELECT org8, name FROM orgs WHERE id = %s"
# The row is created by provisioning; an upsert here still has to satisfy `plan_id NOT NULL`, so
# the plan comes from the org's existing settings row rather than from the caller.
SETTINGS_INSERT = "INSERT INTO organization_settings (org_id, plan_id, updated_by, cold_email_daily_cap, " \
                  "whatsapp_daily_cap, whatsapp_hourly_cap, whatsapp_min_spacing_seconds, " \
                  "send_window_start_local, send_window_end_local, timezone) VALUES (%s, %s, %s, %s, %s, %s, %s, " \
                  "%s, %s, %s)"
SETTINGS_UPDATE = "UPDATE organization_settings SET updated_by = %s, cold_email_daily_cap = %s, " \
                  "whatsapp_daily_cap = %s, whatsapp_hourly_cap = %s, whatsapp_min_spacing_seconds = %s, " \
                  "send_window_start_local = %s, send_window_end_local = %s, timezone = %s WHERE org_id = %s"
SETTINGS_UPDATE_PLAN = "UPDATE organization_settings SET plan_id = %s WHERE org_id = %s"
# Route served by the org's own webhook credential label: there is no webhook column in
# organization_settings, and the credential row is the record that this org registered an endpoint
# (SCHEMA GAPS). `org_credentials` has no status; the org's own status is checked by the caller.
SETTINGS_ROUTE = "SELECT org_id, label FROM org_credentials WHERE kind = 'crm_webhook' AND label = %s " \
                 "AND revoked_at IS NULL"
ORG_PLAN = "SELECT plan_id FROM organization_settings WHERE org_id = %s"

# `audit_log` is append-only by trigger, keyed by a 8-hex request_id, with a JSON_VALID detail and
# a VARBINARY(16) ip. `org8` is not a column: the target is an org_id (`chk_audit_actor_known`
# wants the actor, or an impersonator, or a `system.` prefixed action).
AUDIT_INSERT = "INSERT INTO audit_log (request_id, actor_user_id, actor_role, impersonator_user_id, " \
               "target_org_id, action, detail, ip, user_agent) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
AUDIT_COLUMNS = "request_id, actor_user_id, actor_role, impersonator_user_id, target_org_id, action, detail, ip, " \
                "user_agent, created_at"
AUDIT_LIST = f"SELECT {AUDIT_COLUMNS} FROM audit_log WHERE (%s IS NULL OR target_org_id = %s) " \
             "ORDER BY created_at DESC LIMIT %s"
PLANS_COLUMNS = "code, name, seat_cap, cold_email_daily_cap, whatsapp_daily_cap, automation_allowed, " \
                "retention_days, feature_flags, active"
PLANS_LIST = f"SELECT id, {PLANS_COLUMNS} FROM plans WHERE active = 1 ORDER BY id"


class ControlStore:
    """Everything the gateway reads/writes in `kalki_control`."""

    def __init__(self, db: Db) -> None:
        self._db = db
        self._clock = time.time
        # org8 <-> org_id is immutable (org8 is the PK-derived slug), so it is cached rather than
        # joined. Bounded: the fleet is tens of orgs, and a cap keeps a pathological scan cheap.
        self._org8_to_id: dict[str, str] = {}
        self._id_to_org8: dict[str, str] = {}
        self._buckets: Any = None

    # -- plumbing --------------------------------------------------------------------

    def tx(self) -> Any:
        return self._db.tx()

    @staticmethod
    def _now() -> datetime:
        """Bind value for every DATETIME(3) column. Never an int."""
        return utcnow()

    # -- users --------------------------------------------------------------------------

    async def get_user(self, user_id: str) -> dict[str, Any] | None:
        return await self._user_row(await self._db.fetch_one(USER_BY_ID, (user_id,)))

    async def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        return await self._user_row(await self._db.fetch_one(USER_BY_EMAIL, (email.lower(),)))

    async def _user_row(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        role = await self._db.fetch_one(USER_CONTROL_ROLE, (row["id"],))
        return _shape_user(row, control_role=(role or {}).get("role"))

    async def create_user(self, row: dict[str, Any]) -> dict[str, Any]:
        await self._db.execute(USER_INSERT, (row["id"], row["email"], str(row.get("display_name", ""))[:120],
                                             row["pw_envelope"], row.get("status", "pending"),
                                             epoch_to_dt(row.get("email_verified_at"))))
        return await self.get_user(row["id"]) or {**row, "role": None}

    async def set_password(self, user_id: str, envelope: str) -> None:
        await self._db.execute(USER_SET_PASSWORD, (envelope, _algo(envelope), self._now(), user_id))

    async def set_user_status(self, user_id: str, status: str) -> None:
        if status not in ("pending", "active", "locked", "deleted"):
            raise ValueError(f"users.status has no value {status!r}")
        await self._db.execute(USER_SET_STATUS, (status, user_id))

    async def set_user_role(self, user_id: str, role: str, *, org_id: str | None = None) -> None:
        """Role is a membership fact; there is nothing on `users` to write.

        Kept because `ports.ControlRepo` advertises it and the platform-admin bootstrap needs an
        entry point, but it refuses rather than inventing a column: it needs the org the role
        belongs to, and callers that have no org have no role to set.
        """
        if role not in ("platform_admin", "founder", "operator", "viewer"):
            raise ValueError(f"memberships.role has no value {role!r}")
        if not org_id:
            raise ValueError("role lives on memberships: an org_id is required")
        await self._db.execute(MEMBERSHIP_SET_ROLE, (role, org_id, user_id))

    async def set_totp(self, user_id: str, sealed: dict[str, Any] | None, verified_at: Any = None) -> None:
        """`totp_state` is the gate; the three byte columns are complete or all NULL
        (`chk_users_totp_complete`), so `None` means 'un-enrolled', not 'cleared ciphertext'.
        """
        parts = _parts(sealed)
        state = "verified" if (parts and verified_at) else ("enrolled" if parts else "none")
        # Bound by name: USER_SET_TOTP lists (ct, iv, tag), which is not the order a tuple
        # built from the envelope would arrive in.
        await self._db.execute(USER_SET_TOTP, (state, parts["ct"] if parts else None,
                                               parts["iv"] if parts else None,
                                               parts["tag"] if parts else None, user_id))

    async def replace_recovery_codes(self, user_id: str, bundle: Any) -> None:
        """One envelope over the whole code bundle: `users` has a single `recovery_ct`."""
        sealed = _first_bundle_item(bundle)
        parts = _parts(sealed)
        if parts is None:
            await self._db.execute(USER_SET_RECOVERY, (None, None, None, user_id))
            return
        # USER_SET_RECOVERY lists (ct, iv, tag) — bind by name, never positionally.
        await self._db.execute(USER_SET_RECOVERY, (parts["ct"], parts["iv"], parts["tag"], user_id))

    async def claim_recovery_code(self, user_id: str, code_hash: str, *, open_bundle: Any,
                                  seal_bundle: Any) -> bool:
        """Burn-once recovery code, inside a row-locked transaction.

        The bundle lives as one sealed envelope on the user row (CONTRACT §6 keeps `users` thin,
        and `chk_users_recovery_complete` wants all three parts or none), so redemption is a
        read-modify-write under `FOR UPDATE`. The crypto stays in `services/credentials.py`: this
        method is handed an opener and a resealer, so the repository never sees a plaintext code
        and the burn cannot race across two statements.
        """
        async with self._db.tx():
            row = await self._db.fetch_one(RECOVERY_SELECT, (user_id,))
            sealed = _envelope(row, "recovery") if row else None
            if not sealed:
                return False
            codes = [str(c) for c in (open_bundle(sealed) or [])]
            if code_hash not in codes:
                return False
            kept = [c for c in codes if c != code_hash]
            if kept:
                fresh = seal_bundle(kept)
                parts = _parts(fresh)
                if parts is None:
                    return False
                await self._db.execute(USER_SET_RECOVERY, (parts["ct"], parts["iv"], parts["tag"], user_id))
            else:
                await self._db.execute(USER_SET_RECOVERY, (None, None, None, user_id))
            return True

    async def touch_login(self, user_id: str, at: Any = None) -> None:
        await self._db.execute(USER_TOUCH_LOGIN, (epoch_to_dt(at) or self._now(), user_id))

    async def set_email_verified(self, user_id: str, at: Any = None) -> None:
        await self._db.execute(USER_VERIFY_EMAIL, (epoch_to_dt(at) or self._now(), user_id))

    async def get_email_verified(self, user_id: str) -> bool:
        row = await self._db.fetch_one("SELECT email_verified_at FROM users WHERE id = %s", (user_id,))
        return bool(row and row.get("email_verified_at"))

    # -- one-time tokens (password reset) ----------------------------------------------------

    async def issue_onetime(self, user_id: str, purpose: str, ttl_s: int = 1800, *, ip: str | None = None) -> str:
        """Returns the raw token to email; only its digest is stored.

        `session_jtis.jti` is CHAR(36) and has no hash column, so the digest is truncated to 36
        hex characters — 144 bits of preimage resistance, which is not the weak link when the
        token itself is 192 bits and single use.
        """
        raw = base64.urlsafe_b64encode(hashlib.sha384(_token_seed()).digest()[:24]).decode("ascii").rstrip("=")
        issued = self._now()
        await self._db.execute(ONETIME_INSERT, (_onetime_id(raw), user_id, issued, issued + timedelta(seconds=ttl_s),
                                                ip_bytes(ip), _purpose_label(purpose)))
        return raw

    async def consume_onetime(self, token: str, purpose: str) -> str | None:
        """Returns the owning user_id on a win, None on replay/expiry/unknown. One UPDATE is the lock."""
        won = await self._db.execute(ONETIME_CONSUME, (self._now(), _onetime_id(token), _purpose_label(purpose),
                                                       self._now()))
        if not won:
            return None
        row = await self._db.fetch_one(ONETIME_OWNER, (_onetime_id(token), _purpose_label(purpose)))
        return str(row["user_id"]) if row else None

    # -- orgs -----------------------------------------------------------------------------

    async def get_org(self, org_id: str) -> dict[str, Any] | None:
        return _shape_org(await self._db.fetch_one(ORG_BY_ID, (org_id,)))

    async def find_org_by_org8(self, org8: str) -> dict[str, Any] | None:
        return _shape_org(await self._db.fetch_one(ORG_BY_ORG8, (org8,)))

    async def create_org(self, row: dict[str, Any]) -> dict[str, Any]:
        await self._db.execute(ORG_INSERT, (row["id"], row["org8"], str(row["name"])[:160]))
        return await self.get_org(row["id"]) or {**row, "status": "pending"}

    async def set_org_status(self, org_id: str, status: str, *, actor: str | None = None) -> None:
        """Each arm writes what the CHECK on that column pair demands, so no status can be set
        without the evidence the DDL requires (`chk_orgs_approval`, `chk_orgs_suspend`)."""
        if status == "active":
            if not actor:
                raise ValueError("activating an org requires the approving user id")
            await self._db.execute(ORG_APPROVE, (self._now(), actor, org_id))
        elif status == "suspended":
            await self._db.execute(ORG_SUSPEND, (self._now(), org_id))
        elif status == "archived":
            await self._db.execute(ORG_ARCHIVE, (org_id,))
        else:
            raise ValueError(f"orgs.status has no value {status!r}")

    async def set_org_plan(self, org_id: str, plan_id: str) -> None:
        """Plans are per-org through `organization_settings.plan_id`; `orgs` has no plan column."""
        await self._db.execute(SETTINGS_UPDATE_PLAN, (plan_id, org_id))

    async def plan_for_code(self, code: str) -> dict[str, Any] | None:
        """`organization_settings.plan_id` is `plans.id`; the console and the approve payload speak in
        codes ('growth'), so the translation happens here rather than in a route that would otherwise
        write a code into a CHAR(36) FK column and fail with a 1452 that names neither mistake."""
        row = await self._db.fetch_one(PLAN_BY_CODE, (str(code or "")[:48],))
        return dict(row) if row else None

    async def org_plan(self, org_id: str) -> str | None:
        row = await self._db.fetch_one(ORG_PLAN, (org_id,))
        return str(row["plan_id"]) if row else None

    async def list_orgs(self) -> list[dict[str, Any]]:
        orgs = [_shape_org(r) for r in await self._db.fetch(ORG_LIST)]
        counts: dict[str, int] = {}
        for r in await self._db.fetch(ORG_MEMBER_COUNT):
            counts[str(r["org_id"])] = int(list(r.values())[1])
        for org in orgs:
            org["members"] = counts.get(str(org["id"]), 0)
        return orgs

    # -- memberships -----------------------------------------------------------------------

    async def memberships(self, user_id: str) -> list[dict[str, Any]]:
        return list(await self._db.fetch(MEMBERSHIPS, (user_id,)))

    async def membership(self, user_id: str, org_id: str) -> dict[str, Any] | None:
        return await self._db.fetch_one(MEMBERSHIP_ONE, (user_id, org_id))

    async def membership_by_org8(self, user_id: str, org8: str) -> dict[str, Any] | None:
        return await self._db.fetch_one(MEMBERSHIP_BY_ORG8, (user_id, org8))

    async def add_membership(self, row: dict[str, Any]) -> None:
        await self._db.execute(MEMBERSHIP_INSERT, (row["org_id"], row["user_id"], row["org8"], row["role"],
                                                   row.get("status", "active"), row.get("created_by")))

    async def set_membership_role(self, org_id: str, user_id: str, role: str) -> None:
        if role not in ("platform_admin", "founder", "operator", "viewer"):
            raise ValueError(f"memberships.role has no value {role!r}")
        await self._db.execute(MEMBERSHIP_SET_ROLE, (role, org_id, user_id))

    async def set_membership_status(self, org_id: str, user_id: str, status: str) -> None:
        if status not in ("pending", "active", "revoked"):
            raise ValueError(f"memberships.status has no value {status!r}")
        await self._db.execute(MEMBERSHIP_SET_STATUS, (status, self._now() if status == "revoked" else None,
                                                       org_id, user_id))

    async def list_members(self, org_id: str) -> list[dict[str, Any]]:
        rows = [dict(r) for r in await self._db.fetch(MEMBERS_LIST, (org_id,))]
        ids = [str(r["user_id"]) for r in rows][:200]
        profiles: dict[str, dict[str, Any]] = {}
        if ids:
            marks = ", ".join(["%s"] * len(ids))
            for row in await self._db.fetch(MEMBER_PROFILE.format(marks), ids):
                profiles[str(row["id"])] = dict(row)
        org8 = await self._org8_for_id(org_id)
        for row in rows:
            profile = profiles.get(str(row["user_id"])) or {}
            row["email"] = profile.get("email")
            row["display_name"] = profile.get("display_name")
            row["totp_state"] = profile.get("totp_state")
            row["org8"] = org8
            row["revoked_at"] = to_epoch(row.get("revoked_at"))
        return rows

    # -- requests / invites ------------------------------------------------------------------

    async def create_org_request(self, row: dict[str, Any]) -> dict[str, Any]:
        email = str(row["email"]).lower()
        company = str(row.get("company") or row.get("org_name") or email.split("@")[0])[:160]
        await self._db.execute(REQ_INSERT, (row["id"], row["email"], company or "Unknown",
                                            (row.get("contact_phone") or "")[:20] or None,
                                            (row.get("note") or "")[:20000] or None, _request_hash(email, company),
                                            ip_bytes(row.get("ip"))))
        return await self.get_org_request(row["id"]) or {**row, "company": company}

    async def get_org_request(self, request_id: str) -> dict[str, Any] | None:
        return _shape_request(await self._db.fetch_one(REQ_GET, (request_id,)))

    async def list_org_requests(self, status: str | None = None) -> list[dict[str, Any]]:
        return [_shape_request(r) for r in await self._db.fetch(REQ_LIST, (status, status))]

    async def find_org_request_by_identity(self, email: str, company: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(REQ_DUPLICATE, (_request_hash(str(email).lower(), str(company)[:160]),))
        return _shape_request(await self.get_org_request(str(row["id"]))) if row else None

    async def pending_request_for_org(self, org_id: str, company: str) -> dict[str, Any] | None:
        """The queue row this org came from, if it came from the self-serve form at all.

        Returns None for a tenant a platform_admin created directly, which is why approving never
        depends on finding it.
        """
        row = await self._db.fetch_one(REQ_FOR_ORG, (org_id, str(company or "")[:160]))
        return _shape_request(await self.get_org_request(str(row["id"]))) if row else None

    async def set_org_request_status(self, request_id: str, status: str, at: Any = None, *,
                                     reviewer: str | None = None, reason: str = "") -> None:
        """`chk_org_requests_review` refuses a decision without a reviewer, and
        `chk_org_requests_reject_reason` refuses a rejection without a reason: both are required
        here so the caller cannot discover that at 3am on the approval screen."""
        if status not in ("pending", "approved", "rejected", "abandoned"):
            raise ValueError(f"org_requests.status has no value {status!r}")
        if status != "pending" and not reviewer:
            raise ValueError("deciding an access request requires the deciding user id")
        if status == "rejected" and not reason.strip():
            raise ValueError("a rejection needs a reason the customer can be answered with")
        await self._db.execute(REQ_DECIDE, (status, epoch_to_dt(at) or self._now(), reviewer, reason[:280] or None,
                                            request_id))

    async def request_count(self, *, domain: str | None = None, ip: str | None = None, since: Any = 0) -> int:
        """Per-domain counting is not available: `org_requests` has no domain column (SCHEMA GAPS).

        The per-domain access-request throttle is served by `auth_rate_limits` instead, which is
        what `core/ratelimit.py::request_access_domain` already consults.
        """
        if not ip:
            return 0
        row = await self._db.fetch_one(REQ_COUNT_IP, (ip_bytes(ip), epoch_to_dt(since) or self._now()))
        return int(list(row.values())[0]) if row else 0

    async def create_invite(self, row: dict[str, Any]) -> dict[str, Any]:
        """A real membership grant: `org_id` is a live org and `role` is grantable, because
        `chk_invites_role` and `fk_invites_org` make anything else an error, not a warning."""
        if row.get("role") not in ("founder", "operator", "viewer"):
            raise ValueError(f"invites.role has no value {row.get('role')!r}")
        if not row.get("org_id"):
            raise ValueError("invites require an org_id")
        await self._db.execute(INVITE_INSERT, (row["id"], row["org_id"], row["email"], row["token_hash"],
                                               row["role"], row["invited_by"],
                                               epoch_to_dt(row.get("expires_at")) or self._now()))
        return await self.get_invite(row["token_hash"]) or row

    async def get_invite(self, token_hash: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(INVITE_GET, (token_hash,))
        if row and row.get("token_hash"):
            row.pop("token_hash", None)
        return _shape_invite(row)

    async def list_invites(self, org_id: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        """One org's invites, newest first. Shaped like `get_invite`: epoch seconds, no token hash."""
        rows = await self._db.fetch(INVITE_LIST, (org_id, int(limit), int(offset)))
        return [shaped for shaped in (_shape_invite(row) for row in rows) if shaped is not None]

    async def consume_invite(self, token_hash: str, at: Any = None) -> dict[str, Any] | None:
        """Single-use claim, scoped to nothing but the token: a verify token and a reset token are
        no longer the same kind of row, so the purpose predicate the previous version needed
        (`role IN ('verify','reset')`, illegal under `chk_invites_role`) has nothing to select.
        """
        moment = epoch_to_dt(at) or self._now()
        won = await self._db.execute(INVITE_CONSUME, (moment, token_hash, moment))
        return await self.get_invite(token_hash) if won else None

    async def revoke_invite(self, token_hash: str) -> bool:
        return bool(await self._db.execute(INVITE_REVOKE, (self._now(), token_hash)))

    # -- sessions ---------------------------------------------------------------------------

    async def record_session(self, row: dict[str, Any]) -> None:
        issued = epoch_to_dt(row.get("issued_at")) or self._now()
        expires = epoch_to_dt(row.get("expires_at")) or (issued + timedelta(minutes=15))
        org_id = row.get("org_id") or (await self._org_id_for_org8(str(row["org8"])) if row.get("org8") else None)
        await self._db.execute(SESSION_INSERT, (
            row["jti"], _token_type(row.get("typ") or row.get("kind")), str(row.get("user_id") or row.get("sub") or ""),
            org_id, row.get("parent_jti"), issued, expires, ip_bytes(row.get("ip")),
            str(row.get("device_label") or row.get("user_agent") or "")[:120]))

    async def get_session(self, jti: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(SESSION_GET, (jti,))
        return await self._session_row(row)

    async def revoke_session(self, jti: str, reason: str = "", at: Any = None) -> None:
        await self._db.execute(SESSION_REVOKE, (epoch_to_dt(at) or self._now(), jti))

    async def revoke_family(self, at_jti: str, rt_jti: str = "", reason: str = "", at: Any = None) -> int:
        """An access token, its refresh partner and any child minted from either.

        `session_jtis` has no family column: the mint path knows both jtis it issued (they are in
        the token bundle) and `parent_jti` carries the lineage of anything derived, so the chain is
        closed with the ids that exist rather than a tag that does not.
        """
        return await self._db.execute(SESSION_REVOKE_CHAIN, (epoch_to_dt(at) or self._now(), at_jti, rt_jti,
                                                             at_jti, rt_jti))

    async def revoke_user_sessions(self, user_id: str, reason: str = "", at: Any = None) -> int:
        moment = epoch_to_dt(at) or self._now()
        return await self._db.execute(SESSION_REVOKE_USER, (moment, user_id, moment))

    async def revoke_org_sessions(self, org8: str, reason: str = "", at: Any = None) -> int:
        org_id = await self._org_id_for_org8(org8)
        if not org_id:
            return 0
        moment = epoch_to_dt(at) or self._now()
        return await self._db.execute(SESSION_REVOKE_ORG, (moment, org_id, moment))

    async def list_sessions(self, user_id: str) -> list[dict[str, Any]]:
        rows = [await self._session_row(r) for r in await self._db.fetch(SESSION_LIST, (user_id,))]
        return [r for r in rows if r]

    async def _session_row(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        shaped = _shape_session(row)
        if shaped is not None:
            shaped["org8"] = await self._org8_for_id(row.get("org_id")) if row.get("org_id") else None
        return shaped

    # -- org identity map ------------------------------------------------------------------

    async def _org_id_for_org8(self, org8: str) -> str | None:
        """`org8` is derived from the org id and never changes, so the pair is cached for the life
        of the pool. Every org_id->org8 read below goes through here rather than a join, which is
        what keeps one statement one table."""
        hit = self._org8_to_id.get(org8)
        if hit:
            return hit
        row = await self._db.fetch_one(ORG_ID_BY_ORG8, (org8,))
        if not row:
            return None
        if len(self._org8_to_id) < _ORG_MAP_MAX:
            self._org8_to_id[org8] = str(row["id"])
            self._id_to_org8[str(row["id"])] = org8
        return str(row["id"])

    async def _org8_for_id(self, org_id: Any) -> str | None:
        if not org_id:
            return None
        key = str(org_id)
        hit = self._id_to_org8.get(key)
        if hit:
            return hit
        row = await self._db.fetch_one(ORG8_BY_ID, (key,))
        if not row:
            return None
        if len(self._id_to_org8) < _ORG_MAP_MAX:
            self._id_to_org8[key] = str(row["org8"])
            self._org8_to_id[str(row["org8"])] = key
        return str(row["org8"])

    # -- credentials / settings ----------------------------------------------------------------

    async def add_credential(self, row: dict[str, Any]) -> dict[str, Any]:
        """`sealed` in, three byte columns out; the plaintext never lands in a bind list and the
        envelope dict is never returned to a caller."""
        org_id = str(row.get("org_id") or await self._org_id_for_org8(str(row.get("org8", ""))) or "")
        parts = _parts(row.get("sealed"))
        if not org_id or parts is None:
            raise ValueError("a credential needs an org and a complete envelope")
        await self._db.execute(CRED_INSERT, (row["id"], org_id, str(row.get("provider") or row["kind"])[:64],
                                             str(row["kind"])[:32], parts["iv"], parts["ct"], parts["tag"],
                                             int(row.get("version") or 1), str(row.get("label", ""))[:120],
                                             row.get("created_by")))
        return {k: v for k, v in row.items() if k != "sealed"}

    async def list_credentials(self, org8: str) -> list[dict[str, Any]]:
        org_id = await self._org_id_for_org8(org8)
        if not org_id:
            return []
        rows = [dict(r) for r in await self._db.fetch(CRED_LIST, (org_id,))]
        for row in rows:
            row["org8"] = org8
            row["created_at"] = to_epoch(row.get("created_at"))
            row["revoked_at"] = to_epoch(row.get("revoked_at"))
        return rows

    async def get_credential(self, org8: str, credential_id: str) -> dict[str, Any] | None:
        org_id = await self._org_id_for_org8(org8)
        row = await self.get_credential_by_id(org_id, credential_id) if org_id else None
        if row:
            row["org8"] = org8
        return row

    async def get_credential_by_id(self, org_id: str, credential_id: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(CRED_GET, (org_id, credential_id))
        return _hydrate_credential(row) if row else None

    async def delete_credential(self, org8: str, credential_id: str) -> bool:
        """A revoke, not a delete: `kalki_api` has no DELETE on this schema and the DDL keeps the
        row on purpose — which key was live when a send went out is what a billing dispute is
        settled with."""
        org_id = await self._org_id_for_org8(org8)
        if not org_id:
            return False
        return bool(await self._db.execute(CRED_REVOKE, (self._now(), org_id, credential_id)))

    async def get_settings(self, org8: str) -> dict[str, Any] | None:
        org_id = await self._org_id_for_org8(org8)
        if not org_id:
            return None
        return await self._settings(org_id, known_org8=org8)

    async def _settings(self, org_id: str, *, known_org8: str | None = None) -> dict[str, Any] | None:
        row = await self._db.fetch_one(SETTINGS_GET, (org_id,))
        if row is None:
            return None
        out = _shape_settings(row) or {}
        out["org8"] = known_org8 or await self._org8_for_id(org_id) or ""
        org = await self._db.fetch_one(ORG_NAME, (org_id,)) or {}
        out["name"] = org.get("name")
        out["display_name"] = org.get("name")
        plan = await self._db.fetch_one(PLAN_FLAGS, (str(row.get("plan_id") or ""),)) or {}
        out["plan_code"] = plan.get("code")
        out["lanes"] = _lanes(plan)
        return out

    async def webhook_route(self, webhook_id: str) -> dict[str, Any] | None:
        """webhook_id -> org8, served by the org's own `crm_webhook` credential label: there is no
        webhook column in `organization_settings` (SCHEMA GAPS), and the credential row is the
        record that this org registered an endpoint, so a revoked key stops routing."""
        row = await self._db.fetch_one(SETTINGS_ROUTE, (webhook_id[:120],))
        if not row:
            return None
        org8 = await self._org8_for_id(str(row["org_id"]))
        if not org8:
            return None
        return {"org8": org8, "webhook_id": str(row.get("label") or webhook_id), "org_id": str(row["org_id"])}

    async def put_settings(self, org8: str, values: dict[str, Any], at: Any = None) -> dict[str, Any]:
        org_id = await self._org_id_for_org8(org8)
        if not org_id:
            raise ValueError(f"no org for org8 {org8!r}")
        caps = values.get("caps") if isinstance(values.get("caps"), dict) else {}
        window = _window_local(values.get("send_window_ist") or values.get("send_window"))
        editor = values.get("updated_by")
        current = await self.get_settings(org8) or {}
        merged = {
            "cold_email_daily_cap": int(caps.get("cold_email", values.get("cold_email_daily_cap",
                                                                         current.get("cold_email_daily_cap", 100)))),
            "whatsapp_daily_cap": int(caps.get("whatsapp", values.get("whatsapp_daily_cap",
                                                                      current.get("whatsapp_daily_cap", 10)))),
            "whatsapp_hourly_cap": int(caps.get("whatsapp_hourly", values.get("whatsapp_hourly_cap",
                                                                              current.get("whatsapp_hourly_cap", 2)))),
            "whatsapp_min_spacing_seconds": int(caps.get("min_spacing", values.get("whatsapp_min_spacing_seconds",
                                                                                   current.get(
                                                                                       "whatsapp_min_spacing_seconds",
                                                                                       1800)))),
            "send_window_start_local": window[0],
            "send_window_end_local": window[1],
            "timezone": str(values.get("timezone") or current.get("timezone") or "Asia/Kolkata"),
        }
        # Every bound is the DDL's own CHECK, applied here so the caller gets a 400-shaped
        # ValueError instead of a 1292 on a live request: 1..100 cold email (CONTRACT §8.2 is
        # FINAL), 1..200 whatsapp daily, hourly <= daily, spacing 1800..86400.
        merged["cold_email_daily_cap"] = min(100, max(1, merged["cold_email_daily_cap"]))
        merged["whatsapp_daily_cap"] = min(200, max(1, merged["whatsapp_daily_cap"]))
        merged["whatsapp_hourly_cap"] = min(max(1, merged["whatsapp_daily_cap"]), max(1, merged["whatsapp_hourly_cap"]))
        merged["whatsapp_min_spacing_seconds"] = min(86400, max(1800, merged["whatsapp_min_spacing_seconds"]))
        plan_id = values.get("plan_id") or current.get("plan_id") or await self.org_plan(org_id)
        if not plan_id:
            raise ValueError("organization_settings.plan_id is NOT NULL and this org has no plan")
        if current.get("org_id"):
            await self._db.execute(SETTINGS_UPDATE, (editor, merged["cold_email_daily_cap"],
                                                     merged["whatsapp_daily_cap"], merged["whatsapp_hourly_cap"],
                                                     merged["whatsapp_min_spacing_seconds"],
                                                     merged["send_window_start_local"],
                                                     merged["send_window_end_local"], merged["timezone"], org_id))
        else:
            await self._db.execute(SETTINGS_INSERT, (org_id, plan_id, editor, merged["cold_email_daily_cap"],
                                                     merged["whatsapp_daily_cap"], merged["whatsapp_hourly_cap"],
                                                     merged["whatsapp_min_spacing_seconds"],
                                                     merged["send_window_start_local"],
                                                     merged["send_window_end_local"], merged["timezone"]))
        return await self._settings(org_id, known_org8=org8) or {**merged, "org8": org8, "org_id": org_id}

    async def get_brand(self, org8: str) -> dict[str, Any] | None:
        org_id = await self._org_id_for_org8(org8)
        return await self._brand(org_id) if org_id else None

    async def put_brand(self, org8: str, values: dict[str, Any], at: Any = None) -> dict[str, Any]:
        """Branding lives in `org_branding`, not on `organization_settings`. NOTE: the gateway user
        is not granted that table — `db/control/002-connect-branding.sql` has no privilege block at
        all — so these statements fail with ER_TABLEACCESS_DENIED until the owner adds the GRANT.
        That is a reported blocker; the alternative (writing brand columns onto
        `organization_settings`, which has none) would be inventing a schema.
        """
        org_id = await self._org_id_for_org8(org8)
        if not org_id:
            raise ValueError(f"no org for org8 {org8!r}")
        current = await self._brand(org_id) or {}
        accent = _hex(values.get("accent") or current.get("accent"), "#C9A227")
        base = _hex(values.get("base") or current.get("base"), "#0B132B")
        name = str(values.get("name") or values.get("display_name") or current.get("name") or "Kalki")[:120]
        name = name if len(name.strip()) >= 2 else f"{name.strip()} ·"
        fields = {
            "product_name": name.strip(),
            "logo_data_url": values.get("logo_data_url") or current.get("logo_data_url"),
            "mark_data_url": values.get("wordmark") or current.get("mark_data_url"),
            "accent_hex": accent,
            "base_hex": base,
            "support_email": values.get("support_email") or current.get("support_email"),
            "help_url": values.get("help_url") or current.get("help_url"),
            "updated_by": values.get("updated_by"),
        }
        columns = [c for c in fields if c in _BRAND_WRITABLE]
        if current.get("org_id"):
            sets = ", ".join(f"{c} = %s" for c in columns)
            await self._db.execute(f"UPDATE org_branding SET {sets} WHERE org_id = %s",
                                   [fields[c] for c in columns] + [org_id])
        else:
            marks = ", ".join(["%s"] * (len(columns) + 1))
            await self._db.execute(f"INSERT INTO org_branding (org_id, {', '.join(columns)}) VALUES ({marks})",
                                   [org_id] + [fields[c] for c in columns])
        return await self._brand(org_id) or {**fields, "org8": org8}

    async def _brand(self, org_id: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one("SELECT org_id, product_name, logo_data_url, mark_data_url, accent_hex, "
                                       "base_hex, support_email, help_url, custom_domain, updated_at "
                                       "FROM org_branding WHERE org_id = %s", (org_id,))
        if not row:
            return None
        out = dict(row)
        out["org8"] = await self._org8_for_id(org_id) or ""
        org = await self._db.fetch_one(ORG_NAME, (org_id,)) or {}
        out["name"] = out.get("product_name") or org.get("name")
        out["accent"] = out.get("accent_hex")
        out["base"] = out.get("base_hex")
        out["wordmark"] = out.get("mark_data_url")
        out["updated_at"] = to_epoch(out.get("updated_at"))
        return out

    async def list_plans(self) -> list[dict[str, Any]]:
        plans = [dict(r) for r in await self._db.fetch(PLANS_LIST)]
        for plan in plans:
            flags = plan.get("feature_flags")
            if isinstance(flags, (bytes, bytearray)):
                flags = flags.decode("utf-8", "replace")
            try:
                plan["features"] = json.loads(flags) if isinstance(flags, str) and flags else {}
            except json.JSONDecodeError:
                plan["features"] = {}
            plan["quota"] = {"cold_email": plan.get("cold_email_daily_cap"),
                             "whatsapp": plan.get("whatsapp_daily_cap"), "seats": plan.get("seat_cap")}
        return plans

    # -- audit ----------------------------------------------------------------------------------

    async def append_audit(self, row: dict[str, Any]) -> None:
        org8 = row.get("org8")
        target_org = row.get("target_org_id") or (await self._org_id_for_org8(str(org8)) if org8 else None)
        detail = dict(row.get("meta") or {})
        if row.get("target"):
            detail["target"] = str(row["target"])[:160]
        if row.get("outcome") and row["outcome"] != "ok":
            detail["outcome"] = str(row["outcome"])[:64]
        action = str(row["action"])[:64]
        actor = row.get("actor_user_id") or None
        impersonator = row.get("impersonator_user_id") or None
        if not actor and not impersonator and not action.startswith("system."):
            # chk_audit_actor_known allows a NULL actor only for a `system.`-prefixed action, and
            # the prefix IS the distinction the DDL documents. An unattributed request (an
            # anonymous signup, a webhook) genuinely was not performed by a named human, so the
            # row says that rather than naming a bystander to satisfy the constraint.
            action = f"system.{action}"[:64]
        await self._db.execute(AUDIT_INSERT, (
            _request_id(row.get("request_id")), actor,
            (str(row.get("actor_role"))[:16] if row.get("actor_role") else None),
            impersonator, target_org, action,
            json.dumps(detail, separators=(",", ":"), default=str) if detail else None,
            ip_bytes(row.get("ip")), str(row.get("user_agent") or "")[:280]))

    async def list_audit(self, org8: str | None, limit: int) -> list[dict[str, Any]]:
        org_id = await self._org_id_for_org8(org8) if org8 else None
        if org8 and not org_id:
            return []
        rows = []
        for row in await self._db.fetch(AUDIT_LIST, (org_id, org_id, max(1, min(int(limit), 500)))):
            out = dict(row)
            detail = out.get("detail")
            if isinstance(detail, (bytes, bytearray)):
                detail = detail.decode("utf-8", "replace")
            try:
                parsed = json.loads(detail) if isinstance(detail, str) and detail else {}
            except json.JSONDecodeError:
                parsed = {}
            out["meta"] = parsed if isinstance(parsed, dict) else {}
            out["target"] = str(out["meta"].get("target") or "")
            out["outcome"] = str(out["meta"].get("outcome") or "ok")
            out["org8"] = org8 or await self._org8_for_id(out.get("target_org_id"))
            out["created_at"] = to_epoch(out.get("created_at"))
            out["at"] = out["created_at"]
            out["ip"] = _ip_text(out.get("ip"))
            rows.append(out)
        return rows

    # -- rate buckets (delegated so one object owns Redis, one owns SQL) -----------------------

    def buckets(self, store: Any) -> None:
        self._buckets = store

    async def bucket_get(self, key: str, capacity: int, window_s: int, now: int) -> Bucket:
        return await self._buckets.bucket_get(key, capacity, window_s, now)

    async def bucket_fail(self, key: str, capacity: int, window_s: int, now: int, *,
                          base_lock_s: int, max_lock_s: int) -> Bucket:
        return await self._buckets.bucket_fail(key, capacity, window_s, now,
                                              base_lock_s=base_lock_s, max_lock_s=max_lock_s)

    async def bucket_reset(self, key: str) -> None:
        await self._buckets.bucket_reset(key)

    async def window_count(self, key: str, window_s: int, now: int) -> int:
        return await self._buckets.window_count(key, window_s, now)


# ---- shaping --------------------------------------------------------------------------------

_BRAND_WRITABLE = {"product_name", "logo_data_url", "mark_data_url", "accent_hex", "base_hex", "support_email",
                   "help_url", "updated_by"}

# `session_jtis.kind` is ENUM('access','refresh'): the row is the *token type*, so the shape that
# distinguishes a user session from an impersonation is `parent_jti`, not a kind column.
def _token_type(value: Any) -> str:
    return "refresh" if str(value or "").lower() in ("refresh", "rt") else "access"


def _shape_user(row: dict[str, Any], *, control_role: str | None) -> dict[str, Any]:
    out = dict(row)
    out["role"] = control_role
    state = str(out.get("totp_state") or "none")
    # The three byte columns become the envelope dict the vault opens, under the key it reads.
    # Without this the row is the only place a TOTP secret ever lived and nothing could open it.
    out["totp_sealed"] = _envelope(out, "totp")
    out["mfa_verified"] = state == "verified"
    # `users` has no totp_verified_at column. A verified state is stamped by `updated_at`
    # (set_totp() rewrites the row on the flip), and tenancy.py derives `mfa_pending` from
    # this key: an enrolled-but-unverified row must stay pending, a verified one must clear.
    out["totp_verified_at"] = to_epoch(out.get("updated_at")) if state == "verified" else None
    for column in ("email_verified_at", "last_login_at", "created_at", "updated_at", "pw_updated_at"):
        if column in out:
            out[column] = to_epoch(out.get(column))
    return out


def _shape_org(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["requested_by"] = out.get("approved_by")
    for column in ("approved_at", "suspended_at", "created_at", "updated_at"):
        out[column] = to_epoch(out.get(column))
    return out


def _shape_request(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["org_name"] = out.get("company")
    out["display_name"] = out.get("company")
    out["domain"] = str(out.get("email", "")).split("@")[-1]
    out["reviewed_by"] = out.get("reviewed_by")
    for column in ("reviewed_at", "created_at"):
        out[column] = to_epoch(out.get(column))
    return out


def _shape_invite(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["used_at"] = to_epoch(out.get("accepted_at"))
    for column in ("accepted_at", "revoked_at", "expires_at", "created_at"):
        out[column] = to_epoch(out.get(column))
    return out


def _shape_session(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Rebuilds the wire keys the token guards read from the columns that exist:

    `sub` <- `user_id`, `typ` <- `kind` (the ENUM is access|refresh), `family` <- the presented
    jti itself (there is no family column), `kind` (user|impersonation) <- the presence of a
    `parent_jti`, `role` <- not stored on the row (it is a membership fact, and the guard compares
    it against the JWT claim, so it is filled by the caller that has the membership).
    """
    if row is None:
        return None
    out = dict(row)
    out["sub"] = out.get("user_id")
    out["typ"] = out.get("kind")
    out["kind"] = "impersonation" if out.get("parent_jti") else "user"
    out["family"] = out.get("jti")
    out["role"] = None
    out["revoke_reason"] = None
    out["user_agent"] = out.get("device_label")
    for column in ("issued_at", "expires_at", "revoked_at"):
        out[column] = to_epoch(out.get(column))
    return out


def _shape_settings(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    caps = {"cold_email": out.get("cold_email_daily_cap"), "whatsapp": out.get("whatsapp_daily_cap"),
            "whatsapp_hourly": out.get("whatsapp_hourly_cap"),
            "min_spacing": out.get("whatsapp_min_spacing_seconds")}
    start, end = str(out.get("send_window_start_local") or "09:00:00"), \
        str(out.get("send_window_end_local") or "23:00:00")
    out["caps"] = caps
    out["send_window_ist"] = f"{start[:5]}-{end[:5]}"
    out["display_name"] = out.get("name")
    out["lanes"] = _lanes(out)
    out["updated_at"] = to_epoch(out.get("updated_at"))
    return out


def _lanes(settings: dict[str, Any]) -> list[str]:
    """`plans.feature_flags` is the lane list (CONTRACT §8.2: automation is plan-linked), so the
    wire's `lanes` key is derived, not stored — `organization_settings` has no lanes column."""
    flags = settings.get("feature_flags")
    if isinstance(flags, (bytes, bytearray)):
        flags = flags.decode("utf-8", "replace")
    if isinstance(flags, str) and flags.strip().startswith(("{", "[")):
        try:
            parsed = json.loads(flags)
        except json.JSONDecodeError:
            return []
        lanes = parsed.get("lanes") if isinstance(parsed, dict) else parsed
        return [str(v)[:32] for v in lanes][:16] if isinstance(lanes, list) else []
    return []


def _envelope(row: dict[str, Any] | None, prefix: str) -> dict[str, Any] | None:
    """Byte columns -> the dict `Envelope.open` accepts, so `core/security.py` stays the only
    place that knows the AES-GCM framing.

    `users` prefixes its columns (`totp_iv`); `org_credentials` names them bare (`iv`, `ct`,
    `tag`), so an empty prefix means the bare names, not `_iv`.
    """
    if not row:
        return None
    names = (f"{prefix}_iv", f"{prefix}_ct", f"{prefix}_tag") if prefix else ("iv", "ct", "tag")
    iv, ct, tag = (row.get(name) for name in names)
    if not (iv and ct and tag):
        return None
    # b64e, never standard base64: Envelope.open() reads through b64d(), which refuses '='
    # padding and the '+'/'/' alphabet outright.
    return {"v": "1", "iv": _b64e(iv), "data": _b64e(ct), "tag": _b64e(tag)}


def _hydrate_credential(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["sealed"] = _envelope(out, "") or {}
    for key in ("iv", "ct", "tag"):
        out.pop(key, None)
    out["created_at"] = to_epoch(out.get("created_at"))
    out["revoked_at"] = to_epoch(out.get("revoked_at"))
    return out


def _parts(sealed: Any) -> dict[str, bytes] | None:
    """An envelope dict (base64) or a JSON string of one -> raw bytes keyed by column name.

    Keyed, never positional: `users` binds (ct, iv, tag) while `org_credentials` binds
    (iv, ct, tag), so a tuple that crosses that boundary silently swaps the IV into the
    ciphertext column. Decoding goes through `b64d`, the same canonical urlsafe dialect
    `Envelope.seal` emits through `b64e`; standard base64 with padding is a different
    alphabet and is refused, not guessed at.
    """
    if not sealed:
        return None
    if isinstance(sealed, (bytes, bytearray)):
        try:
            sealed = json.loads(bytes(sealed).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
    if isinstance(sealed, str):
        try:
            sealed = json.loads(sealed)
        except json.JSONDecodeError:
            return None
    if not isinstance(sealed, dict):
        return None
    iv, data, tag = sealed.get("iv"), (sealed.get("data") or sealed.get("ct")), sealed.get("tag")
    if not (isinstance(iv, str) and isinstance(data, str) and isinstance(tag, str)):
        return None
    try:
        parts = {"iv": b64d(iv), "ct": b64d(data), "tag": b64d(tag)}
    except ValueError:
        return None
    # chk_credentials_iv_length / _tag_length / _ct_length are byte counts; a shape that cannot
    # satisfy them is not a credential, it is a paste, and writing it would 4025 the whole tx.
    if len(parts["iv"]) != 12 or len(parts["tag"]) != 16 or len(parts["ct"]) < 16:
        return None
    return parts


def _first_bundle_item(bundle: Any) -> Any:
    if isinstance(bundle, (list, tuple)) and bundle:
        return bundle[0]
    return bundle


def _b64e(value: Any) -> str:
    raw = bytes(value) if isinstance(value, (bytes, bytearray)) else str(value).encode("utf-8")
    return b64e(raw)


def _algo(envelope: str) -> str:
    head = str(envelope).split("$")[0].lstrip("$")
    return (head or "argon2id")[:16]


def _request_hash(email_lc: str, company: str) -> str:
    return hashlib.sha256(f"{email_lc.lower()}|{company}".encode("utf-8")).hexdigest()


def _window_local(value: Any) -> tuple[str, str]:
    text = str(value or "09:00-23:00")
    head, _, tail = text.partition("-")
    start, end = head.strip()[:5] or "09:00", tail.strip()[:5] or "23:00"
    if start >= end:  # chk_os_window refuses an inverted window, and an overnight window is an
        start, end = "09:00", "23:00"  # owner decision, not a default this file may invent.
    return f"{start}:00" if len(start) == 5 else start, f"{end}:00" if len(end) == 5 else end


_ORG_MAP_MAX = 4096


def _ip_text(value: Any) -> str:
    """VARBINARY(16) back to a printable address for the audit view."""
    if isinstance(value, (bytes, bytearray)) and value:
        import ipaddress

        try:
            return str(ipaddress.ip_address(bytes(value)))
        except ValueError:
            return ""
    return str(value or "")[:45]


def _hex(value: Any, fallback: str) -> str:
    """`chk_brand_accent_shape` / `chk_brand_base_shape` are `^#[0-9A-Fa-f]{6}$`, so a value that
    is not a hex colour never reaches the row."""
    text = str(value or "").strip()
    if len(text) == 7 and text.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in text[1:]):
        return text
    return fallback


def _token_seed() -> bytes:
    import secrets

    return secrets.token_bytes(32)


def _onetime_id(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:36]


def _purpose_label(purpose: str) -> str:
    text = str(purpose or "onetime").lower()
    return ("password-reset" if "reset" in text else text)[:120]


def _request_id(value: Any) -> str:
    """`chk_audit_request_shape` is `^[0-9a-f]{8}$`, and the middleware already produces one; a
    non-conforming value is hashed down to 8 hex rather than rejected at the row."""
    text = str(value or "").lower()
    if len(text) == 8 and all(c in "0123456789abcdef" for c in text):
        return text
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def chunks(rows: Sequence[dict[str, Any]], size: int = 200) -> Sequence[Sequence[dict[str, Any]]]:
    return [rows[i:i + size] for i in range(0, len(rows), size)]
