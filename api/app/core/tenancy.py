"""Tenancy: the only place a tenant handle is born.

Chain (CONTRACT §2, and the whole point of this module):
    cookie -> JWT verify -> session row -> user row -> org row -> handle
Every step is a *server-side* read. An org id from a body is never consulted, and the
`X-Active-Org` header is a **check** against the already-resolved session, not a selector.
That ordering is what makes the forged-header proof meaningful: the refusal happens here, so
`TenantAccess.repo()` is never called and no `kt_<org8>` connection is ever opened.

Fails closed at every read: a control-DB error yields 503, never a cached identity.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.config import Settings
from app.core.errors import ApiError, CLEAR_COOKIE_STATE, ErrorCode
from app.core.security import (TokenError, TokenService, csrf_matches, read_cookie)
from app.services.ports import ControlRepo, TenantRepo

log = logging.getLogger("kalki.tenancy")

ORG_HEADER = "x-active-org"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
ORG8_RE = re.compile(r"^[a-z0-9]{8}$")
MFA_ROLES = frozenset({"founder", "platform_admin"})
TENANT_ROLES = ("viewer", "operator", "founder")


class TenantAccess(Protocol):
    """Opens (or fakes) a per-org repo. `opened_keys` is the observable the tests assert on."""

    opened_keys: list[str]

    async def repo(self, org_id: str, org8: str) -> TenantRepo: ...


@dataclass
class Principal:
    """The resolved identity of a request. Frozen-ish: mutation goes through new sessions."""

    user: dict[str, Any]
    session: dict[str, Any]
    claims: Any
    org: dict[str, Any] | None
    role: str
    org8: str | None
    org_id: str | None
    control_role: str | None
    jti: str
    parent_jti: str | None
    kind: str
    mfa_pending: bool
    _access: TenantAccess | None = field(default=None, repr=False)
    _tenant: TenantRepo | None = field(default=None, repr=False)

    @property
    def user_id(self) -> str:
        return str(self.user.get("id", ""))

    @property
    def is_platform_admin(self) -> bool:
        return self.control_role == "platform_admin"

    @property
    def is_impersonation(self) -> bool:
        return self.kind == "impersonation"

    def can(self, *roles: str) -> bool:
        return self.role in roles

    async def tenant(self) -> TenantRepo:
        """The single gateway to tenant data. Raises before any pool is opened."""
        if self._tenant is not None:
            return self._tenant
        if self.org8 is None or self.org_id is None:
            # A control-scope session has no tenant handle to mint, even for a platform_admin.
            raise ApiError(403, ErrorCode.NO_ACTIVE_ORG,
                           "No tenant is active for this session. Switch organisation or impersonate one.")
        if self.org is not None and self.org.get("status") != "active":
            raise ApiError(403, ErrorCode.ORG_SUSPENDED if self.org.get("status") == "suspended"
                           else ErrorCode.ORG_PENDING, "This organisation is not active.")
        if self._access is None:
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Tenant access is unavailable.")
        self._tenant = await self._access.repo(self.org_id, self.org8)
        return self._tenant


class Tenancy:
    """Resolves a request to a Principal. Stateless across requests by construction."""

    def __init__(self, settings: Settings, control: ControlRepo, tokens: TokenService,
                 access: TenantAccess) -> None:
        self._s = settings
        self._control = control
        self._tokens = tokens
        self._access = access
        self._clock = time.time

    # -- cookie reads ---------------------------------------------------------------

    def read_access_cookie(self, request: Any) -> str:
        read = read_cookie(request.headers.get("cookie"), self._s.COOKIE_ACCESS)
        if not read.ok:
            if read.clears_cookie:
                self._mark_clear(request)
            raise ApiError(401, ErrorCode.SESSION_EXPIRED if read.reject == "expired"
                           else ErrorCode.UNAUTHENTICATED, _cookie_message(read.reject))
        return str(read.value)

    def read_refresh_cookie(self, request: Any) -> str:
        read = read_cookie(request.headers.get("cookie"), self._s.COOKIE_REFRESH)
        if not read.ok:
            if read.clears_cookie:
                self._mark_clear(request)
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, _cookie_message(read.reject))
        return str(read.value)

    def _mark_clear(self, request: Any) -> None:
        from app.core.security import cleared_cookie

        setattr(request.state, CLEAR_COOKIE_STATE,
                [cleared_cookie(name, secure=self._s.cookie_secure)
                 for name in (self._s.COOKIE_ACCESS, self._s.COOKIE_REFRESH, self._s.COOKIE_CSRF)])

    # -- verification -----------------------------------------------------------------

    async def authenticate(self, request: Any, *, mutation: bool) -> Principal:
        """Full verification. `mutation` triggers origin + CSRF before anything else runs."""
        raw = self.read_access_cookie(request)
        try:
            claims = self._tokens.verify(raw, expect="access")
        except TokenError as exc:
            # A malformed signature is a genuine invalid session; only expiry is *not* —
            # clearing on both is fine here because the refresh token survives either way.
            if exc.reason in ("expired",):
                self._mark_clear(request)
            raise ApiError(401, ErrorCode.SESSION_EXPIRED if exc.reason == "expired"
                           else ErrorCode.UNAUTHENTICATED, "Session could not be verified.") from exc

        try:
            session = await self._control.get_session(claims.jti)
        except Exception as exc:
            raise _fail_closed() from exc
        if session is None:
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Session is not recognised.")
        if session.get("revoked_at"):
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Session was revoked.")
        now = int(self._clock())
        if int(session.get("expires_at") or 0) <= now:
            raise ApiError(401, ErrorCode.SESSION_EXPIRED, "Session expired.")
        # The token asserts nothing the session row does not already hold. That is what makes
        # a role change or an org demotion land on the next request, not the next refresh.
        if session.get("sub") != claims.sub or session.get("typ") != "access":
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Session does not match the token.")
        # `session_jtis` has no role column: the granted role lives in the signed claim and the
        # row-only copy is None. Comparing None against a real claim rejected every founder,
        # operator and impersonation session with "claims drifted from the grant", so the role
        # half of the check only runs when the store actually carries one.
        session_role = session.get("role") or None
        if (session.get("org8") or None) != (claims.org8 or None) or (
                session_role is not None and session_role != (claims.role or None)):
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Session claims drifted from the grant.")

        try:
            user = await self._control.get_user(claims.sub)
        except Exception as exc:
            raise _fail_closed() from exc
        if user is None:
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Account no longer exists.")
        status = str(user.get("status"))
        if status == "suspended":
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "This account is suspended.")
        if status != "active":
            raise ApiError(401, ErrorCode.UNAUTHENTICATED, "This account is not active yet.")

        org8 = str(session["org8"]) if session.get("org8") else None
        # The signed claim is the grant the mint wrote; the row is the denylist, not a copy of the
        # grant. Fall back to the row for stores that do keep a role there.
        role = str(claims.role or session.get("role") or "")
        org: dict[str, Any] | None = None
        if org8:
            org = await self._org_for(org8)
            # A session may not outlive its grant: membership revoked or org suspended between
            # mint and use is caught here, not by a WHERE clause in a tenant query.
            if org is None:
                raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Organisation grant is no longer valid.")

        self._assert_header_matches(request, org8=org8, org=org)
        if mutation:
            assert_origin_allowed(request, self._s)
            cookie_read = read_cookie(request.headers.get("cookie"), self._s.COOKIE_CSRF)
            if not cookie_read.ok:
                raise ApiError(403, ErrorCode.CSRF_FAILED, "CSRF token is missing or unreadable.")
            if not csrf_matches(request.headers.get("x-kalki-csrf"), cookie_read.value):
                raise ApiError(403, ErrorCode.CSRF_FAILED, "Cross-origin form submission was refused.")

        control_role = "platform_admin" if str(user.get("role")) == "platform_admin" else None
        enforce_mfa = os.environ.get("KALKI_ENFORCE_FOUNDER_MFA", "0") == "1"
        mfa_pending = enforce_mfa and bool(role in MFA_ROLES or control_role) and not user.get("totp_verified_at")
        return Principal(
            user=user, session=session, claims=claims, org=org, role=role, org8=org8,
            org_id=(str(org["id"]) if org else None), control_role=control_role, jti=claims.jti,
            parent_jti=session.get("parent_jti"), kind=str(session.get("kind") or "user"),
            mfa_pending=mfa_pending, _access=self._access,
        )

    async def _org_for(self, org8: str) -> dict[str, Any] | None:
        try:
            return await self._control.find_org_by_org8(org8)
        except Exception as exc:
            raise _fail_closed() from exc

    def _assert_header_matches(self, request: Any, *, org8: str | None, org: dict[str, Any] | None) -> None:
        value = (request.headers.get(ORG_HEADER) or "").strip().lower()
        if not value:
            return
        if not (ORG8_RE.fullmatch(value) or UUID_RE.fullmatch(value)):
            # Shape first: a wild string never reaches a lookup, let alone a schema name.
            raise ApiError(403, ErrorCode.NO_ACTIVE_ORG, "Active organisation header is not a valid reference.")
        session_org_id = str(org["id"]) if org else ""
        if value == session_org_id or (org8 and value == org8):
            return
        raise ApiError(403, ErrorCode.NO_ACTIVE_ORG,
                       "This session is not a member of that organisation.")


def _fail_closed() -> ApiError:
    return ApiError(503, ErrorCode.SERVICE_UNAVAILABLE,
                    "Identity verification is unavailable. Nothing was read from cache.")


def _cookie_message(reject: str | None) -> str:
    if reject == "expired":
        return "Your session reached its time limit and was cleared. Sign in again — nothing was sent, posted or spent."
    if reject == "oversized":
        return ("This browser carries too many cookies for this host to read your session. Your session is "
                "still valid; sign in again or clear cookies for this site.")
    if reject == "invalid":
        return "Session cookie could not be parsed and was cleared."
    return "Sign in to the console."


# --------------------------------------------------------------------------------------
# origin
# --------------------------------------------------------------------------------------

def parse_origin(value: str | None) -> tuple[str, str, int] | None:
    """(scheme, host, port) or None. URL-shaped parsing only — never a substring test."""
    if not value or len(value) > 256:
        return None
    if value in ("null", "undefined"):  # non-browser / file:// contexts
        return None
    try:
        from urllib.parse import urlsplit

        split = urlsplit(value)
    except ValueError:
        return None
    if not split.scheme or not split.hostname:
        return None
    if split.path not in ("", "/") or split.query or split.fragment:
        return None
    if split.username or split.password:
        return None
    port = split.port or (443 if split.scheme == "https" else 80)
    return split.scheme.lower(), split.hostname.lower(), int(port)


def origin_allowed(origin_header: str | None, allowed: tuple[str, ...]) -> bool:
    parsed = parse_origin(origin_header)
    if parsed is None:
        return False
    for entry in allowed:
        entry_parsed = parse_origin(entry)
        if entry_parsed is not None and entry_parsed == parsed:
            return True
    return False


def assert_origin_allowed(request: Any, settings: Settings) -> None:
    """Missing Origin is refused on a mutation: a same-site fetch from a browser sends one."""
    header = request.headers.get("origin")
    if header is None:
        raise ApiError(403, ErrorCode.ORIGIN_NOT_ALLOWED, "Origin header is required for state-changing calls.")
    if not origin_allowed(header, settings.allowed_origins):
        raise ApiError(403, ErrorCode.ORIGIN_NOT_ALLOWED, "Origin is not on the allowlist.")
