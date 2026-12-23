"""The single error shape (CONTRACT §4) and the code registry.

Every non-2xx response is
    {"error": {"code": "<snake>", "message": "<human>", "request_id": "<8 hex>"}}
and nothing else. FastAPI's default 422 body is rewritten to the same shape so a client
never has to parse two error dialects, and so validation details cannot echo a submitted
secret back.

Status taxonomy is deliberate:
  401  anything identity-shaped (no session, dead session, revoked jti, wrong password)
  403  resolved identity, unauthorised action
  404  a foreign-tenant id — never 403, because 403 confirms the id exists
  409  idempotency / state conflict
  429  rate limited, always with Retry-After
  503  a dependency failed; never a fallback to an unauthenticated path
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("kalki.errors")

REQUEST_ID_STATE = "request_id"
CLEAR_COOKIE_STATE = "clear_auth_cookies"


class ErrorCode:
    """Registry so routers and tests reference the same strings."""

    UNAUTHENTICATED = "unauthenticated"
    SESSION_EXPIRED = "session_expired"
    FORBIDDEN = "forbidden"
    ORIGIN_NOT_ALLOWED = "origin_not_allowed"
    CSRF_FAILED = "csrf_failed"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RATE_LIMITED = "rate_limited"
    ACCOUNT_LOCKED = "account_locked"
    INVALID_BODY = "invalid_body"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    MFA_REQUIRED = "mfa_required"
    MFA_INVALID = "mfa_invalid"
    PASSWORD_WEAK = "password_weak"
    NO_ACTIVE_ORG = "no_active_org"
    ORG_PENDING = "org_pending"
    ORG_SUSPENDED = "org_suspended"
    CAPABILITY_INVALID = "capability_invalid"
    CAPABILITY_EXPIRED = "capability_expired"
    CAPABILITY_USED = "capability_used"
    TAP_REQUIRED = "tap_required"
    WEBHOOK_SIGNATURE_INVALID = "webhook_signature_invalid"
    WEBHOOK_REPLAY = "webhook_replay"
    SERVICE_UNAVAILABLE = "service_unavailable"
    JOB_NOT_IMPLEMENTED = "job_not_implemented"
    UNSUPPORTED_MEDIA = "unsupported_media_type"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    PROVIDER_NOT_CONFIGURED = "provider_not_configured"


class ApiError(Exception):
    """Raise this from anywhere in the request path.

    To also clear the session cookies (only for `invalid`/`expired` — see the four-way
    taxonomy in app.core.security), set `request.state.clear_auth_cookies` at the raise site.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retry_after: int | None = None,
        headers: dict[str, str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.headers = headers or {}
        self.details = details or {}


def error_body(code: str, message: str, request_id: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"error": {"code": code, "message": message, "request_id": request_id}}
    if details:
        body["error"]["details"] = details
    return body


def error_response(request: Request, status: int, code: str, message: str, *,
                   retry_after: int | None = None, headers: dict[str, str] | None = None,
                   details: dict[str, Any] | None = None) -> JSONResponse:
    rid = getattr(request.state, REQUEST_ID_STATE, "00000000")
    payload = error_body(code, message, rid, details)
    out = dict(headers or {})
    out.setdefault("Cache-Control", "no-store")
    out.setdefault("X-Request-Id", rid)
    if retry_after is not None:
        out["Retry-After"] = str(int(retry_after))
    # A 401 that came from a *cookie* problem must clear the cookies; one that came from a
    # missing cookie must not (there is nothing to clear and a Set-Cookie storm confuses
    # the client-side retry logic). The auth layer decides which, and stashes the exact
    # headers here so the handler stays ignorant of cookie mechanics.
    stale = getattr(request.state, CLEAR_COOKIE_STATE, None)
    if stale:
        return _MultiHeaderJSON(payload, status, out, list(stale))
    return JSONResponse(payload, status_code=status, headers=out)


class _MultiHeaderJSON(JSONResponse):
    def __init__(self, content: Any, status_code: int, headers: dict[str, str], cookies: list[str]) -> None:
        super().__init__(content, status_code=status_code, headers={k: v for k, v in headers.items() if v})
        for cookie in cookies:
            self.raw_headers.append((b"set-cookie", cookie.encode("latin-1")))


def register_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        if exc.status >= 500:
            log.warning("request failed closed code=%s status=%s rid=%s", exc.code, exc.status,
                        getattr(request.state, REQUEST_ID_STATE, "-"))
        return error_response(request, exc.status, exc.code, exc.message, retry_after=exc.retry_after,
                              headers=exc.headers, details=exc.details or None)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: ErrorCode.NOT_FOUND, 405: ErrorCode.METHOD_NOT_ALLOWED,
                413: ErrorCode.PAYLOAD_TOO_LARGE, 415: ErrorCode.UNSUPPORTED_MEDIA,
                429: ErrorCode.RATE_LIMITED}.get(exc.status_code, ErrorCode.INVALID_BODY)
        headers = {k: v for k, v in (exc.headers or {}).items()}
        return error_response(request, exc.status_code, code, "The request was not accepted.", headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Field names only. A `loc` of ('body','password') is fine; the `input` value is not.
        fields = sorted({ ".".join(str(p) for p in err.get("loc", ())[1:]) for err in exc.errors() })
        return error_response(request, 422, ErrorCode.INVALID_BODY, "Request did not match the expected shape.",
                              details={"fields": fields})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:  # pragma: no cover - safety net
        # Log the type, never the message: driver exceptions embed connection strings.
        log.error("unhandled %s rid=%s", type(exc).__name__, getattr(request.state, REQUEST_ID_STATE, "-"))
        return error_response(request, 500, ErrorCode.SERVICE_UNAVAILABLE, "The gateway failed this request.")
