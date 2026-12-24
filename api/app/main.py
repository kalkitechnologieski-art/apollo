"""The FastAPI assembly: lifespan, middleware, router mounting, error shape.

This module is the only place that knows the whole request surface exists. Everything it wires is
already written elsewhere — the guards live in `deps.py`, the tenancy resolution in `core/tenancy.py`,
the error taxonomy in `core/errors.py`, the adapters in `services/bootstrap.py`. What is decided here
is narrow and load-bearing:

* **Nothing is read or opened at import time.** `app = create_app()` builds a bare application; the
  environment is parsed and the pools are opened inside the lifespan. The image build, the OpenAPI
  dump and `app/tests/test_openapi_contract.py` all import this module on a host with no database, no
  redis and no `KALKI_*` in the environment. If any of that happened at import, the drift guard could
  not run in CI, and its failure would read as a code error instead of a missing secret.
* **Every router is mounted under `API_PREFIX` and nowhere else.** Each router already carries its own
  prefix (`/auth`, `/leads`, …) or its full path (`/stream`, `/webhooks/espocrm`), so the include calls
  add none of their own. The contract test fails the build if a route lands outside the prefix, because
  the edge forwards `/api/*` and nothing else.
* **Body size is gated before anything is buffered.** Handlers whose body is parsed by pydantic never
  call `read_body`, so without this gate a client could stream an unbounded JSON body into the process
  and the only limit would be RAM. The gate reads the same two settings the dependency reads and gives
  the same 413 with the same shape, so there is one answer. It does not replace `deps.read_body`, which
  additionally hands the exact bytes to a signature check.
* **Headers are set here, once.** The API only ever answers JSON or `text/event-stream`, both of which a
  script fetches and no browser renders, so the policy is the strict one: no sniffing, no framing, no
  referrer, no store, and a CSP with no sources at all. HSTS is deliberately absent — TLS is terminated
  and decided at the edge, and a service that has never sent a browser a document has no business
  pinning the host the console lives on. There is no CORS layer either, and that is the same fact: the
  console is served from this origin under `/app/`, the session cookies are `SameSite=Strict` with the
  `__Host-` prefix, and a cross-origin allowance would only widen what a stolen page can reach.
"""

from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Mapping

from fastapi import APIRouter, FastAPI, Request
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.core.errors import REQUEST_ID_STATE, ErrorCode, error_response, register_handlers
from app.deps import API_PREFIX
from app.routers import (auth, competitors, connect, crm, enrich, inbox, industry, jobs, leads, lists, map, ops, org,
                         outreach, sessions, signals, stream, taps, whatsapp)
from app.routers.ops import VERSION
from app.services.bootstrap import build_services, start_services, stop_services
from app.services.container import Services

log = logging.getLogger("kalki.api")

# Accepted from a caller only in the shape the audit table can store, and never echoed back verbatim:
# an 8-32 hex id is the join key, so a client that sends a 4 KB one gets its own generated id instead.
REQUEST_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
# Only the machine callback legitimately carries a bulk body: the CRM posts a page of records and the
# HMAC is taken over exactly those bytes. Everything else is capped at the request limit.
BULK_PATHS = frozenset({f"{API_PREFIX}/webhooks/espocrm"})
SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


class BodyTooLarge(Exception):
    """Crossed the ceiling while the body was still arriving; mapped to 413 below."""


def new_request_id() -> str:
    """Eight hex characters, because `ErrorBody.request_id` is `^[0-9a-f]{8,32}$` and CONTRACT §4 puts
    the same value in the error body and in the echoed `X-Request-Id`."""
    return uuid.uuid4().hex[:8]


def body_limit_for(settings: Settings, path: str) -> int:
    return settings.bulk_body_limit if path in BULK_PATHS else settings.request_body_limit


