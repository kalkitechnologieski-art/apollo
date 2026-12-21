"""Proofs for the industry lane (CONTRACT §5): tenancy, DDL-shaped bounds, the reconcile contract,
and a metrics endpoint that reports its own gaps.

Two layers, because one is not enough. The HTTP half runs the real routing, cookies, CSRF, origin,
tenancy and audit path over dict-backed repositories — `create_app(overrides=...)` swaps persistence
and nothing else, which is the only way a cross-tenant proof means anything. The store half runs the
real `TenantStore` against a recording `Db`, so the SQL this lane emits is asserted as text. That is
where the promises a functional test cannot see live: that every statement is org-predicated, that the
org id is never taken from the row being written, and that patching a playbook never names the table
holding history.
"""

from __future__ import annotations

import asyncio
import calendar
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

import pytest
from starlette.testclient import TestClient

from app.core.audit import AuditEntry, AuditWriter
from app.core.config import Settings
from app.core.db import derive_org8
from app.core.errors import ApiError, ErrorCode
from app.core.ratelimit import Bucket, RateLimiter
from app.core.security import TokenService, new_id
from app.core.tenancy import Tenancy
from app.main import create_app
from app.schemas.industry import FootprintOut, PackOut
from app.services.tenant_store import TenantStore
from app.services.tenant_store import (  # the real projections, so the fakes cannot drift from the store
    _row_entity, _row_field, _row_pack, _row_playbook, _row_rule, _row_target)

ORG_A = "aaaaaaaa-0000-4000-8000-00000000000a"
ORG_B = "bbbbbbbb-0000-4000-8000-00000000000b"
USER_A = "11111111-0000-4000-8000-000000000a01"
USER_B = "22222222-0000-4000-8000-000000000b01"
VIEWER_B = "33333333-0000-4000-8000-000000000b02"
ORIGIN = "https://app.kalki.test"
CSRF = "testcsrf" + "0" * 24  # the wire accepts 16..64 chars of [A-Za-z0-9_-]
NOW = int(time.time())
DAY = 86_400


# --------------------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------------------


