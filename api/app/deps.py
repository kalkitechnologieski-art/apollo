"""Dependencies: auth, role guards, idempotency, budgets.

Route-level security is declared twice on purpose — once as a real `Depends(...)` and once in
`openapi_extra` — and `tests/test_openapi_contract.py` asserts the two agree for every route.
That is the drift guard: a handler that quietly drops its guard fails the parity test even if
every functional test still passes.
"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import Depends, Request

from app.core.audit import client_ip
from app.core.db import DbUnavailable
from app.core.errors import ApiError, ErrorCode
from app.core.tenancy import assert_origin_allowed
from app.schemas.common import JobAccepted
from app.services.container import Services
from app.services.ports import TenantRepo

# ---- profiles written into openapi_extra, consumed by test_openapi_contract -------------
PROFILE_SESSION_CSRF = "session+csrf"      # cookie-authenticated mutation: origin + CSRF
PROFILE_SESSION_READ = "session"           # cookie-authenticated read
PROFILE_ADMIN = "platform_admin"           # control-plane role
PROFILE_ANON_ORIGIN = "anonymous+origin"   # no session yet, origin still required
PROFILE_SIGNED = "signed-request"          # machine callback with an HMAC
PROFILE_PUBLIC = "public"

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
API_PREFIX = "/api/v1"
# Every 202 carries a status_url; one constant means the answer can never disagree with the route
# that serves it (test_openapi_contract asserts the route exists).
JOB_STATUS_PATH = f"{API_PREFIX}/jobs/"


def services_of(request: Request) -> Services:
    svc: Services | None = getattr(request.app.state, "svc", None)
    if svc is None:  # pragma: no cover - lifespan always sets it
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Gateway is not ready.")
    return svc


async def identity(request: Request) -> Any:
    """Full session verification, including origin+CSRF for any mutation."""
    svc = services_of(request)
    return await svc.tenancy.authenticate(request, mutation=request.method not in READ_METHODS)


async def optional_identity(request: Request) -> Any | None:
    svc = services_of(request)
    if not request.headers.get("cookie"):
        return None
    try:
        return await svc.tenancy.authenticate(request, mutation=request.method not in READ_METHODS)
    except ApiError as exc:
        if exc.status in (401, 403):
            return None
        raise


async def tenant_repo(request: Request, principal: Any = Depends(identity)) -> TenantRepo:
    """The only tenant handle in the request path. Opens `kt_<org8>` — nothing else does."""
    try:
        return await principal.tenant()
    except DbUnavailable as exc:
        # `DbUnavailable` is the pool's transport failure, not an ApiError, so without this
        # translation it reached the catch-all handler as a 500. A tenant database that cannot be
        # opened is exactly the 503 the generic handler already names, and the cause stays chained
        # for the server log while the client only sees the fixed message.
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "The workspace database is unavailable.") from exc


def require_roles(*roles: str) -> Callable[..., Any]:
    """`Depends(require_roles("founder", "operator"))`.

    Effective role comes from the session row, so an impersonating platform_admin is held to the
    role the impersonation grant recorded. The one scoped exception is the platform
    organisation itself (``is_platform_flag``): one membership row serves both planes there,
    so the platform admin is admitted to founder/operator guards inside that org only,
    never in a customer org, where an impersonation seat is required. Original rule: — the admin role is never a tenant bypass.

    A closure and not the callable class it was written as: FastAPI builds the sub-dependant from
    `instance.__call__`, and a *bound method has no `__globals__`*, so under this module's
    `from __future__ import annotations` the `request: Request` hint never resolves to the request object.
    FastAPI then treats it as a required query parameter named `request`, and every guarded route answers
    422 with `fields: ["request"]` before a single line of its body is read. Plain functions carry
    `__globals__` and resolve normally, so the guard has to be one.
    """
    allowed = frozenset(roles)

    async def guard(request: Request, principal: Any = Depends(identity)) -> Any:
        role_ok = principal.role in allowed
        if not role_ok and bool(allowed & {"founder", "operator"}):
            _org = getattr(principal, "org", None) or {}
            if (
                (principal.role == "platform_admin"
                 or getattr(principal, "control_role", None) == "platform_admin"
                 or getattr(principal, "is_platform_admin", False))
                and not getattr(principal, "is_impersonation", False)
                and isinstance(_org, dict)
                and _org.get("is_platform_flag")
            ):
                role_ok = True
        if not role_ok:
            raise ApiError(403, ErrorCode.FORBIDDEN, "Your role in this organisation cannot perform this action.")
        if principal.mfa_pending:
            raise ApiError(403, ErrorCode.MFA_REQUIRED, "Multi-factor enrolment is required for this role.")
        await budget(request, principal)
        return principal

    # Named for the guard it implements, not for the closure: `test_openapi_contract.py` reads
    # `call.__name__` to decide which profile a route is allowed to declare, and when this was a class the
    # fallback was `type(call).__name__` = "require_roles". Leaving it as "guard" would make every
    # role-guarded route unrecognisable to the drift guard that exists to catch exactly this lane.
    guard.__name__ = "require_roles"
    return guard


def require_control_role(role: str = "platform_admin") -> Callable[..., Any]:
    """Control-plane authority (approve orgs, impersonate, read cross-org audit).

    Same reason as `require_roles`: the guard must be a function, because a bound `__call__` cannot have
    its `Request` hint resolved and the route silently demands a `?request=` query parameter.
    """

    async def guard(request: Request, principal: Any = Depends(identity)) -> Any:
        if principal.control_role != role:
            raise ApiError(403, ErrorCode.FORBIDDEN, "Platform administrator access is required.")
        if principal.is_impersonation:
            # A child session is scoped to one org by construction; control actions must not
            # leak out of the impersonation envelope.
            raise ApiError(403, ErrorCode.FORBIDDEN, "Impersonated sessions cannot exercise control-plane authority.")
        if principal.mfa_pending:
            raise ApiError(403, ErrorCode.MFA_REQUIRED, "Multi-factor enrolment is required for this role.")
        return principal

    guard.__name__ = "require_control_role"
    return guard


async def anonymous_mutation(request: Request) -> None:
    """Login/reset style routes: no session to check, but the origin rule still applies."""
    assert_origin_allowed(request, services_of(request).settings)


async def budget(request: Request, principal: Any) -> None:
    """20/min/org for everything past auth (CONTRACT §3)."""
    if principal.org8 is None:
        return
    decision = await services_of(request).limiter.org_budget(principal.org8)
    decision.raise_if_blocked(message="This organisation is making requests too quickly.")


async def enforce_idempotency(request: Request, principal: Any = Depends(identity)) -> str | None:
    """`Idempotency-Key` -> 'new' (proceed), 'same' (replay-safe conflict), 'conflict' (409).

    The key is namespaced by user + route + body hash: reusing a key for a *different* body is a
    client bug that must be surfaced, not silently deduplicated.
    """
    key = (request.headers.get("idempotency-key") or "").strip()
    if not key:
        return None
    if len(key) > 128 or not _key_ok(key):
        raise ApiError(400, ErrorCode.INVALID_BODY, "Idempotency-Key must be 1-128 printable characters.")
    svc = services_of(request)
    body = await _capped_body(request, svc.settings.request_body_limit)
    from app.core.security import sha256_hex

    scope = f"{principal.user_id}|{request.url.path}"
    verdict = await svc.idempotency.claim(scope, key, sha256_hex(body), ttl_s=86_400)
    if verdict == "conflict":
        raise ApiError(409, ErrorCode.IDEMPOTENCY_CONFLICT,
                       "This idempotency key was already used for a different request body.")
    if verdict == "same":
        raise ApiError(409, ErrorCode.CONFLICT, "This request is already recorded; check the job or the list.")
    return key


def _key_ok(key: str) -> bool:
    return all(33 <= ord(c) < 127 for c in key)


async def _capped_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise ApiError(413, ErrorCode.PAYLOAD_TOO_LARGE, "Request body exceeds the limit.")
    raw = await request.body()
    if len(raw) > limit:
        raise ApiError(413, ErrorCode.PAYLOAD_TOO_LARGE, "Request body exceeds the limit.")
    return raw


async def read_body(request: Request, *, bulk: bool = False) -> bytes:
    """Body access for handlers, size-capped twice (declared + actual)."""
    svc = services_of(request)
    return await _capped_body(request, svc.settings.bulk_body_limit if bulk else svc.settings.request_body_limit)


def accepted(job_id: str) -> JobAccepted:
    """The CONTRACT §4 async answer: a job id, `queued`, and where to ask about it."""
    return JobAccepted(job_id=job_id, status_url=JOB_STATUS_PATH + job_id)


def profile(kind: str) -> dict[str, str]:
    """openapi_extra payload; `test_openapi_contract.py` walks these."""
    return {"x-kalki-auth": kind}


def request_ip(request: Request) -> str:
    return client_ip(request)
