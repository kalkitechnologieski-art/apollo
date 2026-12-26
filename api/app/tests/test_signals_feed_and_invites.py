"""Proofs for the two console reads that had no route: GET /signals/feed and GET /org/invites.

The HTTP half runs the real routing, cookies, CSRF, tenancy and audit path over dict-backed
repositories (`create_app(overrides=...)`), so the org boundary is the one the deployment
enforces, not a mock of it. The store half runs the real `TenantStore` against a recording `Db`
and asserts the feed statement as text: org-predicated, windowed on `occurred_at`, newest first.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Iterator

import pytest
from starlette.requests import Request as StarletteRequest
from starlette.testclient import TestClient

from app.core.audit import AuditEntry, AuditWriter
from app.core.config import Settings
from app.core.db import derive_org8
from app.core.ratelimit import Bucket, RateLimiter
from app.core.security import TokenService, new_id
from app.core.tenancy import Tenancy
from app.main import create_app
from app.services.tenant_store import TenantStore

ORG_A = "aaaaaaaa-0000-4000-8000-00000000000a"
ORG_B = "bbbbbbbb-0000-4000-8000-00000000000b"
USER_FOUNDER = "11111111-0000-4000-8000-000000000a01"
USER_OPERATOR = "11111111-0000-4000-8000-000000000a02"
USER_VIEWER = "11111111-0000-4000-8000-000000000a03"
USER_PLATFORM = "11111111-0000-4000-8000-000000000a04"
USER_B = "22222222-0000-4000-8000-000000000b01"
ORIGIN = "https://app.kalki.test"
CSRF = "testcsrf" + "0" * 24  # the wire accepts 16..64 chars of [A-Za-z0-9_-]
NOW = int(time.time())


class FakeControl:
    """`kalki_control` over dicts: exactly the rows the auth chain, the budget and invites read."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.orgs: dict[str, dict[str, Any]] = {}
        self.invites: list[dict[str, Any]] = []

    async def get_session(self, jti: str) -> dict[str, Any] | None:
        return self.sessions.get(jti)

    async def get_user(self, user_id: str) -> dict[str, Any] | None:
        return self.users.get(user_id)

    async def find_org_by_org8(self, org8: str) -> dict[str, Any] | None:
        return self.orgs.get(org8)

    async def append_audit(self, row: dict[str, Any]) -> None:
        return None

    async def bucket_get(self, key: str, capacity: int, window_s: int, now: int) -> Bucket:
        return Bucket(0, now + window_s)

    async def bucket_fail(self, key: str, capacity: int, window_s: int, now: int, *,
                          base_lock_s: int, max_lock_s: int) -> Bucket:
        return Bucket(0, now + window_s)

    async def bucket_reset(self, key: str) -> None:
        return None

    async def list_invites(self, org_id: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        rows = [dict(r) for r in self.invites if r["org_id"] == org_id]
        rows.sort(key=lambda r: (int(r["created_at"]), str(r["id"])), reverse=True)
        return rows[int(offset):int(offset) + int(limit)]


class FakeTenant:
    """`TenantRepo` over dicts, one instance per org; `signals` is the feed's only source."""

    def __init__(self, org_id: str, org8: str) -> None:
        self.org_id = org_id
        self.org8 = org8
        self.signals: list[dict[str, Any]] = []

    async def recent_signals(self, hours: int, limit: int) -> list[dict[str, Any]]:
        cutoff = NOW - int(hours) * 3600
        rows = [dict(r) for r in self.signals if int(r["detected_at"]) >= cutoff]
        rows.sort(key=lambda r: (int(r["detected_at"]), str(r["id"])), reverse=True)
        return rows[:int(limit)]


class FakeAccess:
    """`TenantAccess` over `FakeTenant`, with the same derivation refusal `bootstrap.OrgRepos` makes."""

    def __init__(self) -> None:
        self.repos: dict[str, FakeTenant] = {}
        self.opened_keys: list[str] = []

    async def repo(self, org_id: str, org8: str) -> FakeTenant:
        if derive_org8(org_id) != org8:
            raise PermissionError("org8 does not belong to this organisation id")
        self.opened_keys.append(org8)
        return self.repos.setdefault(org_id, FakeTenant(org_id, org8))


class RecordingSink:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    async def append(self, entry: AuditEntry) -> None:
        self.entries.append(entry)


class Harness:
    """The real application over fake persistence."""

    def __init__(self) -> None:
        self.settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
        self.control = FakeControl()
        self.access = FakeAccess()
        self.sink = RecordingSink()
        self.tokens = TokenService(self.settings.jwt_secret)
        self.app = create_app(self.settings, overrides={
            "control": self.control,
            "tenants": self.access,
            "tokens": self.tokens,
            "tenancy": Tenancy(self.settings, self.control, self.tokens, self.access),
            "limiter": RateLimiter(self.control, self.settings),
            "audit": AuditWriter(self.sink),
            "extras": {},
        })
        self.client: TestClient = TestClient(self.app, base_url="http://testserver",
                                             raise_server_exceptions=False)
        self.client.__enter__()
        for org in (ORG_A, ORG_B):
            self.control.orgs[derive_org8(org)] = {"id": org, "org8": derive_org8(org), "status": "active"}
        for user, org, control_role in ((USER_FOUNDER, ORG_A, "user"), (USER_OPERATOR, ORG_A, "user"),
                                        (USER_VIEWER, ORG_A, "user"), (USER_PLATFORM, ORG_A, "platform_admin"),
                                        (USER_B, ORG_B, "user")):
            self.control.users[user] = {"id": user, "org_id": org, "status": "active",
                                        "role": control_role, "totp_verified_at": NOW}
        self.founder = self.login(USER_FOUNDER, ORG_A, "founder")
        self.operator = self.login(USER_OPERATOR, ORG_A, "operator")
        self.viewer = self.login(USER_VIEWER, ORG_A, "viewer")
        # The platform admin's membership is control-plane; effective_role deliberately yields no
        # tenant role for it (CONTRACT §2), which is the shape the live ceo session has.
        self.platform = self.login(USER_PLATFORM, ORG_A, None)
        self.founder_b = self.login(USER_B, ORG_B, "founder")

    def close(self) -> None:
        self.client.__exit__(None, None, None)

    def login(self, user_id: str, org_id: str, role: str | None) -> dict[str, str]:
        org8 = derive_org8(org_id)
        jti = new_id()
        token = self.tokens.issue(sub=user_id, jti=jti, typ="access", ttl=900, org8=org8, role=role)
        self.control.sessions[jti] = {"jti": jti, "sub": user_id, "typ": "access", "org8": org8, "role": role,
                                      "kind": "user", "expires_at": int(time.time()) + 900, "revoked_at": None}
        return {"user_id": user_id, "org_id": org_id, "org8": org8, "token": token, "csrf": CSRF}

    def call(self, method: str, url: str, who: dict[str, str], *, headers: dict[str, str] | None = None) -> Any:
        merged = {
            "origin": ORIGIN,
            "x-kalki-csrf": who["csrf"],
            "cookie": f"{self.settings.COOKIE_ACCESS}={who['token']}; {self.settings.COOKIE_CSRF}={who['csrf']}",
        }
        merged.update(headers or {})
        return self.client.request(method, url, headers=merged)

    def repo(self, org_id: str) -> FakeTenant:
        return self.access.repos.setdefault(org_id, FakeTenant(org_id, derive_org8(org_id)))


@pytest.fixture
def h() -> Iterator[Harness]:
    harness = Harness()
    try:
        yield harness
    finally:
        harness.close()


def _signal(signal_id: str, detected_at: int, **over: Any) -> dict[str, Any]:
    return {"id": signal_id, "platform": "instagram", "entity_id": "ent_" + signal_id,
            "source_url": f"https://example.in/{signal_id}", "kind": "comment",
            "excerpt": "asking for a price list", "detected_at": detected_at, "rule_id": None, **over}


def _invite(invite_id: str, org_id: str, created_at: int, **over: Any) -> dict[str, Any]:
    return {"id": invite_id, "org_id": org_id, "email": f"{invite_id}@example.in", "role": "operator",
            "created_at": created_at, "expires_at": NOW + 86_400, "accepted_at": None,
            "revoked_at": None, **over}


# --------------------------------------------------------------------------------------
# GET /signals/feed
# --------------------------------------------------------------------------------------


def test_feed_is_org_scoped_newest_first_and_windowed(h: Harness) -> None:
    h.repo(ORG_A).signals = [
        _signal("sig_old", NOW - 30 * 3600),
        _signal("sig_1h", NOW - 3600),
        _signal("sig_2h", NOW - 2 * 3600, platform="x", kind="mention"),
    ]
    response = h.call("GET", "/api/v1/signals/feed?hours=24&limit=60", h.founder)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["id"] for row in body["items"]] == ["sig_1h", "sig_2h"]
    assert body["items"][0]["platform"] == "instagram"
    assert body["items"][1]["kind"] == "mention"
    # limit is the page size, not a filter
    one = h.call("GET", "/api/v1/signals/feed?hours=24&limit=1", h.founder).json()
    assert [row["id"] for row in one["items"]] == ["sig_1h"]
    # the window widens to the same 168 h the map allows
    assert len(h.call("GET", "/api/v1/signals/feed?hours=48", h.founder).json()["items"]) == 3

    # B's session opens B's handle: the feed is empty because of the schema, not a WHERE mistake.
    assert h.call("GET", "/api/v1/signals/feed", h.founder_b).json()["items"] == []
    assert h.access.opened_keys[-1] == derive_org8(ORG_B)

    # X-Active-Org is a check on the session, never a selector.
    foreign = h.call("GET", "/api/v1/signals/feed", h.founder, headers={"x-active-org": derive_org8(ORG_B)})
    assert foreign.status_code == 403
    assert foreign.json()["error"]["code"] == "no_active_org"


