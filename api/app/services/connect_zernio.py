"""White-label WhatsApp connector adapter — the one module that speaks the vendor's API.

CONTRACT §8.3 permits the vendor's name in exactly three places: this adapter module, the
`KALKI_ZERNIO_*` environment variables that select it, and CONTRACT.md. Nothing here is echoed to a
tenant: every refusal is a fixed sentence with a neutral code, the API key exists only in the
`Authorization` header, and no log line carries it.

Model (docs.zernio.com/multi-tenant, read 21 Dec 2026):
  * one workspace, one platform API key, **one profile per customer** addressed by `externalId` = our
    org id — so a retried signup cannot mint a second profile, and a webhook always names its tenant;
  * the one-click onboarding URL is `POST /v2/connections` with `signup: "hosted"`: a hosted page
    that opens Meta's Embedded Signup popup, connects exactly the number picked there and returns to
    `redirectUrl` with `connected`, `profileId`, `accountId`, `username`, `request_id`, `stage`;
  * that page is skinned with the tenant's own `brandName` + `primaryColor` — that is the white label;
  * our own `state` query parameter rides through on `redirectUrl` untouched ("your own params are
    kept"), which is how the callback finds its `connect_flows` row without storing anything new.

Connecting is an authorisation. Nothing in this module sends a message, publishes or spends.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.core.errors import ApiError, ErrorCode

log = logging.getLogger("kalki.connect.official")

DEFAULT_BASE = "https://api.zernio.com/v2"
TIMEOUT_S = 10.0
WHATSAPP_PLATFORM = "whatsapp"
DEFAULT_ACCENT = "#C9A227"
_HEX7 = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _default_client() -> Any:
    import httpx  # noqa: PLC0415

    return httpx.AsyncClient(limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                             follow_redirects=False)


def _rows(payload: Any) -> list[dict[str, Any]]:
    """The v2 envelope is `{data: [...]}`; v1 answers `{profiles|accounts: [...]}`. Accept both."""
    if isinstance(payload, dict):
        for key in ("data", "profiles", "accounts"):
            value = payload.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
        return [payload]
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    return []


def _row_id(row: dict[str, Any]) -> str:
    value = row.get("id") or row.get("_id") or ""
    return str(value)[:64] if isinstance(value, str) else ""


def _id_of(payload: Any) -> str:
    if isinstance(payload, dict):
        if isinstance(payload.get("id"), str):
            return payload["id"][:64]
        if isinstance(payload.get("data"), dict):
            return _row_id(payload["data"])
        for key in ("profile", "connection"):
            obj = payload.get(key)
            if isinstance(obj, dict):
                found = _row_id(obj)
                if found:
                    return found
    return ""


def _profile_id_of(payload: Any, external_id: str) -> str:
    for row in _rows(payload):
        if str(row.get("externalId") or "") == external_id:
            found = _row_id(row)
            if found:
                return found
    return ""


def _existing_profile_id(payload: Any) -> str:
    """A 409 on profile creation names the profile that already holds the externalId."""
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
    details = err.get("details") if isinstance(err, dict) else None
    if isinstance(details, dict) and isinstance(details.get("existingProfileId"), str):
        return details["existingProfileId"][:64]
    return ""


def _code(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return str(err.get("code") or "")[:48]
        if isinstance(err, str):
            return str(payload.get("code") or "")[:48]
    return ""


class ConnectAdapter:
    """Thin async client for the connector API. Injected `client_factory` for tests."""

    def __init__(self, *, api_key: str, base_url: str = DEFAULT_BASE, client_factory: Any = None) -> None:
        self._api_key = (api_key or "").strip()
        self._base = (base_url or DEFAULT_BASE).rstrip("/")
        self._client_factory = client_factory or _default_client

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    async def _call(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                    body: dict[str, Any] | None = None,
                    extra_headers: dict[str, str] | None = None) -> tuple[int, Any]:
        url = f"{self._base}{path}"
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        try:
            client = self._client_factory()
            async with client:
                response = await client.request(method, url, headers=headers, params=params, json=body,
                                                timeout=TIMEOUT_S)
        except Exception as exc:
            # Type only: a driver/transport message can embed the URL, and the URL is fine but the
            # request object next to it can carry the header. Never that.
            log.warning("connector call failed method=%s kind=%s", method, type(exc).__name__)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE,
                           "The messaging connector could not be reached. Try again in a moment.") from exc
        try:
            payload = response.json()
        except Exception:
            payload = None
        return int(response.status_code), payload

    async def ensure_profile(self, *, external_id: str, name: str) -> str:
        """The tenant's profile id: matched by externalId, created once, 409-recovered.

        `externalId` is the org id. The conflict answer names `existingProfileId`, so a create that
        raced another request (double-click) resolves to the same profile instead of minting a second
        one for the same customer.
        """
        found = await self._find_profile(external_id)
        if found:
            return found
        status, payload = await self._call(
            "POST",
            "/profiles",
            body={"name": (name or "Customer")[:120], "externalId": external_id},
            extra_headers={"Idempotency-Key": f"kalki-profile-{external_id}"[:120]},
        )
        if status in (200, 201):
            created = _id_of(payload)
            if created:
                return created
        if status == 409:
            found = await self._find_profile(external_id) or _existing_profile_id(payload)
            if found:
                return found
        log.warning("connector profile refused status=%s code=%s", status, _code(payload))
        raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE,
                       "The messaging connector refused to prepare this workspace. Try again later.")

    async def _find_profile(self, external_id: str) -> str:
        status, payload = await self._call("GET", "/profiles", params={"externalId": external_id})
        if status != 200:
            return ""
        return _profile_id_of(payload, external_id)

    async def start_whatsapp(self, *, profile_id: str, redirect_url: str, brand_name: str,
                             primary_color: str) -> dict[str, str]:
        """One hosted onboarding link, skinned with the tenant's brand.

        Returns `{auth_url, connection_id, status}`. The link lasts 30 minutes; the flow row already
        expires at 14, so the row is always the shorter-lived of the two.
        """
        colour = primary_color if _HEX7.fullmatch(primary_color or "") else DEFAULT_ACCENT
        body = {
            "platform": WHATSAPP_PLATFORM,
            "profileId": profile_id,
            "redirectUrl": redirect_url,
            "signup": "hosted",
            "brandName": (brand_name or "Kalki")[:60],
            "primaryColor": colour,
            "language": "en",
        }
        status, payload = await self._call("POST", "/connections", body=body)
        data = payload if isinstance(payload, dict) else {}
        auth = data.get("authUrl") if isinstance(data.get("authUrl"), str) else ""
        if status in (200, 201) and auth.startswith("https://"):
            return {"auth_url": auth[:2000], "connection_id": str(data.get("id") or "")[:64],
                    "status": str(data.get("status") or "")[:32]}
        log.warning("connector start refused status=%s code=%s", status, _code(payload))
        if status == 402:
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE,
                           "The messaging connector cannot start new connections right now. Try again later.")
        raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE,
                       "The messaging connector refused to start the connect flow. Try again later.")

    async def profile_accounts(self, profile_id: str) -> list[dict[str, Any]]:
        """What the provider says is connected to this tenant's profile — the verification source."""
        status, payload = await self._call("GET", "/accounts", params={"profileId": profile_id})
        if status != 200:
            log.warning("connector accounts refused status=%s code=%s", status, _code(payload))
            raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE,
                           "The messaging connector could not confirm the connected account.")
        return _rows(payload)


def adapter_from_settings(settings: Any, *, client_factory: Any = None) -> ConnectAdapter | None:
    """`None` when no key is configured — the lane stays exactly as it was before the adapter."""
    key = str(getattr(settings, "zernio_api_key", "") or "").strip()
    if not key:
        return None
    return ConnectAdapter(api_key=key, base_url=str(getattr(settings, "zernio_api_base", "") or DEFAULT_BASE),
                          client_factory=client_factory)


def phone_e164(raw: str) -> str:
    """`+91 62610 31710` → `916261031710` (no '+': `chk_binding_phone_shape` is digits-only).

    Returns "" for anything that is not a plausible E.164 number, so a display name never becomes a
    phone column.
    """
    digits = re.sub(r"[^0-9]", "", str(raw or ""))
    if not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        return ""
    return digits
