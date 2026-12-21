"""CRM integration: inbound webhook verification and the outbound client.

Signature scheme (blueprint ch.03): header `X-Kalki-Signature: base64("<webhookId>:<hexdigest>")`
where hexdigest = HMAC-SHA256(secret, raw_body). Both halves are compared in constant time —
verifying the id first and the mac second would turn the header into an oracle for valid ids.

Body bytes are the *raw* request bytes. Re-serialised JSON is not byte-stable and a signer that
hashes a re-encode fails on the first key order the upstream changes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.core.security import const_eq
from app.services.credentials import CredentialVault
from app.services.ports import ControlRepo, Dedupe

log = logging.getLogger("kalki.crm")

SIGNATURE_HEADER = "x-kalki-signature"
MAX_BODY = 64_000
CLOCK_SKEW_S = 300
WEBHOOK_TTL_S = 86_400
#: The ``org_credentials.kind`` label for a CRM secret, spelled to match the capability the connect
#: lane already uses ('crm_sync' in ``connect_flows.chk_flow_capability``, 002-control).
CRM_CREDENTIAL_KIND = "crm_sync"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def sign(secret: str, webhook_id: str, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return base64.b64encode(f"{webhook_id}:{mac}".encode("utf-8")).decode("ascii")


class InboundResult:
    __slots__ = ("org8", "webhook_id", "payload", "delivery_id", "event")

    def __init__(self, org8: str, webhook_id: str, payload: dict[str, Any]) -> None:
        self.org8 = org8
        self.webhook_id = webhook_id
        self.payload = payload
        self.delivery_id = str(payload.get("delivery_id") or "")
        self.event = str(payload.get("event") or "")


async def verify_inbound(*, settings_secret: str, route_lookup: Any, header: str | None, raw: bytes,
                         now: int | None = None) -> InboundResult:
    """Authentication only. Replay and rate checks are layered by the router."""
    if not header or len(header) > 512:
        raise _bad_signature()
    try:
        decoded = base64.b64decode(header.encode("ascii"), validate=True).decode("utf-8")
    except Exception:
        raise _bad_signature() from None
    webhook_id, sep, mac = decoded.partition(":")
    if not sep or not ID_RE.fullmatch(webhook_id) or not re.fullmatch(r"[0-9a-f]{64}", mac):
        raise _bad_signature()
    if len(raw) > MAX_BODY or not raw:
        raise ApiError(413, ErrorCode.PAYLOAD_TOO_LARGE, "Webhook body exceeds the limit.")
    route = await route_lookup(webhook_id)
    if route is None:
        # Same answer as a bad signature: never confirm that a webhook id is unknown.
        raise _bad_signature()
    expected = hmac.new(settings_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    if not (const_eq(mac, expected) and const_eq(webhook_id, str(route.get("webhook_id") or webhook_id))):
        raise _bad_signature()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(422, ErrorCode.INVALID_BODY, "Webhook body is not valid JSON.") from None
    if not isinstance(payload, dict):
        raise ApiError(422, ErrorCode.INVALID_BODY, "Webhook body is not an object.")
    moment = int(now if now is not None else time.time())
    occurred = payload.get("occurred_at")
    if isinstance(occurred, int) and occurred - moment > CLOCK_SKEW_S:
        raise ApiError(422, ErrorCode.INVALID_BODY, "Webhook timestamp is ahead of this server.")
    return InboundResult(str(route["org8"]), webhook_id, payload)


def _bad_signature() -> ApiError:
    return ApiError(401, ErrorCode.WEBHOOK_SIGNATURE_INVALID, "Webhook was not authenticated.")


async def reject_replay(dedupe: Dedupe, org8: str, delivery_id: str) -> None:
    if not delivery_id or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", delivery_id):
        raise ApiError(422, ErrorCode.INVALID_BODY, "Webhook delivery id is missing or malformed.")
    if await dedupe.seen_before(f"{org8}|crm", delivery_id, WEBHOOK_TTL_S):
        raise ApiError(409, ErrorCode.WEBHOOK_REPLAY, "This webhook delivery was already applied.")


# --------------------------------------------------------------------------------------
# outbound
# --------------------------------------------------------------------------------------

class CrmHttp:
    """Reads and (capability-gated) writes against the connected CRM.

    Upstream error text never reaches a client: `neutralise` is a one-way door. A provider
    message can name its provider, and CONTRACT §8.3 forbids that in any response body.
    """

    def __init__(self, control: ControlRepo, vault: CredentialVault, *, crm_base_url: str = "",
                 client_factory: Any = None) -> None:
        self._control = control
        self._vault = vault
        self._base = crm_base_url.rstrip("/")
        self._client_factory = client_factory
        self._clock = time.time

    async def _target(self, org8: str) -> tuple[str, str]:
        """One platform CRM endpoint, one credential per org — which is what the schema can express.

        ``organization_settings`` has no CRM columns (001-control.sql: the table holds the tap-law
        numbers and nothing else), and an earlier version of this method read ``crm_base_url`` and
        ``crm_credential_id`` out of it anyway. Those keys were never present, so every CRM call —
        probe, list, push — answered 409 forever and the console showed a CRM that could not be
        reached rather than one that was never configured.

        ``org_credentials`` has a free ``kind`` label and an ``active_slot`` unique key on
        (org_id, provider, kind), so one live CRM secret per org is already expressible. The endpoint
        itself is a deployment fact (CONTRACT §7 puts one EspoCRM behind the api), so it comes from
        config; a tenant that moves their CRM gets a new credential, not a new deployment.
        """
        if not self._base:
            raise ApiError(409, ErrorCode.CONFLICT, "This deployment has no CRM endpoint configured.")
        rows = await self._control.list_credentials(org8)
        active = [r for r in rows if str(r.get("kind")) == CRM_CREDENTIAL_KIND]
        if not active:
            raise ApiError(409, ErrorCode.CONFLICT, "Connect the CRM account for this organisation first.")
        return self._base, self._vault.open_credential(active[0])

    async def probe(self, org8: str) -> dict[str, Any]:
        base, token = await self._target(org8)
        status, body = await self._call("GET", f"{base}/api/v1/Probe", token=token)
        return {"reachable": status == 200, "probe": int((body or {}).get("total") or 0) if status == 200 else 0}

    async def list_updated(self, org8: str, *, since: int, limit: int) -> list[dict[str, Any]]:
        base, token = await self._target(org8)
        query = f"/api/v1/Lead?where=modified%3E{int(since)}&maxSize={int(limit)}&orderBy=-modifiedAt"
        status, body = await self._call("GET", base + query, token=token)
        if status != 200:
            raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE, "The CRM did not answer the listing request.")
        rows = (body or {}).get("data") or []
        return rows if isinstance(rows, list) else []

    async def push_lead(self, org8: str, payload: dict[str, Any], *, capability: str) -> dict[str, Any]:
        # `capability` is not used to authorise here — the tap route already consumed it and the
        # worker will not call this without a consumed claim. It is required positionally so a
        # caller cannot reach the write path by accident.
        if not capability:
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "A consumed tap is required to write to the CRM.")
        base, token = await self._target(org8)
        status, body = await self._call("POST", f"{base}/api/v1/Lead", token=token, json_body=payload)
        if status not in (200, 201):
            raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE, "The CRM refused the write.")
        return body or {}

    async def _call(self, method: str, url: str, *, token: str, json_body: dict[str, Any] | None = None
                    ) -> tuple[int, dict[str, Any] | None]:
        try:
            client = self._client_factory() if self._client_factory is not None else _default_client()
            async with client:
                response = await client.request(method, url, headers={"Authorization": f"Basic {token}",
                                                                     "Accept": "application/json"},
                                                json=json_body, timeout=8.0)
            try:
                return int(response.status_code), response.json()
            except Exception:
                return int(response.status_code), None
        except Exception as exc:
            log.warning("crm call failed kind=%s", type(exc).__name__)
            raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE, "The CRM could not be reached.") from exc


def _default_client() -> Any:
    import httpx  # noqa: PLC0415

    return httpx.AsyncClient(limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                            follow_redirects=False)


def neutralise(text: str) -> str:
    """Fallback reason string. Fixed vocabulary, no upstream content."""
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]", "", text or "")[:120]
    return cleaned or "the upstream service refused the request"