def test_feed_window_and_limit_are_bounded(h: Harness) -> None:
    for query in ("hours=0", "hours=169", "limit=0", "limit=201"):
        response = h.call("GET", f"/api/v1/signals/feed?{query}", h.founder)
        assert response.status_code == 422, (query, response.text)


# --------------------------------------------------------------------------------------
# GET /org/invites
# --------------------------------------------------------------------------------------


def test_invites_list_derives_status_orders_newest_first_and_pages(h: Harness) -> None:
    h.control.invites = [
        _invite("inv_pending", ORG_A, NOW - 10),
        _invite("inv_expired", ORG_A, NOW - 20, expires_at=NOW - 1),
        _invite("inv_revoked", ORG_A, NOW - 30, revoked_at=NOW - 5),
        _invite("inv_accepted", ORG_A, NOW - 40, accepted_at=NOW - 6),
        _invite("inv_other_org", ORG_B, NOW - 1),
    ]
    response = h.call("GET", "/api/v1/org/invites", h.founder)
    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert [row["invite_id"] for row in rows] == ["inv_pending", "inv_expired", "inv_revoked", "inv_accepted"]
    assert [row["status"] for row in rows] == ["pending", "expired", "revoked", "accepted"]
    assert rows[0]["email"] == "inv_pending@example.in"

    page = h.call("GET", "/api/v1/org/invites?limit=2&offset=1", h.founder).json()["items"]
    assert [row["invite_id"] for row in page] == ["inv_expired", "inv_revoked"]
    # another org's invite is simply not in this org's answer
    assert all(row["invite_id"] != "inv_other_org" for row in rows)