class GatewayMiddleware:
    """Pure ASGI: request id, body ceiling, response headers.

    Deliberately not `BaseHTTPMiddleware`: that one shuttles every response through an anyio stream, and
    `GET /stream` is a long-lived SSE body whose heartbeats must reach the console the moment they are
    written, not when a buffer happens to flush.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        headers = Headers(scope=scope)
        rid = (headers.get("x-request-id") or "").strip().lower()
        if not REQUEST_ID_RE.fullmatch(rid):
            rid = new_request_id()
        # Set before anything can fail: every error shape, audit row and log line in the request
        # inherits this id through `request.state`, and one that arrives without it is untraceable.
        state[REQUEST_ID_STATE] = rid

        settings = getattr(scope["app"].state, "settings", None)
        if not isinstance(settings, Settings):
            # Reached before the lifespan resolved the environment. Nothing is serviceable yet, and
            # inventing a body ceiling from a placeholder Settings would be guessing at a guard.
            await _send_error(scope, receive, send, 503, ErrorCode.SERVICE_UNAVAILABLE, "Gateway is not ready.")
            return

        path = scope.get("path", "")
        limit = body_limit_for(settings, path)
        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            # Refused without reading a byte, so an oversized upload cannot be paid for in RAM.
            log.warning("body refused by declared length rid=%s path=%s", rid, path)
            await _send_error(scope, receive, send, 413, ErrorCode.PAYLOAD_TOO_LARGE, "Request body exceeds the limit.")
            return
        await self._app(scope, _counting_receive(receive, limit, rid), _headed_send(send, rid))


async def _send_error(scope: Scope, receive: Receive, send: Send, status: int, code: str, message: str) -> None:
    """The contract's own error shape, straight out of the ASGI layer.

    `error_response` only needs a `Request` to read `state.request_id` and the cookie-clear list, and
    this scope already carries both, so a refusal here is indistinguishable on the wire from one raised
    inside a handler — same body, same headers, same audit join key.
    """
    response = error_response(Request(scope, receive), status, code, message)
    await response(scope, receive, send)


def _counting_receive(receive: Receive, limit: int, rid: str) -> Receive:
    """Actual bytes, not declared ones: a lying `Content-Length` must not buy unbounded buffering."""
    seen = 0

    async def wrapped() -> Message:
        nonlocal seen
        message = await receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b"") or b"")
            if seen > limit:
                log.warning("body refused while reading rid=%s limit=%d", rid, limit)
                raise BodyTooLarge()
        return message

    return wrapped


def _headed_send(send: Send, rid: str) -> Send:
    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            raw = list(message.get("headers", []))
            present = {key.lower() for key, _value in raw}
            # Append-if-absent, never overwrite: an error response already carries its own
            # `Cache-Control: no-store` and its own `X-Request-Id`, and a doubled header on a
            # cookie-bearing response is a bug the edge cannot be trusted to fold consistently.
            for name, value in SECURITY_HEADERS.items():
                if name.lower().encode("latin-1") not in present:
                    raw.append((name.encode("latin-1"), value.encode("latin-1")))
            if b"x-request-id" not in present:
                raw.append((b"x-request-id", rid.encode("ascii")))
            message = {**message, "headers": raw}
        await send(message)

    return wrapped


# Mounted at the bare prefix: a router whose own paths do not start with `/` would otherwise produce a
# double slash, and a router included with its name as a prefix would silently move every URL.
ROUTERS: tuple[tuple[APIRouter, str], ...] = (
    (auth.router, "auth"),
    (leads.router, "leads"),
    (lists.lists_router, "lists"),
    (lists.views_router, "views"),
    (signals.router, "signals"),
    (competitors.router, "competitors"),
    (enrich.router, "enrich"),
    (map.router, "map"),
    (sessions.router, "browser sessions"),
    (stream.router, "sse"),
    (taps.router, "taps"),
    (crm.router, "crm"),
    (crm.webhook_router, "crm callback"),
    (jobs.router, "jobs"),
    (ops.router, "ops"),
    (org.orgs_router, "platform orgs"),
    (org.plans_router, "platform plans"),
    (org.org_router, "org admin"),
    (industry.router, "industry signals"),
    (connect.router, "connect"),
    (whatsapp.router, "whatsapp"),
    (outreach.router, "outreach"),
    (inbox.router, "inbox"),
)


def create_app(settings: Settings | None = None, *, overrides: Mapping[str, Any] | None = None) -> FastAPI:
    """Build the application object. `settings=None` means "resolve the environment at startup".

    `overrides` goes straight to the composition root, so a test can replace any service slot with a
    fake and still exercise the real routing, cookie, CSRF, tenancy and tap code paths.
    """
    # `openapi_extra` is the security declaration map for every route in this build; publishing it on a
    # public origin would hand an attacker the guard table. Docs are a development-only affordance.
    expose_docs = settings is not None and settings.env == "development"
    app = FastAPI(
        title="KALKI control plane",
        version=VERSION,
        docs_url="/docs" if expose_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if expose_docs else None,
        lifespan=_lifespan(settings, overrides),
        # Paths are written exactly as CONTRACT §5 lists them. A silent slash-rewrite would also break
        # the bindings that name a path: an idempotency scope is `user|path` and a capability is signed
        # over the staged path, so a rewritten request would be verified against a path nobody approved.
        redirect_slashes=False,
    )
    app.state.settings = settings
    app.state.overrides = dict(overrides or {})
    # Caddy is the only thing that reaches this process and it forwards the real client; without this,
    # `core.audit.client_ip` records the proxy and every IP-shaped rate limit counts one box.
    app.state.trust_proxy = True
    app.state.started_at = 0.0

    register_handlers(app)
    app.add_exception_handler(BodyTooLarge, _body_too_large)
    # Added last so it ends up outermost: the id, the ceiling and the headers apply to everything the
    # application can answer, including the responses the error handlers produce.
    app.add_middleware(GatewayMiddleware)

    for router, _label in ROUTERS:
        app.include_router(router, prefix=API_PREFIX)
    return app


def _body_too_large(request: Request, exc: BodyTooLarge) -> Any:
    """The ceiling was crossed mid-stream rather than in the header: same 413, same shape, no echo."""
    log.warning("body over limit rid=%s path=%s", getattr(request.state, REQUEST_ID_STATE, "-"), request.url.path)
    return error_response(request, 413, ErrorCode.PAYLOAD_TOO_LARGE, "Request body exceeds the limit.")


def _lifespan(settings: Settings | None,
              overrides: Mapping[str, Any] | None) -> Callable[[FastAPI], AsyncIterator[None]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved = settings or Settings.load()
        app.state.settings = resolved
        svc: Services = build_services(resolved, overrides=overrides)
        app.state.svc = svc
        serviceable = await start_services(svc)
        app.state.started_at = svc.started_at
        log.info("gateway up env=%s routes=%d control_plane=%s", resolved.env, len(app.routes), serviceable)
        try:
            yield
        finally:
            # `services_of` turns into a clean 503 the moment this is cleared, so an in-flight request
            # during shutdown fails closed instead of writing through a pool that is being closed.
            app.state.svc = None
            await stop_services(svc)
            log.info("gateway stopped")

    return lifespan


app = create_app()