class FakeControl:
    """`kalki_control` over dicts: exactly the rows the auth chain and the budget read."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.orgs: dict[str, dict[str, Any]] = {}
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


def _duplicate(constraint: str) -> ApiError:
    """The answer the real store gives for a duplicate key (`tenant_store._ddl_refusal`, errno 1062).

    The fakes raise the *translated* error, not a raw driver exception, so the HTTP tests exercise this
    lane's behaviour; `test_a_schema_refusal_becomes_a_named_4xx...` exercises the translation itself
    against the real store.
    """
    return ApiError(409, ErrorCode.CONFLICT, f"{constraint} is already satisfied.",
                    details={"constraint": constraint, "field": "id"})


def _epoch_or_zero(value: Any) -> int:
    """`to_epoch(None)` is 0, and the wire says 0 for "no plan to look yet". The fake has to agree, or
    it would hand a response model a None where the store hands it an int."""
    return int(value) if value else 0


class FakeTenant:
    """`TenantRepo` over dicts, one instance per org.

    Every row keeps the `org_id` of the handle that created it and no lookup consults another handle,
    so a tenant cannot address another tenant's row — the same property the `kt_<org8>` grant gives the
    real store, reproduced where the HTTP layer can be pointed at it. Unique keys are enforced here
    because they are the reason the router pre-checks them.
    """

    def __init__(self, org_id: str, org8: str) -> None:
        self.org_id = org_id
        self.org8 = org8
        self.packs: dict[str, dict[str, Any]] = {}
        self.playbooks: dict[str, dict[str, Any]] = {}
        self.rules: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, dict[str, Any]] = {}
        self.targets: dict[str, dict[str, Any]] = {}
        self.entities: dict[str, dict[str, Any]] = {}
        self.metrics: list[dict[str, Any]] = []
        self.signal_days_by_target: dict[str, list[dict[str, Any]]] = {}  # not `signal_days`: an instance
        # attribute of that name shadows the method below, and the route dies with
        # "'dict' object is not callable" inside the fake rather than anywhere useful.
        # The collector's table. This lane has no statement that reaches it, and one test asserts a
        # row seeded here survives every write the surface can make.
        self.signals: list[dict[str, Any]] = []

    # -- industry_packs ------------------------------------------------------------------------

    async def list_packs(self) -> list[dict[str, Any]]:
        return [_row_pack(p) for p in self.packs.values()]

    async def get_pack(self, code: str) -> dict[str, Any] | None:
        for pack in self.packs.values():
            if pack["code"] == code:
                return _row_pack(pack)
        return None

    async def insert_pack(self, row: dict[str, Any]) -> dict[str, Any]:
        if any(p["code"] == row["code"] for p in self.packs.values()):
            raise _duplicate("uq_pack_code")
        stored = {"org_id": self.org_id, "playbook_count": 0, "created_at": NOW, "updated_at": NOW,
                  "icp": None, "weights": None, "lexicon": None, "notes": None, **row}
        self.packs[stored["id"]] = stored
        return _row_pack(stored)

    async def update_pack(self, pack_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        stored = self.packs.get(pack_id)
        if stored is None:
            return None
        stored.update({k: v for k, v in patch.items() if k in
                       {"label", "family", "icp", "weights", "lexicon", "is_default", "enabled", "notes"}})
        return _row_pack(stored)

    # -- signal_playbooks ------------------------------------------------------------------------

    async def list_playbooks(self, pack_id: str | None = None) -> list[dict[str, Any]]:
        codes = {p["id"]: p["code"] for p in self.packs.values()}
        rows = [r for r in self.playbooks.values() if pack_id is None or r["pack_id"] == pack_id]
        return [_row_playbook({**r, "pack_code": codes.get(r["pack_id"], "")}) for r in sorted(rows, key=lambda r: r["id"])]

    async def get_playbook(self, playbook_id: str) -> dict[str, Any] | None:
        row = self.playbooks.get(playbook_id)
        if row is None:
            return None
        return _row_playbook({**row, "pack_code": (self.packs.get(row["pack_id"]) or {}).get("code", "")})

    async def insert_playbook(self, row: dict[str, Any]) -> dict[str, Any]:
        if row["pack_id"] not in self.packs:
            raise _duplicate("fk_playbook_pack")
        for existing in self.playbooks.values():
            if (existing["pack_id"], existing["platform"], existing["signal_kind"]) == \
                    (row["pack_id"], row["platform"], row["signal_kind"]):
                raise _duplicate("uq_playbook")
        stored = {"org_id": self.org_id, "rule_id": None, "yield_7d": 0, "last_yield_at": 0,
                  "selector_text": None, "params": None, "created_at": NOW, "updated_at": NOW,
                  "review_state": "active", **row}
        self.playbooks[stored["id"]] = stored
        return await self.get_playbook(stored["id"])  # type: ignore[return-value]

    async def update_playbook(self, playbook_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        stored = self.playbooks.get(playbook_id)
        if stored is None:
            return None
        allowed = {"selector_text", "params", "tier_policy", "enabled", "weight", "poll_interval_minutes",
                   "daily_entity_cap", "review_state"}
        stored.update({k: v for k, v in patch.items() if k in allowed})
        return await self.get_playbook(playbook_id)

    async def set_playbook_rule(self, playbook_id: str, rule_id: str) -> None:
        stored = self.playbooks.get(playbook_id)
        if stored is not None:
            stored["rule_id"] = rule_id

    # -- signal_rules (the derived artifact) -------------------------------------------------------

    async def list_rules(self) -> list[dict[str, Any]]:
        return [_row_rule(r) for r in sorted(self.rules.values(), key=lambda r: r["name"])]

    async def insert_rule(self, row: dict[str, Any]) -> dict[str, Any]:
        if any(r["name"] == row["name"] for r in self.rules.values()):
            raise _duplicate("uq_rule_name")
        # The id is minted, not demanded: `TenantStore.insert_rule` does `row.get("id") or _uid()`, and
        # reconcile hands it a `_rule_wanted` dict that has no id on purpose. Reading `row["id"]` here
        # made the fake stricter than the store and reported a production crash that did not exist.
        stored = {"id": new_id(), "org_id": self.org_id, "last_run_at": 0, "query_text": None,
                  "criteria": None, "enabled": True, "poll_interval_minutes": 240, **row}
        self.rules[stored["id"]] = stored
        return _row_rule(stored)

    async def update_rule(self, rule_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        stored = self.rules.get(rule_id)
        if stored is None:
            return None
        stored.update({k: v for k, v in patch.items() if k in
                       {"name", "platform", "signal_kind", "query_text", "criteria", "enabled",
                        "poll_interval_minutes"}})
        return _row_rule(stored)

    # -- entity_field_defs ------------------------------------------------------------------------

    async def list_field_defs(self) -> list[dict[str, Any]]:
        return [_row_field(f) for f in sorted(self.fields.values(), key=lambda f: (f["position"], f["code"]))]

    async def get_field_def(self, code: str) -> dict[str, Any] | None:
        for field in self.fields.values():
            if field["code"] == code:
                return _row_field(field)
        return None

    async def insert_field_def(self, row: dict[str, Any]) -> dict[str, Any]:
        if any(f["code"] == row["code"] for f in self.fields.values()):
            raise _duplicate("uq_field_code")
        stored = {"org_id": self.org_id, "options": None, "section": "general", "required_for_stage": None,
                  "searchable": False, "position": 100, "enabled": True, "created_at": NOW, "updated_at": NOW,
                  **row}
        self.fields[stored["id"]] = stored
        return _row_field(stored)

    async def update_field_def(self, field_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        stored = self.fields.get(field_id)
        if stored is None:
            return None
        stored.update({k: v for k, v in patch.items() if k in
                       {"label", "value_type", "options", "section", "required_for_stage", "searchable",
                        "position", "enabled"}})
        return _row_field(stored)

    # -- footprint_targets ------------------------------------------------------------------------

    async def list_footprints(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        rows = list(self.targets.values())
        for key in ("platform", "watch_state", "target_kind", "entity_id"):
            if filters.get(key):
                rows = [r for r in rows if str(r.get(key)) == str(filters[key])]
        if filters.get("q"):
            needle = str(filters["q"]).lower()
            rows = [r for r in rows if needle in str(r["handle"]).lower()
                    or needle in str(r.get("display_name") or "").lower()]
        rows.sort(key=lambda r: (-int(r["priority"]), str(r["platform"]), str(r["handle"])))
        offset, limit = int(filters.get("offset") or 0), int(filters.get("limit") or 200)
        return [_row_target(r) for r in rows[offset:offset + limit]]

    async def get_footprint(self, target_id: str) -> dict[str, Any] | None:
        stored = self.targets.get(target_id)
        return _row_target(stored) if stored else None

    async def insert_footprint(self, row: dict[str, Any]) -> dict[str, Any]:
        for existing in self.targets.values():
            if existing["platform"] == row["platform"] and existing["handle"].lower() == row["handle"].lower():
                raise _duplicate("uq_target_handle")
        stored = {"org_id": self.org_id, "last_status": None, "last_error_code": None, "last_captured_at": 0,
                  "consecutive_failures": 0, "created_at": NOW, "updated_at": NOW, "entity_id": None,
                  "profile_url": None, "display_name": None, **row,
                  "next_capture_at": _epoch_or_zero(row.get("next_capture_at"))}
        self.targets[stored["id"]] = stored
        return _row_target(stored)

    async def update_footprint(self, target_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        stored = self.targets.get(target_id)
        if stored is None:
            return None
        for key, value in patch.items():
            if key in {"entity_id", "profile_url", "display_name", "target_kind", "capture_tier", "watch_state",
                       "priority", "next_capture_at"}:
                stored[key] = _epoch_or_zero(value) if key == "next_capture_at" else value
        return _row_target(stored)

    async def delete_footprint(self, target_id: str) -> bool:
        return self.targets.pop(target_id, None) is not None

    async def metric_points(self, target_id: str, since: int) -> list[dict[str, Any]]:
        return [dict(m) for m in self.metrics if m["target_id"] == target_id and int(m["at"]) >= since]

    async def signal_days(self, target_id: str, since: int) -> list[dict[str, Any]]:
        return [dict(d) for d in self.signal_days_by_target.get(target_id, []) if int(d["at"]) >= since]

    # -- leads (only the `entity_id` read of the footprint writes needs this) ----------------------

    async def get_entity(self, entity_id: str) -> dict[str, Any] | None:
        stored = self.entities.get(entity_id)
        return _row_entity(stored) if stored else None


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


class Harness:
    """The real application over fake persistence."""

    def __init__(self) -> None:
        self.settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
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
            # No BootHandles: `start_services` sees fakes were injected and opens nothing.
            "extras": {},
        })
        self.client: TestClient = TestClient(self.app, base_url="http://testserver",
                                             raise_server_exceptions=False)
        self.client.__enter__()
        for org in (ORG_A, ORG_B):
            self.control.orgs[derive_org8(org)] = {"id": org, "org8": derive_org8(org), "status": "active"}
        for user, org in ((USER_A, ORG_A), (USER_B, ORG_B), (VIEWER_B, ORG_B)):
            self.control.users[user] = {"id": user, "org_id": org, "status": "active", "role": "user",
                                        "totp_verified_at": NOW}
        self.who_a = self.login(USER_A, ORG_A, "founder")
        self.who_b = self.login(USER_B, ORG_B, "founder")
        self.viewer_b = self.login(VIEWER_B, ORG_B, "viewer")

    def close(self) -> None:
        self.client.__exit__(None, None, None)

    def login(self, user_id: str, org_id: str, role: str) -> dict[str, str]:
        org8 = derive_org8(org_id)
        jti = new_id()
        token = self.tokens.issue(sub=user_id, jti=jti, typ="access", ttl=900, org8=org8, role=role)
        self.control.sessions[jti] = {"jti": jti, "sub": user_id, "typ": "access", "org8": org8, "role": role,
                                      "kind": "user", "expires_at": int(time.time()) + 900, "revoked_at": None}
        return {"user_id": user_id, "org_id": org_id, "org8": org8, "token": token, "csrf": CSRF}

    def call(self, method: str, url: str, who: dict[str, str], *, json: Any = None, params: Any = None,
             headers: dict[str, str] | None = None) -> Any:
        merged = {
            "origin": ORIGIN,
            "x-kalki-csrf": who["csrf"],
            "cookie": f"{self.settings.COOKIE_ACCESS}={who['token']}; {self.settings.COOKIE_CSRF}={who['csrf']}",
        }
        merged.update(headers or {})
        return self.client.request(method, url, json=json, params=params, headers=merged)

    def repo(self, org_id: str) -> FakeTenant:
        # Opened on demand, exactly as `FakeAccess.tenant` does it, so a test can assert on a tenant that
        # made no calls — "every row carries its own org_id" has to hold for the empty repo too. The
        # refused-write proof checks `access.repos` directly, so this stays honest.
        return self.access.repos.setdefault(org_id, FakeTenant(org_id, derive_org8(org_id)))


@pytest.fixture
def h() -> Iterator[Harness]:
    harness = Harness()
    try:
        yield harness
    finally:
        harness.close()


# The Zealer seed's own vocabulary (`db/seed/002-zealer-tenant.sql`), copied rather than reinvented so
# these tests fail if the lane drifts from what a real tenant starts with.
PACK = {"code": "astro_wellness_marketplace", "label": "Astrology, therapy and wellness consultations",
        "family": "services_marketplace", "is_default": True, "enabled": True,
        "weights": {"price_change": 18, "top_rater_unclaimed": 20},
        "lexicon": {"include": ["kundli", "tarot reading"], "demand_events": ["navratri"]}}


def add_pack(h: Harness, who: dict[str, str] | None = None, **over: Any) -> dict[str, Any]:
    response = h.call("POST", "/api/v1/org/packs", who or h.who_a, json={**PACK, **over})
    assert response.status_code == 201, response.text
    return response.json()


def add_playbook(h: Harness, platform: str, signal_kind: str, who: dict[str, str] | None = None,
                 **over: Any) -> dict[str, Any]:
    body = {"pack_code": PACK["code"], "platform": platform, "signal_kind": signal_kind,
            "selector_text": f"{signal_kind} on {platform}", "weight": 12, **over}
    response = h.call("POST", "/api/v1/org/playbooks", who or h.who_a, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def add_footprint(h: Harness, platform: str, handle: str, who: dict[str, str] | None = None,
                  **over: Any) -> dict[str, Any]:
    response = h.call("POST", "/api/v1/footprints", who or h.who_a,
                      json={"platform": platform, "handle": handle, **over})
    assert response.status_code == 201, response.text
    return response.json()


def named_fields(response: Any) -> list[str]:
    """The field list the error taxonomy carries (`details.fields`), sorted as the handler emits it."""
    return list(response.json()["error"]["details"]["fields"])


# --------------------------------------------------------------------------------------
# tenancy
# --------------------------------------------------------------------------------------


def test_a_tenant_cannot_read_or_patch_anothers_configuration(h: Harness) -> None:
    """The rule that kills most bugs here, proved at the boundary the console actually uses.

    org8 names the schema and `org_id` is the session's uuid, so a foreign id is simply *absent* — and
    absent answers 404, never a 403 that confirms the row exists somewhere.
    """
    pack = add_pack(h)
    playbook = add_playbook(h, "instagram", "consultant_on_other_marketplace")
    field = {"code": "practice", "label": "Practice", "value_type": "enum", "options": ["Astrology"]}
    assert h.call("PUT", "/api/v1/org/fields", h.who_a, json={"fields": [field]}).status_code == 200
    target = add_footprint(h, "youtube", "rivalastrology")

    # B sees none of A's surface.
    assert h.call("GET", "/api/v1/org/packs", h.who_b).json() == []
    assert h.call("GET", "/api/v1/footprints", h.who_b).json() == []
    assert h.call("GET", "/api/v1/org/fields", h.who_b).json() == []
    assert h.call("GET", f"/api/v1/org/packs/{PACK['code']}/playbooks", h.who_b).status_code == 404
    assert h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_b).status_code == 404

    # ...and cannot patch it, whichever id shape the path takes.
    for method, url, body in (
            ("PATCH", "/api/v1/org/packs", {"code": PACK["code"], "label": "Renamed by a stranger"}),
            ("PATCH", f"/api/v1/org/playbooks/{playbook['id']}", {"enabled": False}),
            ("PATCH", f"/api/v1/footprints/{target['id']}", {"watch_state": "archived"}),
            ("DELETE", f"/api/v1/footprints/{target['id']}", None)):
        refused = h.call(method, url, h.who_b, json=body)
        assert refused.status_code == 404, (method, url, refused.text)
        assert refused.json()["error"]["code"] == "not_found"
    assert h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_b).json()["playbooks"] == 0

    # A is untouched by every one of those attempts.
    assert h.repo(ORG_A).packs[pack["id"]]["label"] == PACK["label"]
    assert h.repo(ORG_A).playbooks[playbook["id"]]["enabled"] is True
    assert h.repo(ORG_A).targets[target["id"]]["watch_state"] == "watching"
    assert [f["label"] for f in h.repo(ORG_A).fields.values()] == ["Practice"]
    # B's own field PUT created a row in B and nowhere else.
    assert h.call("PUT", "/api/v1/org/fields", h.who_b, json={"fields": [field]}).status_code == 200
    assert [f["org_id"] for f in h.repo(ORG_B).fields.values()] == [ORG_B]

    # A cannot take B's pack by code either: it reads as "not found", not as "not yours".
    add_pack(h, h.who_b, code="d2c_grocery", label="Grocery delivery in tier 2 cities",
             family="d2c_retail", is_default=False)
    assert h.call("PATCH", "/api/v1/org/packs", h.who_a,
                  json={"code": "d2c_grocery", "label": "Mine now"}).status_code == 404
    assert [p["label"] for p in h.repo(ORG_B).packs.values()] == ["Grocery delivery in tier 2 cities"]


def test_no_row_is_written_under_another_org_and_the_header_is_only_a_check(h: Harness) -> None:
    add_pack(h)
    add_footprint(h, "telegram", "rivaloffers")
    add_playbook(h, "news", "funding_event")
    h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a)
    for repo in (h.repo(ORG_A), h.repo(ORG_B)):
        for table in (repo.packs, repo.playbooks, repo.targets, repo.fields, repo.rules):
            for row in table.values():
                assert row["org_id"] == repo.org_id, (repo.org8, row.get("id"))

    # `X-Active-Org` names an org, it never selects one: a foreign value is refused before a tenant
    # handle is minted, and a wild value never reaches a lookup — let alone a schema name.
    foreign = h.call("GET", "/api/v1/org/packs", h.who_a, headers={"x-active-org": derive_org8(ORG_B)})
    assert foreign.status_code == 403
    assert foreign.json()["error"]["code"] == "no_active_org"
    wild = h.call("GET", "/api/v1/org/packs", h.who_a, headers={"x-active-org": "kalki_control; DROP x"})
    assert wild.status_code == 403
    assert wild.json()["error"]["code"] == "no_active_org"
    assert h.call("GET", "/api/v1/org/packs", h.who_a, headers={"x-active-org": ORG_A}).status_code == 200
    assert h.call("GET", "/api/v1/org/packs", h.who_a, headers={"x-active-org": derive_org8(ORG_A)}).status_code == 200


def test_reads_need_a_session_and_writes_need_a_role(h: Harness) -> None:
    assert h.client.get("/api/v1/org/packs").status_code == 401
    assert h.client.post("/api/v1/footprints", json={"platform": "web", "handle": "x.com/a"}).status_code == 401
    # A viewer resolves and is allowed to read, and is refused the write — the 403 that is allowed to
    # exist, because a role is not a secret.
    assert h.call("GET", "/api/v1/org/packs", h.viewer_b).status_code == 200
    refused = h.call("POST", "/api/v1/footprints", h.viewer_b, json={"platform": "web", "handle": "x.com/a"})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "forbidden"
    # A mutation without the origin/CSRF pair never reaches a repository.
    naked = h.client.request("POST", "/api/v1/footprints", json={"platform": "web", "handle": "x.com/a"},
                             headers={"cookie": f"{h.settings.COOKIE_ACCESS}={h.who_a['token']}"})
    assert naked.status_code == 403
    assert naked.json()["error"]["code"] in {"origin_not_allowed", "csrf_failed"}
    assert ORG_A not in h.access.repos, "a refused write opened a tenant handle"
    add_pack(h)
    assert h.call("GET", "/api/v1/org/packs", h.who_a).status_code == 200


def test_a_create_repeated_under_the_same_idempotency_key_is_a_conflict(h: Harness) -> None:
    body = {**PACK, "code": "saas_b2b_ops", "family": "saas_b2b", "label": "Ops tooling for SaaS teams",
            "is_default": False}
    key = {"idempotency-key": "pack-" + new_id()}
    assert h.call("POST", "/api/v1/org/packs", h.who_a, json=body, headers=key).status_code == 201
    replay = h.call("POST", "/api/v1/org/packs", h.who_a, json=body, headers=key)
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "conflict"
    changed = h.call("POST", "/api/v1/org/packs", h.who_a, json={**body, "label": "A different body"}, headers=key)
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "idempotency_conflict"
    assert len(h.repo(ORG_A).packs) == 1


# --------------------------------------------------------------------------------------
# bounds: what the DDL can refuse must be refused by name, as a 4xx
# --------------------------------------------------------------------------------------


def test_a_cap_outside_the_schema_bounds_is_refused_by_name_not_as_a_500(h: Harness) -> None:
    """`chk_playbook_cap CHECK (daily_entity_cap BETWEEN 1 AND 5000)`."""
    add_pack(h)
    for cap in (0, 5001, -1, 100_000):
        response = h.call("POST", "/api/v1/org/playbooks", h.who_a,
                          json={"pack_code": PACK["code"], "platform": "reddit",
                                "signal_kind": "payout_complaint", "daily_entity_cap": cap})
        assert response.status_code == 422, (cap, response.text)
        assert response.json()["error"]["code"] == "invalid_body"
        assert named_fields(response) == ["daily_entity_cap"], response.text
    # The edges the CHECK allows are accepted, so the bound is the schema's and not an invention.
    for cap in (1, 5000):
        created = h.call("POST", "/api/v1/org/playbooks", h.who_a,
                         json={"pack_code": PACK["code"], "platform": f"web{cap}",
                               "signal_kind": f"price_change_{cap}", "daily_entity_cap": cap})
        assert created.status_code == 201, created.text
        assert created.json()["daily_entity_cap"] == cap
    # A cap on an existing switch is retuned the same way, and the same bound applies to the patch.
    playbook = add_playbook(h, "reddit", "payout_complaint", daily_entity_cap=200)
    assert h.call("PATCH", f"/api/v1/org/playbooks/{playbook['id']}", h.who_a,
                  json={"daily_entity_cap": 9000}).status_code == 422


def test_every_check_that_can_refuse_a_write_names_its_field(h: Harness) -> None:
    add_pack(h)
    pack_cases: list[tuple[dict[str, Any], str]] = [
        # `chk_pack_family` is a closed IN list, and it is a taxonomy: a family is a schema decision,
        # a platform is a row.
        ({"family": "quantum_services"}, "family"),
        ({"label": "x"}, "label"),                        # chk_pack_label: 2..120 after TRIM
        ({"label": "y" * 121}, "label"),
        ({"code": "Bad Code!"}, "code"),                  # chk_pack_code regexp
        ({"code": "a"}, "code"),                          # the code needs two characters
        ({"weights": "not an object"}, "weights"),         # *_shape CHECK (x IS NULL OR JSON_VALID(x))
        ({"notes": "n" * 501}, "notes"),
    ]
    for index, (over, field) in enumerate(pack_cases):
        response = h.call("POST", "/api/v1/org/packs", h.who_a,
                          json={**PACK, "code": f"case_pack_{index}", "is_default": False, **over})
        assert response.status_code == 422, (over, response.text)
        assert named_fields(response) == [field], (over, response.text)
        assert response.json()["error"]["code"] == "invalid_body"

    playbook_cases: list[tuple[dict[str, Any], str]] = [
        ({"poll_interval_minutes": 5}, "poll_interval_minutes"),    # chk_playbook_cadence 15..10080
        ({"poll_interval_minutes": 10081}, "poll_interval_minutes"),
        ({"weight": 101}, "weight"),                                 # chk_playbook_weight 0..100
        ({"weight": -1}, "weight"),
        ({"tier_policy": "prefer_t9"}, "tier_policy"),                # chk_playbook_tier
        ({"review_state": "sleeping"}, "review_state"),               # chk_playbook_review (patch only)
        ({"signal_kind": "x"}, "signal_kind"),                        # chk_playbook_kind 2..48
        ({"params": "not an object"}, "params"),                       # chk_playbook_params
    ]
    for index, (over, field) in enumerate(playbook_cases):
        body = {"pack_code": PACK["code"], "platform": "web", "signal_kind": f"case_kind_{index}"}
        if field == "review_state":
            body["review_state"] = "active"
        body.update(over)
        response = h.call("POST", "/api/v1/org/playbooks", h.who_a, json=body)
        assert response.status_code == 422, (over, response.text)
        assert named_fields(response) == [field], (over, response.text)

    footprint_cases: list[tuple[dict[str, Any], str]] = [
        ({"priority": 10}, "priority"),                     # chk_target_priority 0..9
        ({"priority": -1}, "priority"),
        ({"capture_tier": "t9"}, "capture_tier"),           # chk_target_tier t0..t3
        ({"watch_state": "later"}, "watch_state"),           # chk_target_state
        ({"target_kind": "person"}, "target_kind"),         # §6: a target is an account, not a person
        ({"handle": ""}, "handle"),                          # chk_target_handle 1..191
        ({"next_capture_at": 12345}, "next_capture_at"),      # outside the epoch window the wire carries
    ]
    for index, (over, field) in enumerate(footprint_cases):
        body = {"platform": "web", "handle": f"example.com/case_{index}"}
        body.update(over)
        response = h.call("POST", "/api/v1/footprints", h.who_a, json=body)
        assert response.status_code == 422, (over, response.text)
        assert named_fields(response) == [field], (over, response.text)

    # A handle that is legal to send and empty once normalised is still a `handle` problem, and it is
    # refused before any write is attempted.
    hollow = h.call("POST", "/api/v1/footprints", h.who_a, json={"platform": "web", "handle": "@/"})
    assert hollow.status_code == 422, hollow.text
    assert hollow.json()["error"]["details"] == {"field": "handle"}
    assert not h.repo(ORG_A).targets or all(t["handle"] for t in h.repo(ORG_A).targets.values())


def test_platform_is_an_open_vocabulary_and_the_seed_labels_are_accepted(h: Harness) -> None:
    """The one place this lane must be wider than a list: a new industry's surface is configuration.

    `signal_playbooks.platform` is a free VARCHAR(32) with only a length CHECK, and
    `collectors/validate.py::platform` enforces the same shape for the same reason. No closed platform
    list belongs anywhere in this lane.
    """
    add_pack(h)
    for platform, kind in (("whatsapp_channel", "competitor_offer_launch"), ("app_store", "app_review_signal"),
                           ("google_reviews", "service_complaint"), ("search_trends", "festival_demand_surge"),
                           ("mastodon", "demand_intent"), ("a" * 32, "price_change")):
        response = h.call("POST", "/api/v1/org/playbooks", h.who_a,
                          json={"pack_code": PACK["code"], "platform": platform, "signal_kind": kind})
        assert response.status_code == 201, (platform, response.text)
        assert response.json()["platform"] == platform
    listed = {p["platform"] for p in h.call("GET", f"/api/v1/org/packs/{PACK['code']}/playbooks", h.who_a).json()}
    assert {"whatsapp_channel", "app_store", "google_reviews", "search_trends", "mastodon"} <= listed

    # What is refused is a *shape* problem, never an unknown name: 33 characters and a hyphen are both
    # outside what the ascii column can hold.
    too_long = h.call("POST", "/api/v1/org/playbooks", h.who_a,
                      json={"pack_code": PACK["code"], "platform": "a" * 33, "signal_kind": "price_change"})
    assert too_long.status_code == 422
    assert named_fields(too_long) == ["platform"]
    hyphen = h.call("POST", "/api/v1/footprints", h.who_a, json={"platform": "you-tube", "handle": "somechannel"})
    assert hyphen.status_code == 422
    assert named_fields(hyphen) == ["platform"]

    # The same labels work where an operator uses them: as a target and as a filter.
    add_footprint(h, "whatsapp_channel", "zealer_offers")
    filtered = h.call("GET", "/api/v1/footprints", h.who_a, params={"platform": "whatsapp_channel"})
    assert filtered.status_code == 200
    assert [r["platform"] for r in filtered.json()] == ["whatsapp_channel"]


def test_a_duplicate_is_a_conflict_and_not_a_crash(h: Harness) -> None:
    add_pack(h)
    again = h.call("POST", "/api/v1/org/packs", h.who_a, json={**PACK, "label": "Second try"})
    assert again.status_code == 409, again.text
    assert again.json()["error"]["code"] == "conflict"
    assert again.json()["error"]["details"]["field"] == "code"

    add_playbook(h, "instagram", "audience_overlap")
    clash = h.call("POST", "/api/v1/org/playbooks", h.who_a,
                   json={"pack_code": PACK["code"], "platform": "instagram", "signal_kind": "audience_overlap"})
    assert clash.status_code == 409
    assert clash.json()["error"]["details"]["constraint"] == "uq_playbook"
    # The key is (pack, platform, signal_kind): the same kind on another platform is a new switch.
    assert h.call("POST", "/api/v1/org/playbooks", h.who_a,
                  json={"pack_code": PACK["code"], "platform": "telegram",
                        "signal_kind": "audience_overlap"}).status_code == 201

    # A second default pack collides with `uq_pack_default`, the generated-column unique index.
    second_default = h.call("POST", "/api/v1/org/packs", h.who_a,
                            json={**PACK, "code": "d2c_grocery", "family": "d2c_retail", "label": "Grocery"})
    assert second_default.status_code == 409, second_default.text
    assert second_default.json()["error"]["details"]["field"] == "is_default"
    assert second_default.json()["error"]["details"]["constraint"] == "uq_pack_default"


# --------------------------------------------------------------------------------------
# reconcile: the playbook is the source, signal_rules is the artifact
# --------------------------------------------------------------------------------------


def test_reconcile_converges_instead_of_accumulating(h: Harness) -> None:
    add_pack(h)
    add_playbook(h, "web", "price_change", daily_entity_cap=60, weight=18, tier_policy="prefer_t1")
    add_playbook(h, "instagram", "consultant_on_other_marketplace", daily_entity_cap=300)
    add_playbook(h, "app_store", "app_review_signal", enabled=False)

    first = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a)
    assert first.status_code == 200, first.text
    summary = first.json()
    assert (summary["playbooks"], summary["created"], summary["retired"]) == (3, 3, 0)
    repo = h.repo(ORG_A)
    assert len(repo.rules) == 3
    names = sorted(r["name"] for r in repo.rules.values())
    assert all(n.startswith("pb|") and len(n) <= 120 for n in names), names

    # The pairing is written back, which is what lets a later reconcile adopt instead of duplicate.
    for playbook in h.call("GET", f"/api/v1/org/packs/{PACK['code']}/playbooks", h.who_a).json():
        rule = repo.rules[repo.playbooks[playbook["id"]]["rule_id"]]
        assert rule["platform"] == playbook["platform"]
        assert rule["signal_kind"] == playbook["signal_kind"]
        assert rule["poll_interval_minutes"] == playbook["poll_interval_minutes"]
        assert rule["enabled"] is playbook["enabled"]
        assert rule["query_text"] == playbook["selector_text"]
        # `signal_rules` has no weight, cap or tier column, so those ride in `criteria` and the
        # collector reads them from there.
        assert rule["criteria"]["daily_entity_cap"] == playbook["daily_entity_cap"]
        assert rule["criteria"]["tier_policy"] == playbook["tier_policy"]
        assert rule["criteria"]["weight"] == playbook["weight"]
        assert rule["criteria"]["pack_code"] == PACK["code"]
        assert rule["criteria"]["playbook_id"] == playbook["id"]

    # The proof: a second pass over an unchanged board changes nothing at all.
    second = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()
    assert (second["created"], second["updated"], second["retired"], second["unchanged"]) == (0, 0, 0, 3)
    assert second["rules"] == 3
    assert sorted(r["name"] for r in repo.rules.values()) == names
    for _ in range(3):
        again = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()
        assert (again["created"], again["updated"], again["retired"], again["rules"]) == (0, 0, 0, 3)


def test_reconcile_follows_the_switch_and_repairs_a_lost_pairing(h: Harness) -> None:
    add_pack(h)
    playbook = add_playbook(h, "reddit", "payout_complaint", daily_entity_cap=200)
    assert h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()["created"] == 1
    repo = h.repo(ORG_A)
    rule = repo.rules[repo.playbooks[playbook["id"]]["rule_id"]]

    patched = h.call("PATCH", f"/api/v1/org/playbooks/{playbook['id']}", h.who_a,
                     json={"daily_entity_cap": 20, "enabled": False, "review_state": "no_yield"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["daily_entity_cap"] == 20
    # An edit is a proposal until it is materialised: the derived rule still says what it said.
    assert rule["criteria"]["daily_entity_cap"] == 200
    assert rule["enabled"] is True

    after = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()
    assert (after["created"], after["updated"], after["rules"]) == (0, 1, 1)
    assert repo.rules[rule["id"]] is rule
    assert rule["enabled"] is False
    assert rule["criteria"]["daily_entity_cap"] == 20
    assert rule["criteria"]["playbook_id"] == playbook["id"]

    # A lost pairing (`fk_playbook_rule` is ON DELETE SET NULL) is adopted by deterministic name and
    # never duplicated.
    repo.playbooks[playbook["id"]]["rule_id"] = None
    repaired = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()
    assert (repaired["created"], repaired["rules"], repaired["retired"]) == (0, 1, 0)
    assert repo.playbooks[playbook["id"]]["rule_id"] == rule["id"]
    assert len(repo.rules) == 1


def test_a_deleted_playbook_retires_its_rule_and_keeps_the_history(h: Harness) -> None:
    add_pack(h)
    playbook = add_playbook(h, "jobs", "competitor_hiring_push")
    assert h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()["created"] == 1
    repo = h.repo(ORG_A)
    # `rule_id` comes from the store: the 201 body predates reconcile, and reconcile is what makes a rule.
    rule_id = repo.playbooks[playbook["id"]]["rule_id"]
    collected = [{"id": "sig_1", "rule_id": rule_id, "kind": "competitor_hiring_push",
                  "excerpt": "hiring 40 astrologers in Indore"}]
    repo.signals = [dict(s) for s in collected]

    del repo.playbooks[playbook["id"]]
    summary = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()
    assert (summary["created"], summary["updated"], summary["retired"], summary["playbooks"]) == (0, 0, 1, 0)
    assert repo.rules[rule_id]["enabled"] is False
    # Retired, not deleted: the rule row and every signal it collected survive the config edit.
    assert repo.signals == collected
    assert h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()["retired"] == 0


def test_reconcile_reports_rules_it_did_not_make_and_leaves_them_alone(h: Harness) -> None:
    add_pack(h)
    hand_made = {"id": new_id(), "org_id": ORG_A, "name": "festival spike (manual)", "platform": "search_trends",
                 "signal_kind": "festival_demand_surge", "query_text": "kundli online", "criteria": {},
                 "enabled": True, "poll_interval_minutes": 1440, "last_run_at": 0}
    h.repo(ORG_A).rules[hand_made["id"]] = hand_made
    add_playbook(h, "x", "rival_announcement")

    summary = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()
    assert [o["name"] for o in summary["orphans"]] == ["festival spike (manual)"]
    assert (summary["created"], summary["retired"], summary["rules"]) == (1, 0, 2)
    assert h.repo(ORG_A).rules[hand_made["id"]] == hand_made


def test_reconcile_can_be_scoped_to_one_pack(h: Harness) -> None:
    add_pack(h)
    add_playbook(h, "web", "price_change")
    other = add_pack(h, code="d2c_grocery", label="Grocery delivery in tier 2 cities", family="d2c_retail",
                     is_default=False)
    assert other["code"] == "d2c_grocery"
    add_playbook(h, "jobs", "competitor_hiring_push", pack_code="d2c_grocery")

    scoped = h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a, params={"pack_code": "d2c_grocery"})
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["playbooks"] == 1
    assert len(h.repo(ORG_A).rules) == 1
    assert [r["signal_kind"] for r in h.repo(ORG_A).rules.values()] == ["competitor_hiring_push"]
    assert h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a,
                  params={"pack_code": "no_such_pack"}).status_code == 404


def test_patch_changes_collection_never_history(h: Harness) -> None:
    """CONTRACT §5, verbatim: *"PATCH /org/playbooks/{id} changes collection, never history: no
    playbook edit rewrites an existing `osint_signals` row."*

    Two halves: the HTTP path cannot reach the table, and the SQL it emits never names it.
    """
    add_pack(h)
    playbook = add_playbook(h, "youtube", "top_rater_unclaimed")
    assert h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a).json()["created"] == 1
    repo = h.repo(ORG_A)
    repo.signals = [{"id": "sig_1", "rule_id": playbook["rule_id"], "kind": "top_rater_unclaimed",
                     "excerpt": "48k avg views, no booking link", "detected_at": 1_700_000_000}]
    before_signals = [dict(s) for s in repo.signals]
    before_rules = {rid: dict(r) for rid, r in repo.rules.items()}

    for patch in ({"enabled": False}, {"daily_entity_cap": 40}, {"weight": 3}, {"review_state": "no_yield"},
                  {"tier_policy": "force_t2"}, {"selector_text": "rewritten", "params": {"window_days": 30}}):
        response = h.call("PATCH", f"/api/v1/org/playbooks/{playbook['id']}", h.who_a, json=patch)
        assert response.status_code == 200, response.text
        for key, value in patch.items():
            assert response.json()[key] == value

    assert repo.signals == before_signals, "a playbook edit reached the signal history"
    assert repo.rules == before_rules, "a playbook edit rewrote the derived rule"
    assert repo.playbooks[playbook["id"]]["daily_entity_cap"] == 40
    # A patch cannot move the identity of the row, either: that would re-point the derived rule.
    for attempt in ({"platform": "instagram"}, {"signal_kind": "price_change"}, {"pack_id": new_id()},
                    {"id": new_id()}, {"rule_id": new_id()}):
        refused = h.call("PATCH", f"/api/v1/org/playbooks/{playbook['id']}", h.who_a, json=attempt)
        assert refused.status_code == 422, attempt
    assert repo.playbooks[playbook["id"]]["platform"] == "youtube"

    # And the store proves it in SQL: the only tables a playbook patch names are its own.
    row = _ddl_row("signal_playbooks")
    db = StubDb(rows={"signal_playbooks": row, "industry_packs": _ddl_row("industry_packs")})
    store = TenantStore(db, ORG_A, derive_org8(ORG_A))  # type: ignore[arg-type]
    assert run(store.update_playbook(row["id"], {"daily_entity_cap": 40, "enabled": False}))
    assert db.statements, "the patch emitted no SQL at all"
    assert not [s for s, _ in db.statements if "osint_signals" in s], db.statements
    assert db.tables_named() == {"signal_playbooks", "industry_packs"}, db.tables_named()
    assert all("org_id = %s" in s for s, _ in db.statements), db.statements
    assert not [s for s, _ in db.statements if s.lower().startswith("insert")], db.statements


# --------------------------------------------------------------------------------------
# field definitions
# --------------------------------------------------------------------------------------


def test_field_definitions_are_upserted_and_never_deleted(h: Harness) -> None:
    """The DDL table is `entity_field_defs`; the console's screen is the CRM's column list."""
    zealer = [
        {"code": "practice", "label": "Practice", "value_type": "enum",
         "options": ["Astrology", "Tarot", "Vastu", "Therapy"], "section": "profile",
         "required_for_stage": "qualified", "searchable": True, "position": 10},
        {"code": "languages", "label": "Languages offered", "value_type": "multi_enum",
         "options": ["Hindi", "English", "Tamil"], "section": "profile", "searchable": True, "position": 20},
        {"code": "avg_ticket", "label": "Average session value", "value_type": "currency",
         "section": "commercial", "position": 40},
        {"code": "switch_reason", "label": "Why they would move", "value_type": "longtext",
         "section": "intel", "required_for_stage": "won", "position": 110},
    ]
    stored = h.call("PUT", "/api/v1/org/fields", h.who_a, json={"fields": zealer})
    assert stored.status_code == 200, stored.text
    assert [f["code"] for f in stored.json()] == ["practice", "languages", "avg_ticket", "switch_reason"]
    assert stored.json()[0]["options"] == ["Astrology", "Tarot", "Vastu", "Therapy"]
    # A non-enum type carries no options document, which is the other half of `chk_field_options_shape`.
    assert stored.json()[2]["options"] is None
    assert stored.json()[0]["required_for_stage"] == "qualified"

    # Re-sending one field with a new label renames it in place: the code is the key the stored values
    # live under, which is exactly why there is no patch path for it.
    again = h.call("PUT", "/api/v1/org/fields", h.who_a, json={"fields": [{**zealer[0], "label": "Practice area"}]})
    assert {f["code"]: f["label"] for f in again.json()}["practice"] == "Practice area"
    assert [f["id"] for f in again.json() if f["code"] == "practice"] == \
        [f["id"] for f in stored.json() if f["code"] == "practice"]

    # `prune_missing` disables what the payload omits, and nothing is ever deleted: values already
    # entered under a code would be orphaned with nothing left to render them.
    pruned = h.call("PUT", "/api/v1/org/fields", h.who_a, json={"fields": [zealer[0]], "prune_missing": True})
    assert len(pruned.json()) == 4, "a field definition was deleted instead of disabled"
    assert {f["code"]: f["enabled"] for f in pruned.json()} == {"practice": True, "languages": False,
                                                                "avg_ticket": False, "switch_reason": False}
    assert len(h.repo(ORG_A).fields) == 4


def test_an_enum_the_check_could_refuse_is_refused_here(h: Harness) -> None:
    """`chk_field_options_shape`: enum and multi_enum need a non-null options document."""
    missing = h.call("PUT", "/api/v1/org/fields", h.who_a,
                     json={"fields": [{"code": "availability", "label": "Availability", "value_type": "enum"}]})
    assert missing.status_code == 422, missing.text
    assert named_fields(missing) == ["fields.0.options"], missing.text
    # An empty list passes, because the CHECK passes it (`JSON_VALID('[]')`). Refusing what the schema
    # accepts would be inventing a rule the database does not have.
    empty = h.call("PUT", "/api/v1/org/fields", h.who_a,
                   json={"fields": [{"code": "availability", "label": "Availability", "value_type": "enum",
                                     "options": []}]})
    assert empty.status_code == 200, empty.text
    assert empty.json()[0]["options"] == []

    for value_type in ("stage_gate", "geolocation", "json"):
        refused = h.call("PUT", "/api/v1/org/fields", h.who_a,
                         json={"fields": [{"code": f"f_{value_type}", "label": "X", "value_type": value_type}]})
        assert refused.status_code == 422, value_type
        assert named_fields(refused) == ["fields.0.value_type"], refused.text

    duplicate = h.call("PUT", "/api/v1/org/fields", h.who_a,
                       json={"fields": [{"code": "practice", "label": "A", "value_type": "enum", "options": ["x"]},
                                         {"code": "practice", "label": "B", "value_type": "enum", "options": ["y"]}]})
    assert duplicate.status_code == 422, duplicate.text
    assert duplicate.json()["error"]["details"] == {"field": "fields"}, duplicate.text
    # A request refused before it started wrote nothing.
    assert [f["code"] for f in h.call("GET", "/api/v1/org/fields", h.who_a).json()] == ["availability"]


def test_field_shapes_are_checked_where_the_console_would_otherwise_learn_late(h: Harness) -> None:
    for code in ("Practice", "9lives", "has space", "a", "x" * 49):
        response = h.call("PUT", "/api/v1/org/fields", h.who_a,
                          json={"fields": [{"code": code, "label": "Whatever", "value_type": "text"}]})
        assert response.status_code == 422, code
        assert named_fields(response) == ["fields.0.code"], response.text
    bad_stage = h.call("PUT", "/api/v1/org/fields", h.who_a,
                       json={"fields": [{"code": "practice", "label": "P", "value_type": "enum",
                                         "options": ["Astrology"], "required_for_stage": "Qualified"}]})
    assert bad_stage.status_code == 422
    assert named_fields(bad_stage) == ["fields.0.required_for_stage"], bad_stage.text
    # The seed's own stage keys pass.
    assert h.call("PUT", "/api/v1/org/fields", h.who_a,
                  json={"fields": [{"code": "practice", "label": "P", "value_type": "enum",
                                    "options": ["Astrology"], "required_for_stage": "qualified"}]}).status_code == 200
    empty_set = h.call("PUT", "/api/v1/org/fields", h.who_a, json={"fields": []})
    assert empty_set.status_code == 422
    assert named_fields(empty_set) == ["fields"], empty_set.text


# --------------------------------------------------------------------------------------
# footprints: what is worth watching, and what we managed to read
# --------------------------------------------------------------------------------------


def test_a_rival_on_three_platforms_is_three_targets(h: Harness) -> None:
    """§6: a target is an account on a platform, not a person."""
    rows = [add_footprint(h, platform, handle) for platform, handle in
            (("instagram", "@zealer.rivals"), ("youtube", "RivalAstrology"), ("whatsapp_channel", "rivalbroadcast"))]
    assert len({r["id"] for r in rows}) == 3
    # The DDL comment says the handle is kept in the matching form: no leading `@`, no trailing slash.
    assert rows[0]["handle"] == "zealer.rivals"
    # `rstrip("/")` removes the trailing slash and nothing else: for `platform=web` the handle IS a URL,
    # so the scheme survives, and case survives too because `handle_hash` = SHA2(LOWER(TRIM(handle)) +
    # platform) is what makes matching case-insensitive. Lowercasing the column would only lose the way
    # the account spells its own name.
    assert h.call("POST", "/api/v1/footprints", h.who_a,
                  json={"platform": "web", "handle": "https://rival.example/"}).json()["handle"] == "https://rival.example"
    assert {r["target_kind"] for r in rows} == {"competitor"}
    assert len(h.call("GET", "/api/v1/footprints", h.who_a).json()) == 4

    # The tenant's own account is a target too, and labelled as one.
    own = add_footprint(h, "instagram", "kalki.official", target_kind="brand", priority=9)
    assert own["target_kind"] == "brand"
    assert h.call("GET", "/api/v1/footprints", h.who_a, params={"target_kind": "brand"}).json()[0]["id"] == own["id"]
    # The list is ordered by priority, which is the order the collector's pass consumes.
    assert [r["id"] for r in h.call("GET", "/api/v1/footprints", h.who_a).json()][0] == own["id"]
    # Four, not three: `rival.example` is a handle too, and `q` matches it like it matches the others.
    assert len(h.call("GET", "/api/v1/footprints", h.who_a, params={"q": "rival"}).json()) == 4

    # Same platform, same account, different case: `handle_hash` lowercases, so this is the one account
    # and the answer is a conflict rather than a second row.
    clash = h.call("POST", "/api/v1/footprints", h.who_a, json={"platform": "youtube", "handle": "rivalastrology"})
    assert clash.status_code == 409, clash.text
    assert clash.json()["error"]["details"]["constraint"] == "uq_target_handle"
    assert len(h.repo(ORG_A).targets) == 5


def test_the_watch_state_machine_and_the_due_time_the_check_demands(h: Harness) -> None:
    target = add_footprint(h, "telegram", "rival_channel")
    # `chk_target_due` refuses a watching row with no plan to look, so the write answers it by making
    # the target due now instead of inventing a cadence column this lane does not own.
    assert target["watch_state"] == "watching"
    assert target["next_capture_at"] > 0
    assert target["last_captured_at"] == 0
    assert target["consecutive_failures"] == 0
    scheduled = add_footprint(h, "web", "rival.example", watch_state="paused", next_capture_at=NOW + 3 * DAY)
    assert scheduled["next_capture_at"] == NOW + 3 * DAY

    paused = h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a, json={"watch_state": "paused"})
    assert paused.status_code == 200 and paused.json()["watch_state"] == "paused"
    # A paused row keeps the plan it had; nothing here rewrites the collector's schedule behind its back.
    assert paused.json()["next_capture_at"] == target["next_capture_at"]
    cleared = h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a, json={"next_capture_at": None})
    assert cleared.json()["next_capture_at"] == 0, "an unset plan must read as 0, not as the epoch"

    resumed = h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a, json={"watch_state": "watching"})
    assert resumed.json()["watch_state"] == "watching"
    assert resumed.json()["next_capture_at"] > 0, "resumed watching with no due time"

    reprioritised = h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a,
                           json={"priority": 9, "capture_tier": "t0", "display_name": "Rival broadcast"})
    assert (reprioritised.json()["priority"], reprioritised.json()["capture_tier"]) == (9, "t0")
    assert reprioritised.json()["next_capture_at"] == resumed.json()["next_capture_at"]
    assert reprioritised.json()["display_name"] == "Rival broadcast"

    # Telemetry belongs to the collector: an operator cannot write the failure history away.
    forged = h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a,
                    json={"consecutive_failures": 0, "last_status": "ok"})
    assert forged.status_code == 422, forged.text
    assert named_fields(forged) == ["consecutive_failures", "last_status"]
    assert h.repo(ORG_A).targets[target["id"]]["consecutive_failures"] == 0

    removed = h.call("DELETE", f"/api/v1/footprints/{target['id']}", h.who_a)
    assert removed.status_code == 200 and removed.json() == {"ok": True}
    assert h.call("DELETE", f"/api/v1/footprints/{target['id']}", h.who_a).status_code == 404
    assert h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a).status_code == 404
    assert h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a,
                  json={"priority": 1}).status_code == 404
    # A nonsense id and a foreign id get the same answer.
    assert h.call("DELETE", "/api/v1/footprints/not-a-target-id", h.who_a).status_code == 404


def test_a_target_may_point_at_a_lead_of_this_tenant_only(h: Harness) -> None:
    entity = new_id()
    h.repo(ORG_A).entities[entity] = {"id": entity, "org_id": ORG_A, "name": "Rival Astrologer"}
    bound = add_footprint(h, "web", "rival.example", entity_id=entity)
    assert bound["entity_id"] == entity
    foreign = h.call("POST", "/api/v1/footprints", h.who_b,
                     json={"platform": "web", "handle": "rival.example", "entity_id": entity})
    assert foreign.status_code == 404, foreign.text
    assert foreign.json()["error"]["details"]["field"] == "entity_id"
    assert foreign.json()["error"]["code"] == "not_found"
    # The same rule guards a re-point, so `fk_target_entity` never has to explain it as a handle.
    assert h.call("PATCH", f"/api/v1/footprints/{bound['id']}", h.who_a,
                  json={"entity_id": new_id()}).status_code == 404
    assert h.repo(ORG_A).targets[bound["id"]]["entity_id"] == entity


def test_metrics_return_what_exists_and_say_what_does_not(h: Harness) -> None:
    """An empty honest series beats a plausible fake."""
    add_pack(h)
    target = add_footprint(h, "instagram", "quiet_rival")
    empty = h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a, params={"days": 30})
    assert empty.status_code == 200, empty.text
    body = empty.json()
    assert body["series"] == []
    assert body["from_at"] < body["to_at"]
    assert body["platform"] == "instagram" and body["handle"] == "quiet_rival"
    # Every gap names the table or column that holds nothing, so the console renders a reason.
    assert any("footprint_metrics has no rows" in gap for gap in body["gaps"]), body["gaps"]
    assert any("osint_signals has no rows" in gap for gap in body["gaps"]), body["gaps"]
    assert any("last_captured_at is null" in gap for gap in body["gaps"]), body["gaps"]

    repo = h.repo(ORG_A)
    repo.targets[target["id"]]["last_captured_at"] = NOW - 3600
    repo.metrics.extend([
        {"target_id": target["id"], "metric": "followers", "value": 1200.0, "text": None, "unit": "count",
         "at": NOW - 2 * DAY, "source_tier": "platform_primary", "confidence": 85},
        {"target_id": target["id"], "metric": "followers", "value": 1310.0, "text": None, "unit": "count",
         "at": NOW - DAY, "source_tier": "cross_match", "confidence": 60},
        # A point outside the window must not appear, and must not be flattened into the nearest one.
        {"target_id": target["id"], "metric": "followers", "value": 900.0, "text": None, "unit": "count",
         "at": NOW - 400 * DAY, "source_tier": "platform_primary", "confidence": 80},
        {"target_id": target["id"], "metric": "top_listing_price", "value": None, "text": "Rs 1,100 / 45 min",
         "unit": "text", "at": NOW - DAY, "source_tier": "inferred", "confidence": 40},
        {"target_id": "another-target", "metric": "followers", "value": 9e9, "text": None, "unit": "count",
         "at": NOW - DAY, "source_tier": "platform_primary", "confidence": 99},
    ])
    repo.signal_days_by_target[target["id"]] = [{"at": NOW - DAY, "hits": 3}, {"at": NOW - 2 * DAY, "hits": 5}]
    repo.signal_days_by_target["another-target"] = [{"at": NOW - DAY, "hits": 99}]

    filled = h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a, params={"days": 30}).json()
    by_metric = {s["metric"]: s for s in filled["series"]}
    assert set(by_metric) == {"followers", "top_listing_price", "signals_collected"}
    assert by_metric["followers"]["source"] == "footprint_metrics"
    assert by_metric["followers"]["unit"] == "count"
    assert [p["value"] for p in by_metric["followers"]["points"]] == [1200.0, 1310.0]
    assert [p["at"] for p in by_metric["followers"]["points"]] == sorted(
        p["at"] for p in by_metric["followers"]["points"])
    assert [p["source_tier"] for p in by_metric["followers"]["points"]] == ["platform_primary", "cross_match"]
    assert [p["confidence"] for p in by_metric["followers"]["points"]] == [85, 60]
    assert by_metric["top_listing_price"]["points"][0]["value"] is None
    assert by_metric["top_listing_price"]["points"][0]["text"] == "Rs 1,100 / 45 min"
    # The two provenances are labelled apart instead of blended into one plausible line.
    assert by_metric["signals_collected"]["source"] == "osint_signals"
    assert [p["value"] for p in by_metric["signals_collected"]["points"]] == [5.0, 3.0]
    assert filled["last_captured_at"] == NOW - 3600
    assert filled["gaps"] == [], filled["gaps"]

    narrowed = h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a, params={"days": 3}).json()
    assert narrowed["from_at"] >= NOW - 4 * DAY
    assert all(p["at"] >= narrowed["from_at"] for s in narrowed["series"] for p in s["points"])
    assert 900.0 not in [p["value"] for s in narrowed["series"] for p in s["points"]]
    assert 9e9 not in [p["value"] for s in narrowed["series"] for p in s["points"]]
    assert h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a,
                  params={"days": 0}).status_code == 422
    assert h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a,
                  params={"days": 400}).status_code == 422


def test_metrics_report_a_stalled_target_instead_of_a_missing_one(h: Harness) -> None:
    target = add_footprint(h, "app_store", "rival_app")
    stalled = h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a, json={"watch_state": "blocked"})
    assert stalled.json()["watch_state"] == "blocked"
    body = h.call("GET", f"/api/v1/footprints/{target['id']}/metrics", h.who_a).json()
    assert body["watch_state"] == "blocked"
    assert body["series"] == []
    assert any("watch_state is blocked" in gap for gap in body["gaps"]), body["gaps"]
    assert any("footprint_metrics" in gap for gap in body["gaps"]), body["gaps"]


def test_the_audit_trail_records_every_configuration_write(h: Harness) -> None:
    pack = add_pack(h)
    playbook = add_playbook(h, "news", "funding_event")
    target = add_footprint(h, "web", "rival.example")
    h.call("PUT", "/api/v1/org/fields", h.who_a, json={"fields": [{"code": "practice", "label": "Practice",
                                                                  "value_type": "enum", "options": []}]})
    h.call("POST", "/api/v1/org/playbooks/reconcile", h.who_a)
    h.call("PATCH", f"/api/v1/footprints/{target['id']}", h.who_a, json={"watch_state": "paused"})
    h.call("DELETE", f"/api/v1/footprints/{target['id']}", h.who_a)
    actions = [entry.action for entry in h.sink.entries]
    assert actions == ["industry.pack_add", "industry.playbook_add", "industry.footprint_add",
                       "industry.fields_put", "industry.playbooks_reconcile", "industry.footprint_edit",
                       "industry.footprint_remove"], actions
    assert all(entry.org8 == derive_org8(ORG_A) for entry in h.sink.entries)
    assert all(entry.actor_user_id == USER_A for entry in h.sink.entries)
    assert h.sink.entries[0].target == pack["id"]
    assert h.sink.entries[1].target == playbook["id"]
    # Nothing in this lane sends, publishes, spends or provisions: the vocabulary stops at declaration.
    assert not [a for a in actions if any(word in a for word in ("send", "publish", "spend", "provision"))]


# --------------------------------------------------------------------------------------
# the store, against recorded SQL
# --------------------------------------------------------------------------------------


class StubDb:
    """A `Db` that answers by table and remembers every statement.

    These proofs are about which SQL the store emits and how a schema refusal becomes an answer, so the
    rows are canned and the statement log is the assertion.
    """

    def __init__(self, *, rows: dict[str, Any] | None = None, fail: tuple[str, int] | None = None) -> None:
        self.rows = rows or {}
        self.fail = fail
        self.statements: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return _as_rows(await self._run(sql, params))

    async def fetch_one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        rows = _as_rows(await self._run(sql, params))
        return rows[0] if rows else None

    async def execute(self, sql: str, params: Any = ()) -> int:
        await self._run(sql, params)
        return 1

    async def insert(self, sql: str, params: Any = ()) -> int:
        await self._run(sql, params)
        return 1

    async def _run(self, sql: str, params: Any) -> Any:
        self.statements.append((re.sub(r"\s+", " ", sql).strip(), tuple(params)))
        if self.fail and self.fail[0] in sql:
            # The driver shape: the errno is `args[0]`, and the message is the one that must not reach
            # a client (constraint text, and on other errnos a host and a port).
            raise RuntimeError(self.fail[1], "constraint refused")
        if "COUNT(*) AS n" in sql:
            # An aggregate is not a table row, so `rows` cannot answer it and a canned row without `n`
            # made `list_packs` raise KeyError inside the store. Counted from the canned rows rather than
            # hard-coded, so a stub with no playbooks reports `playbook_count: 0` the way the real one does.
            canned = self.rows.get(_table_of(sql))
            rows = (canned if isinstance(canned, list) else [canned]) if canned else []
            return [{"pack_id": r.get("pack_id"), "n": len(rows)} for r in rows] or [{"n": 0}]
        return self.rows.get(_table_of(sql), [])

    def tables_named(self) -> set[str]:
        return {_table_of(sql) for sql, _ in self.statements}


def _table_of(sql: str) -> str:
    match = re.search(r"\b(?:from|into|update)\s+([a-z_]+)", sql, re.I)
    return match.group(1).lower() if match else ""


def _as_rows(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _ddl_row(table: str, **over: Any) -> dict[str, Any]:
    """A row in the DDL's own column names — what the driver would hand back."""
    base: dict[str, dict[str, Any]] = {
        "industry_packs": {"id": new_id(), "code": "d2c_grocery", "label": "Grocery", "family": "d2c_retail",
                           "icp_json": None, "weights_json": None, "lexicon_json": None, "is_default": 1,
                           "enabled": 1, "notes": None, "created_at": None, "updated_at": None},
        "signal_playbooks": {"id": new_id(), "pack_id": new_id(), "platform": "web", "signal_kind": "price_change",
                             "selector_text": None, "params_json": None, "tier_policy": "auto", "enabled": 1,
                             "rule_id": None, "weight": 10, "poll_interval_minutes": 240, "daily_entity_cap": 200,
                             "yield_7d": 0, "last_yield_at": None, "review_state": "active",
                             "created_at": None, "updated_at": None},
    }
    return {**base[table], **over}


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def test_industry_statements_are_all_org_predicated_and_touch_only_tenant_tables() -> None:
    db = StubDb(rows={"industry_packs": _ddl_row("industry_packs"), "signal_playbooks": _ddl_row("signal_playbooks")})
    store = TenantStore(db, ORG_A, derive_org8(ORG_A))  # type: ignore[arg-type]
    pack_id, playbook_id, rule_id, field_id, target_id = (new_id(), new_id(), new_id(), new_id(), new_id())
    for call in (
            store.list_packs(), store.get_pack("d2c_grocery"),
            store.insert_pack({"id": pack_id, "code": "d2c_grocery", "label": "Grocery", "family": "d2c_retail",
                               "weights": {"price_change": 18}}),
            store.update_pack(pack_id, {"label": "Renamed", "weights": {"price_change": 20}}),
            store.list_playbooks(pack_id), store.get_playbook(playbook_id),
            store.insert_playbook({"id": playbook_id, "pack_id": pack_id, "platform": "web",
                                   "signal_kind": "price_change", "params": {"window_days": 30}}),
            store.update_playbook(playbook_id, {"daily_entity_cap": 30}),
            store.set_playbook_rule(playbook_id, rule_id),
            store.list_rules(),
            store.insert_rule({"id": rule_id, "name": "pb|web|price_change|deadbeef", "platform": "web",
                               "signal_kind": "price_change", "criteria": {"weight": 18}}),
            store.update_rule(rule_id, {"enabled": False, "criteria": {"weight": 20}}),
            store.list_field_defs(), store.get_field_def("practice"),
            store.insert_field_def({"id": field_id, "code": "practice", "label": "Practice",
                                    "value_type": "enum", "options": ["Astrology"]}),
            store.update_field_def(field_id, {"label": "Practice area", "options": ["Astrology", "Tarot"]}),
            store.list_footprints({"platform": "web", "q": "rival", "limit": 50, "offset": 0}),
            store.get_footprint(target_id),
            store.insert_footprint({"id": target_id, "platform": "web", "handle": "rival.example"}),
            store.update_footprint(target_id, {"watch_state": "paused"}), store.delete_footprint(target_id),
            store.metric_points(target_id, 1_700_000_000), store.signal_days(target_id, 1_700_000_000),
    ):
        run(call)

    assert db.statements
    reads = [s for s, _ in db.statements if re.match(r"(?i)^\s*(select|update|delete)", s)]
    assert len(reads) > 10
    assert all("org_id = %s" in s for s in reads), [s for s in reads if "org_id = %s" not in s]
    inserts = [s for s, _ in db.statements if s.lower().startswith("insert")]
    assert len(inserts) == 5, inserts
    assert all(re.match(r"(?i)^insert into \w+ \(id, org_id,", s) for s in inserts), inserts
    # The driver must not decide how a dict or a flag becomes a SQL literal: JSON goes out as text and
    # a tinyint as 0/1.
    for sql, params in db.statements:
        assert not [p for p in params if isinstance(p, (dict, list, bool))], (sql, params)
    # Nothing here reaches the control schema: a tenant handle has no business naming it, and the
    # `kt_<org8>` grant would refuse the statement anyway.
    assert not [s for s, _ in db.statements if "kalki_control." in s]
    assert not [s for s, _ in db.statements if "handle_hash" in s or "default_slot" in s], \
        "a generated column was written"
    assert db.tables_named() <= {"industry_packs", "signal_playbooks", "signal_rules", "entity_field_defs",
                                 "footprint_targets", "footprint_metrics", "osint_signals"}, db.tables_named()
    # `osint_signals` is named once, as a read for the metrics series, and never as a write.
    signal_reads = [s for s, _ in db.statements if "osint_signals" in s]
    assert signal_reads and all(s.lower().startswith("select") for s in signal_reads), signal_reads
    writes = [s for s, _ in db.statements if re.match(r"(?i)^\s*(insert|update|delete)", s)]
    assert not [s for s in writes if "osint_signals" in s], writes
    # A playbook read is two statements merged in Python, and neither one is a signal read.
    db.statements.clear()
    run(store.get_playbook(playbook_id))
    assert db.tables_named() == {"signal_playbooks", "industry_packs"}, db.tables_named()