def test_invites_are_founder_or_operator_reads_only(h: Harness) -> None:
    assert h.call("GET", "/api/v1/org/invites", h.operator).status_code == 200
    refused = h.call("GET", "/api/v1/org/invites", h.viewer)
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "forbidden"
    # platform_admin is a control role, not tenant authority: without an impersonation seat the
    # session has no tenant role and the guarded read refuses it.
    assert h.call("GET", "/api/v1/org/invites", h.platform).status_code == 403
    # Scoped exception: inside the platform org itself (is_platform_flag) the admin is the
    # home-org founder-equivalent ? one membership row serves both planes there. Customer
    # orgs (flag unset) stay refused, as asserted above.
    h.control.orgs[derive_org8(ORG_A)]["is_platform_flag"] = 1
    platform_home = h.login(USER_PLATFORM, ORG_A, None)
    assert h.call("GET", "/api/v1/org/invites", platform_home).status_code == 200


def test_both_reads_need_a_session(h: Harness) -> None:
    for path in ("/api/v1/signals/feed", "/api/v1/org/invites"):
        response = h.client.get(path)
        assert response.status_code == 401, (path, response.text)
        assert response.json()["error"]["code"] == "unauthenticated"


# --------------------------------------------------------------------------------------
# the session row carries no role; the signed claim does
# --------------------------------------------------------------------------------------


