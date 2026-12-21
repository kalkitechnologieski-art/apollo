"""Proofs for the white-label WhatsApp connector lane (`/connect` + `services/connect_zernio.py`).

Two layers. The adapter half runs against a scripted HTTP double, so the exact requests (hosted
signup, branded page, bearer header, externalId = org id) are asserted as data. The router half calls
the GET callback with a fake service container: the trust boundary there is not the query string —
the callback must re-read the provider's account list and refuse an account that is not in this
org's profile.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import ConfigError, Settings
from app.core.errors import ApiError
from app.core.security import hmac_hex
from app.routers.connect import _connector_start, connect_callback_browser
from app.services.connect_zernio import (ConnectAdapter, adapter_from_settings, phone_e164)

ORG = "aaaaaaaa-0000-4000-8000-00000000000a"
ORG8 = "aaaaaaaa"
USER = "11111111-0000-4000-8000-000000000a01"
ORIGIN = "https://app.kalki.test"
STATE = "ab" * 32


# --------------------------------------------------------------------------------------
# doubles
# --------------------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status_code = status
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class FakeHttp:
    """Scripted HTTP client: pops one `(status, payload)` per request and records the request."""

    def __init__(self, script: list[tuple[int, Any]], calls: list[dict[str, Any]]) -> None:
        self._script = script
        self._calls = calls

    async def request(self, method: str, url: str, *, headers: dict[str, str] | None = None,
                      params: dict[str, Any] | None = None, json: Any = None,
                      timeout: float | None = None) -> FakeResponse:
        self._calls.append({"method": method, "url": url, "headers": headers or {}, "params": params,
                            "json": json})
        status, payload = self._script.pop(0)
        return FakeResponse(status, payload)

    async def __aenter__(self) -> "FakeHttp":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


def adapter_with(script: list[tuple[int, Any]], calls: list[dict[str, Any]]) -> ConnectAdapter:
    return ConnectAdapter(api_key="sk_test_key", base_url="https://api.example.test/v2",
                          client_factory=lambda: FakeHttp(script, calls))


# --------------------------------------------------------------------------------------
# the adapter
# --------------------------------------------------------------------------------------


async def test_ensure_profile_reuses_the_profile_bound_to_the_org_id() -> None:
    calls: list[dict[str, Any]] = []
    script = [(200, {"data": [{"id": "other", "externalId": "someone-else"}, {"id": "p1", "externalId": ORG}]})]
    assert await adapter_with(script, calls).ensure_profile(external_id=ORG, name="Zealer") == "p1"
    assert len(calls) == 1 and calls[0]["method"] == "GET" and calls[0]["params"] == {"externalId": ORG}
    assert not script


async def test_ensure_profile_creates_once_when_missing() -> None:
    calls: list[dict[str, Any]] = []
    script = [(200, {"data": []}), (201, {"id": "p2", "name": "Zealer"})]
    assert await adapter_with(script, calls).ensure_profile(external_id=ORG, name="Zealer") == "p2"
    assert [c["method"] for c in calls] == ["GET", "POST"]
    assert calls[1]["json"] == {"name": "Zealer", "externalId": ORG}
    assert not script


async def test_ensure_profile_recovers_from_a_conflict_with_the_existing_id() -> None:
    calls: list[dict[str, Any]] = []
    conflict = {"error": {"code": "profile_external_id_conflict",
                          "details": {"existingProfileId": "p3"}}}
    script = [(200, {"data": []}), (409, conflict), (200, {"data": []})]
    assert await adapter_with(script, calls).ensure_profile(external_id=ORG, name="Zealer") == "p3"
    assert not script


async def test_start_whatsapp_asks_for_a_branded_hosted_signup() -> None:
    calls: list[dict[str, Any]] = []
    script = [(201, {"id": "c1", "status": "awaiting_authorization",
                     "authUrl": "https://zernio.com/connect/hosted?t=1"})]
    out = await adapter_with(script, calls).start_whatsapp(
        profile_id="p1", redirect_url="https://app.kalki.test/api/v1/connect/callback?state=x",
        brand_name="Zealer OS", primary_color="#C0FFEE")
    assert out["auth_url"].startswith("https://zernio.com/connect/")
    assert out["connection_id"] == "c1"
    req = calls[0]
    assert req["method"] == "POST" and req["url"] == "https://api.example.test/v2/connections"
    assert req["headers"]["Authorization"] == "Bearer sk_test_key"
    assert req["json"] == {
        "platform": "whatsapp", "profileId": "p1",
        "redirectUrl": "https://app.kalki.test/api/v1/connect/callback?state=x",
        "signup": "hosted", "brandName": "Zealer OS", "primaryColor": "#C0FFEE", "language": "en",
    }


@pytest.mark.parametrize("status,payload,expected", [
    (401, {"error": {"code": "invalid_credentials"}}, 502),
    (402, {"error": {"code": "payment_required"}}, 503),
    (500, None, 502),
])
async def test_provider_refusals_are_neutral(status: int, payload: Any, expected: int) -> None:
    calls: list[dict[str, Any]] = []
    with pytest.raises(ApiError) as caught:
        await adapter_with([(status, payload)], calls).start_whatsapp(
            profile_id="p1", redirect_url="https://app.kalki.test/cb", brand_name="Zealer",
            primary_color="#C0FFEE")
    assert caught.value.status == expected
    assert "zernio" not in caught.value.message.lower()


async def test_start_refuses_a_link_that_is_not_https() -> None:
    calls: list[dict[str, Any]] = []
    with pytest.raises(ApiError):
        await adapter_with([(201, {"id": "c1", "authUrl": "http://plain.example/x"})], calls).start_whatsapp(
            profile_id="p1", redirect_url="https://app.kalki.test/cb", brand_name="Zealer",
            primary_color="#C0FFEE")


async def test_profile_accounts_returns_the_provider_rows() -> None:
    calls: list[dict[str, Any]] = []
    rows = [{"id": "a1", "platform": "whatsapp", "username": "+91 62610 31710"}]
    got = await adapter_with([(200, {"data": rows})], calls).profile_accounts("p1")
    assert [r["id"] for r in got] == ["a1"]
    assert calls[0]["params"] == {"profileId": "p1"}


def test_phone_e164_atomises_the_display_number() -> None:
    assert phone_e164("+91 62610 31710") == "916261031710"
    assert phone_e164("kalki Intelligence") == ""
    assert phone_e164("+0123") == ""


def test_adapter_is_off_when_the_key_is_blank() -> None:
    assert adapter_from_settings(Settings.for_tests()) is None
    built = adapter_from_settings(Settings.for_tests(KALKI_ZERNIO_API_KEY="sk_test"))
    assert built is not None and built.configured


def test_settings_refuse_a_non_https_connector_base() -> None:
    with pytest.raises(ConfigError) as caught:
        Settings.for_tests(KALKI_ZERNIO_API_BASE="http://plain.example/v2")
    assert "KALKI_ZERNIO_API_BASE" in caught.value.names
    ok = Settings.for_tests(KALKI_ZERNIO_API_BASE="https://api.example.test/v2/")
    assert ok.zernio_api_base == "https://api.example.test/v2"


# --------------------------------------------------------------------------------------
# the start half
# --------------------------------------------------------------------------------------


class BrandControl:
    async def get_org(self, org_id: str) -> dict[str, Any]:
        return {"id": org_id, "name": "Zealer Retail"}

    async def get_brand(self, org8: str) -> dict[str, Any]:
        return {"product_name": "Zealer OS", "accent_hex": "#C0FFEE"}


class RecordingAdapter:
    def __init__(self) -> None:
        self.profiles: list[dict[str, Any]] = []
        self.starts: list[dict[str, Any]] = []

    async def ensure_profile(self, *, external_id: str, name: str) -> str:
        self.profiles.append({"external_id": external_id, "name": name})
        return "pid_1"

    async def start_whatsapp(self, *, profile_id: str, redirect_url: str, brand_name: str,
                             primary_color: str) -> dict[str, str]:
        self.starts.append({"profile_id": profile_id, "redirect_url": redirect_url,
                            "brand_name": brand_name, "primary_color": primary_color})
        return {"auth_url": "https://zernio.com/connect/hosted?t=1"}


async def test_start_uses_the_tenants_own_branding_and_rides_state_on_the_redirect() -> None:
    adapter = RecordingAdapter()
    svc = SimpleNamespace(control=BrandControl())
    url = await _connector_start(svc, adapter, state=STATE, origin=ORIGIN, org_id=ORG, org8=ORG8)  # type: ignore[arg-type]
    assert url.startswith("https://zernio.com/connect/")
    assert adapter.profiles == [{"external_id": ORG, "name": "Zealer OS"}]
    start = adapter.starts[0]
    assert start["brand_name"] == "Zealer OS" and start["primary_color"] == "#C0FFEE"
    assert start["redirect_url"] == f"{ORIGIN}/api/v1/connect/callback?state={STATE}"


# --------------------------------------------------------------------------------------
# the browser callback
# --------------------------------------------------------------------------------------


class FakeVault:
    def __init__(self) -> None:
        self.sealed: list[dict[str, Any]] = []

    def seal_credential(self, *, org8: str, credential_id: str, kind: str, label: str,
                        secret: str) -> dict[str, str]:
        self.sealed.append({"org8": org8, "credential_id": credential_id, "kind": kind,
                            "label": label, "secret": secret})
        return {"v": "1", "iv": "x", "data": "y", "tag": "z", "aad": "a"}


class TenantDb:
    def __init__(self) -> None:
        self.writes: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, params: tuple[Any, ...]) -> int:
        self.writes.append((sql, tuple(params)))
        return 1

    async def fetch(self, sql: str, params: Any) -> list[dict[str, Any]]:
        return []

    async def fetch_one(self, sql: str, params: Any) -> dict[str, Any] | None:
        return None


class FakeRepo:
    def __init__(self) -> None:
        self.org_id = ORG
        self.org8 = ORG8
        self.db = TenantDb()


class _Tx:
    def __init__(self, db: "FlowDb") -> None:
        self.db = db

    async def __aenter__(self) -> "FlowDb":
        return self.db

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class FlowDb:
    """Just enough of ControlRepo: the flow row, the credential list, the seal write."""

    def __init__(self, flow: dict[str, Any]) -> None:
        self.flow = flow
        self.credentials: list[dict[str, Any]] = []
        self.added: list[dict[str, Any]] = []

    def tx(self) -> _Tx:
        return _Tx(self)

    async def fetch_one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        if "FROM connect_flows WHERE state_token" in sql:
            return dict(self.flow) if self.flow["state_token"] == params[0] else None
        return None

    async def fetch(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        return []

    async def execute(self, sql: str, params: tuple[Any, ...]) -> int:
        if "SET state = 'bound'" in sql:
            self.flow.update(state="bound", credential_id=params[0], bound_label=params[1],
                             bound_ref=params[2], nonce_hash=params[3], consumed_at=params[4])
        elif "SET state = 'failed'" in sql:
            self.flow.update(state="failed", failure_code=params[0], consumed_at=params[1])
        elif sql.startswith("UPDATE connect_flows SET state = %s"):
            self.flow["state"] = params[0]
        return 1

    async def get_org(self, org_id: str) -> dict[str, Any] | None:
        return {"id": org_id, "name": "Zealer Retail"}

    async def get_brand(self, org8: str) -> dict[str, Any]:
        return {"product_name": "Zealer OS", "accent_hex": "#C0FFEE"}

    async def list_credentials(self, org8: str) -> list[dict[str, Any]]:
        return [c for c in self.credentials if c.get("org8") == org8]

    async def add_credential(self, row: dict[str, Any]) -> dict[str, Any]:
        stored = {"id": row["id"], "org8": row["org8"], "kind": row["kind"], "label": row["label"],
                  "provider": row["provider"], "version": row["version"], "sealed": row["sealed"]}
        self.credentials.append(stored)
        self.added.append(stored)
        return stored


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    async def record(self, request: Any, *, action: str, outcome: str = "ok", target: str = "",
                     actor: str | None = None, org8: str | None = None,
                     meta: dict[str, Any] | None = None) -> None:
        self.entries.append({"action": action, "outcome": outcome, "target": target,
                             "meta": dict(meta or {})})


class FakeTenants:
    def __init__(self) -> None:
        self.repos: list[FakeRepo] = []

    async def repo(self, org_id: str, org8: str) -> FakeRepo:
        opened = FakeRepo()
        self.repos.append(opened)
        return opened


class CallbackAdapter:
    def __init__(self, accounts: list[dict[str, Any]]) -> None:
        self.accounts = accounts

    async def ensure_profile(self, *, external_id: str, name: str) -> str:
        return "pid_1"

    async def profile_accounts(self, profile_id: str) -> list[dict[str, Any]]:
        return self.accounts


class FakeRequest:
    def __init__(self, svc: Any, params: dict[str, str]) -> None:
        self.query_params = params
        self.headers: dict[str, str] = {}
        self.client = None
        self.state = SimpleNamespace()
        self.app = SimpleNamespace(state=SimpleNamespace(svc=svc))


def make_env(monkeypatch: pytest.MonkeyPatch, *, accounts: list[dict[str, Any]]) -> tuple[Any, FlowDb, FakeVault, FakeAudit]:
    settings = Settings.for_tests(KALKI_ZERNIO_API_KEY="sk_test")
    now = int(time.time())
    flow = {"id": "f1", "org_id": ORG, "initiated_by": USER, "capability": "whatsapp_messaging",
            "provider": "default", "state": "redirected", "state_token": STATE,
            "nonce_hash": hmac_hex(settings.capability_secret, f"flow|v1|{STATE}"),
            "redirect_after": "/app/connect", "bound_label": None, "bound_ref": None, "credential_id": None,
            "failure_code": None, "expires_at": now + 600, "consumed_at": None, "created_at": now}
    control = FlowDb(flow)
    vault = FakeVault()
    audit = FakeAudit()
    svc = SimpleNamespace(settings=settings, control=control, vault=vault, audit=audit,
                          tenants=FakeTenants(), org8_for=lambda _org: ORG8, extras={})
    monkeypatch.setattr("app.routers.connect.services_of", lambda _req: svc)
    monkeypatch.setattr("app.routers.connect._connector", lambda _svc: CallbackAdapter(accounts))
    return svc, control, vault, audit


async def test_callback_binds_only_after_the_provider_confirms_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = [{"id": "a1", "platform": "whatsapp", "username": "+91 62610 31710",
                 "displayName": "kalki Intelligence"}]
    svc, control, vault, audit = make_env(monkeypatch, accounts=accounts)
    request = FakeRequest(svc, {"state": STATE, "connected": "whatsapp", "accountId": "a1",
                                "username": "kalki Intelligence", "profileId": "pid_1"})
    response = await connect_callback_browser(request)  # type: ignore[arg-type]
    assert response.status_code == 303
    assert "connect=connected" in response.headers["location"]
    assert control.flow["state"] == "bound" and control.flow["credential_id"]
    payload = json.loads(vault.sealed[0]["secret"])
    assert payload["account_id"] == "a1" and payload["profile_id"] == "pid_1"
    writes = svc.tenants.repos[0].db.writes
    assert len(writes) == 1 and "wa_bindings" in writes[0][0]
    params = writes[0][1]
    assert params[2] == "embedded_signup" and params[3] == "a1" and params[5] == "916261031710"
    assert params[7] == control.flow["credential_id"]
    assert audit.entries and audit.entries[-1]["action"] == "connect.callback"
    assert audit.entries[-1]["outcome"] == "ok"


async def test_callback_refuses_an_account_the_profiles_list_does_not_contain(
        monkeypatch: pytest.MonkeyPatch) -> None:
    svc, control, vault, _audit = make_env(monkeypatch, accounts=[])
    request = FakeRequest(svc, {"state": STATE, "connected": "whatsapp", "accountId": "a1"})
    response = await connect_callback_browser(request)  # type: ignore[arg-type]
    assert response.status_code == 303
    assert "connect=failed" in response.headers["location"]
    assert control.flow["state"] == "failed"
    assert not vault.sealed and not control.added


async def test_callback_records_a_provider_error_as_a_failed_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    svc, control, vault, _audit = make_env(monkeypatch, accounts=[])
    request = FakeRequest(svc, {"state": STATE, "error": "oauth_denied", "platform": "whatsapp"})
    response = await connect_callback_browser(request)  # type: ignore[arg-type]
    assert response.status_code == 303
    assert "reason=oauth_denied" in response.headers["location"]
    assert control.flow["state"] == "failed" and not vault.sealed


async def test_callback_does_not_recognise_a_forged_state(monkeypatch: pytest.MonkeyPatch) -> None:
    svc, _control, _vault, _audit = make_env(monkeypatch, accounts=[])
    with pytest.raises(ApiError) as caught:
        await connect_callback_browser(FakeRequest(svc, {"state": "cd" * 32, "connected": "whatsapp",
                                                         "accountId": "a1"}))  # type: ignore[arg-type]
    assert caught.value.status == 404