def test_the_org_id_never_comes_from_the_row_being_written() -> None:
    """`TenantStore` binds its own `org_id`, so a smuggled one in a row dict cannot land anywhere."""
    db = StubDb(rows={"industry_packs": _ddl_row("industry_packs")})
    store = TenantStore(db, ORG_A, derive_org8(ORG_A))  # type: ignore[arg-type]
    run(store.insert_pack({"id": new_id(), "org_id": ORG_B, "code": "d2c_grocery", "label": "Grocery",
                           "family": "d2c_retail", "notes": None}))
    run(store.insert_footprint({"id": new_id(), "org_id": ORG_B, "platform": "web", "handle": "rival"}))
    run(store.update_footprint("t" * 20, {"watch_state": "paused"}))
    run(store.list_footprints({"platform": "web"}))
    assert db.statements
    for sql, params in db.statements:
        assert ORG_B not in params, sql
        assert ORG_A in params, sql


def test_a_schema_refusal_becomes_a_named_4xx_and_an_outage_does_not() -> None:
    """`_ddl_refusal` is the backstop for what a validated body cannot predict.

    The errnos are the ones the server actually raises: 4025/3819 for a CHECK, 1062 for a unique key,
    1452 for a foreign key, 1366/1406 for a value the column cannot hold.
    """
    pack_id = new_id()
    cases: list[tuple[Callable[[TenantStore], Any], str, int, int, str, str]] = [
        (lambda s: s.insert_footprint({"id": new_id(), "platform": "web", "handle": "x"}),
         "INSERT INTO footprint_targets", 4025, 422, "handle", "uq_target_handle"),
        (lambda s: s.insert_footprint({"id": new_id(), "platform": "web", "handle": "x"}),
         "INSERT INTO footprint_targets", 3819, 422, "handle", "uq_target_handle"),
        (lambda s: s.insert_pack({"id": pack_id, "code": "c_1", "label": "Label", "family": "other"}),
         "INSERT INTO industry_packs", 1062, 409, "code", "uq_pack_code"),
        (lambda s: s.insert_playbook({"id": new_id(), "pack_id": pack_id, "platform": "web",
                                      "signal_kind": "price_change"}),
         "INSERT INTO signal_playbooks", 1452, 422, "pack_code", "uq_playbook"),
        (lambda s: s.insert_field_def({"id": new_id(), "code": "practice", "label": "Practice",
                                       "value_type": "enum", "options": ["x"]}),
         "INSERT INTO entity_field_defs", 1366, 422, "options", "chk_field_options_shape"),
        (lambda s: s.update_pack(pack_id, {"label": "Renamed"}),
         "UPDATE industry_packs", 1406, 422, "is_default", "uq_pack_default"),
        (lambda s: s.insert_rule({"id": new_id(), "name": "pb|web|price_change|deadbeef", "platform": "web",
                                  "signal_kind": "price_change"}),
         "INSERT INTO signal_rules", 1062, 409, "name", "uq_rule_name"),
    ]
    for call, fragment, errno, status, field, constraint in cases:
        store = TenantStore(StubDb(fail=(fragment, errno)), ORG_A, derive_org8(ORG_A))  # type: ignore[arg-type]
        with pytest.raises(ApiError) as refusal:
            run(call(store))
        assert refusal.value.status == status, (errno, fragment, refusal.value.status)
        assert refusal.value.code == (ErrorCode.CONFLICT if status == 409 else ErrorCode.INVALID_BODY)
        assert refusal.value.details["field"] == field, refusal.value.details
        assert constraint in refusal.value.details["constraint"], refusal.value.details
        assert refusal.value.message.startswith(field), refusal.value.message

    # An error this lane does not understand stays an error. 500 is the honest answer for a pool that
    # died, and dressing it up as a validation failure would send an operator to fix a field that was
    # never wrong.
    for errno in (2013, 2003, 1205, 0):
        store = TenantStore(StubDb(fail=("INSERT INTO footprint_targets", errno)), ORG_A,  # type: ignore[arg-type]
                            derive_org8(ORG_A))
        with pytest.raises(RuntimeError) as outage:
            run(store.insert_footprint({"id": new_id(), "platform": "web", "handle": "x"}))
        assert outage.value.args[0] == errno