class SessionRowWithoutRole(FakeControl):
    """The real `session_jtis` shape: no role column, so `get_session` answers role=None."""

    async def get_session(self, jti: str) -> dict[str, Any] | None:
        row = self.sessions.get(jti)
        return {**row, "role": None} if row else None


def test_a_role_carrying_session_authenticates_against_the_real_store_shape() -> None:
    """Regression: the drift check compared the row's None role with the claim's founder role.

    That 401'd every founder, operator and impersonation session ("Session claims drifted from
    the grant"), so no tenant role could ever reach a guarded route.
    """
    settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
    tokens = TokenService(settings.jwt_secret)
    control = SessionRowWithoutRole()
    org8 = derive_org8(ORG_A)
    control.orgs[org8] = {"id": ORG_A, "org8": org8, "status": "active"}
    control.users[USER_FOUNDER] = {"id": USER_FOUNDER, "status": "active", "role": "user"}
    jti = new_id()
    control.sessions[jti] = {"jti": jti, "sub": USER_FOUNDER, "typ": "access", "org8": org8,
                             "role": "founder", "kind": "user", "expires_at": int(time.time()) + 900,
                             "revoked_at": None}
    token = tokens.issue(sub=USER_FOUNDER, jti=jti, typ="access", ttl=900, org8=org8, role="founder")
    scope = {"type": "http", "method": "GET", "path": "/api/v1/org/invites",
             "headers": [(b"cookie", f"{settings.COOKIE_ACCESS}={token}".encode())], "state": {}}
    principal = asyncio.run(Tenancy(settings, control, tokens, FakeAccess()).authenticate(
        StarletteRequest(scope), mutation=False))
    assert principal.role == "founder"


# --------------------------------------------------------------------------------------
# the store, against recorded SQL
# --------------------------------------------------------------------------------------


class StubDb:
    """A `Db` that records statements and returns no rows."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        self.statements.append((re.sub(r"\s+", " ", sql).strip(), tuple(params)))
        return []

    async def fetch_one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        self.statements.append((re.sub(r"\s+", " ", sql).strip(), tuple(params)))
        return None

    async def execute(self, sql: str, params: Any = ()) -> int:
        self.statements.append((re.sub(r"\s+", " ", sql).strip(), tuple(params)))
        return 1


def test_recent_signals_sql_is_org_predicated_windowed_and_newest_first() -> None:
    db = StubDb()
    store = TenantStore(db, ORG_A, derive_org8(ORG_A))  # type: ignore[arg-type]
    asyncio.run(store.recent_signals(24, 60))
    sql, params = db.statements[0]
    assert "FROM osint_signals WHERE org_id = %s" in sql
    assert "occurred_at >= %s" in sql
    assert sql.index("ORDER BY occurred_at DESC") < sql.index("LIMIT %s")
    assert params[0] == ORG_A
    assert params[2] == 60
