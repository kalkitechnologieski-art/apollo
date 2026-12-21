"""Audit: every mutation lands a row keyed by `X-Request-Id` (CONTRACT §4).

Fail-closed by design: an audit write that errors propagates as 503 rather than being swallowed.
A mutation whose trail could not be written is a mutation that should not have happened —
especially for approvals, impersonation, credentials and taps.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.errors import ApiError, ErrorCode, REQUEST_ID_STATE
from app.core.security import sha256_hex

log = logging.getLogger("kalki.audit")

_SCRUB = ("password", "secret", "token", "cookie", "authorization", "credential", "otp", "totp",
          "recovery", "private", "apikey", "api_key")


def scrub(meta: dict[str, Any] | None) -> dict[str, Any]:
    """Drop anything secret-shaped. Keys only in the audit, never values of flagged keys."""
    if not meta:
        return {}
    out: dict[str, Any] = {}
    for key, value in meta.items():
        low = key.lower()
        if any(bad in low for bad in _SCRUB):
            out[key] = f"<{sha256_hex(str(value))[:12]}>"
        elif isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value if not isinstance(value, str) or len(value) <= 512 else f"<{len(value)} chars>"
        else:
            out[key] = f"<{type(value).__name__}:{sha256_hex(json.dumps(value, sort_keys=True, default=str))[:12]}>"
    return out


@dataclass
class AuditEntry:
    request_id: str
    action: str
    actor_user_id: str | None = None
    org8: str | None = None
    target: str = ""
    outcome: str = "ok"
    ip: str = ""
    at: int = field(default_factory=lambda: int(time.time()))
    meta: dict[str, Any] = field(default_factory=dict)

    def as_row(self) -> dict[str, Any]:
        return {"request_id": self.request_id, "actor_user_id": self.actor_user_id, "org8": self.org8,
                "action": self.action, "target": self.target[:128], "outcome": self.outcome,
                "ip": self.ip[:64], "at": self.at, "meta": json.dumps(scrub(self.meta), sort_keys=True, default=str)}


class AuditSink(Protocol):
    async def append(self, entry: AuditEntry) -> None: ...


class AuditWriter:
    def __init__(self, sink: AuditSink) -> None:
        self._sink = sink
        self._clock = time.time

    async def record(self, request: Any, *, action: str, outcome: str = "ok", target: str = "",
                     actor: str | None = None, org8: str | None = None, meta: dict[str, Any] | None = None) -> None:
        entry = AuditEntry(
            request_id=getattr(request.state, REQUEST_ID_STATE, "00000000"),
            action=action, outcome=outcome, target=target, actor_user_id=actor, org8=org8,
            ip=client_ip(request), meta=dict(meta or {}), at=int(self._clock()),
        )
        try:
            await self._sink.append(entry)
        except ApiError:
            raise
        except Exception as exc:
            log.error("audit write failed action=%s rid=%s kind=%s", action, entry.request_id, type(exc).__name__)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "The audit trail is unavailable; nothing was changed.") from exc

    async def record_event(self, entry: AuditEntry) -> None:
        """For background/middleware paths that already own the entry."""
        try:
            await self._sink.append(entry)
        except Exception as exc:
            log.error("audit write failed action=%s rid=%s kind=%s", entry.action, entry.request_id, type(exc).__name__)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "The audit trail is unavailable; nothing was changed.") from exc


def client_ip(request: Any) -> str:
    """Trust the edge, not the client: X-Forwarded-For is only read when the platform says so.

    Rate limiting on a client-controlled header is no rate limiting at all.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if getattr(request.app.state, "trust_proxy", False) and forwarded:
        first = forwarded.split(",")[0].strip()
        if first and len(first) <= 45:
            return first
    client = getattr(request, "client", None)
    return getattr(client, "host", "") or "unknown"