def test_rows_leave_the_store_as_the_wire_says() -> None:
    """DATETIME in, epoch seconds out; JSON text in, python out; tinyint as bool."""
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc).replace(tzinfo=None)
    epoch = calendar.timegm(created.timetuple())
    pack_row = _ddl_row("industry_packs", created_at=created,
                        icp_json='{"geography":"IN","practitioner_types":["astrologer"]}',
                        lexicon_json='{"include":["kundli"]}',
                        weights_json='{"price_change":18,"hiring_signal":"a lot","festival":3.0,"weird":null}')
    db = StubDb(rows={"industry_packs": pack_row})
    pack = run(TenantStore(db, ORG_A, derive_org8(ORG_A)).get_pack("d2c_grocery"))  # type: ignore[arg-type]
    assert pack["created_at"] == epoch
    assert pack["updated_at"] == 0, "an absent timestamp is 0 on the wire, never None"
    assert pack["icp"]["geography"] == "IN"
    # A weight the scoring gate cannot read is dropped rather than breaking the whole pack, so the rest
    # of the vocabulary still renders.
    assert pack["weights"] == {"price_change": 18, "festival": 3}
    assert pack["is_default"] is True and pack["enabled"] is True
    assert pack["playbook_count"] == 0
    assert PackOut.model_validate(pack).code == "d2c_grocery"

    target_row = {"id": new_id(), "platform": "whatsapp_channel", "handle": "rival_broadcast",
                  "entity_id": None, "profile_url": None, "display_name": None, "target_kind": "competitor",
                  "capture_tier": "t1", "watch_state": "watching", "priority": 5, "last_status": "blocked_429",
                  "last_error_code": "rate_limited", "last_captured_at": created, "next_capture_at": None,
                  "consecutive_failures": 3, "created_at": created.isoformat(sep=" "), "updated_at": 1_700_000_000}
    shaped = FootprintOut.model_validate(run(
        TenantStore(StubDb(rows={"footprint_targets": target_row}), ORG_A,  # type: ignore[arg-type]
                    derive_org8(ORG_A)).get_footprint(target_row["id"])))
    assert shaped.platform == "whatsapp_channel"
    assert shaped.last_captured_at == epoch
    assert shaped.next_capture_at == 0, "an unset plan must not read as the epoch"
    assert shaped.created_at == epoch
    assert shaped.updated_at == 1_700_000_000
    assert shaped.consecutive_failures == 3
    assert shaped.last_error_code == "rate_limited"
    assert shaped.entity_id is None

    # A `DATE()` bucket is a `datetime.date`, not a datetime, and would otherwise report as 0.
    day = datetime(2026, 1, 3).date()
    series = run(TenantStore(StubDb(rows={"osint_signals": [{"day_bucket": day, "hits": 7}]}), ORG_A,  # type: ignore[arg-type]
                             derive_org8(ORG_A)).signal_days("t" * 20, 1_700_000_000))
    assert series == [{"at": calendar.timegm(datetime(2026, 1, 3).timetuple()), "hits": 7}]
    assert series[0]["at"] > 0
