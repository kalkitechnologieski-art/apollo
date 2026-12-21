"""Session minting, rotation and revocation.

The blueprint's JWT design is wrong in one place: an unrevocable 7-day token. CONTRACT §3 fixes
it with a denylist that is consulted on *every* request, and this module is the only writer to
that table. Consequences that routers must respect:

  * minting is two rows (access + refresh) sharing a `family`, so a stolen refresh token can be
    reported and the whole family killed in one statement;
  * any privilege change (password, role, membership, impersonation exit) revokes the family and
    mints a new one — never edit a live session in place;
  * there is no session cache. A 1-second cache is a 1-second window in which a revoked operator
    keeps writing. The PK lookup is cheap; the incident is not.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.core.config import Settings
from app.core.errors import ApiError, ErrorCode
from app.core.security import TokenService, csrf_for, new_jti
from app.services.ports import ControlRepo

log = logging.getLogger("kalki.sessions")

KIND_USER = "user"
KIND_IMPERSONATION = "impersonation"
TYP_ACCESS = "access"
TYP_REFRESH = "refresh"
ROLES_TENANT = ("founder", "operator", "viewer")


class SessionService:
    def __init__(self, settings: Settings, control: ControlRepo, tokens: TokenService) -> None:
        self._s = settings
        self._control = control
        self._tokens = tokens
        self._clock = time.time

    async def mint(self, *, user: dict[str, Any], org8: str | None, role: str | None, ip: str,
                   user_agent: str, kind: str = KIND_USER, parent_jti: str | None = None,
                   access_ttl: int | None = None) -> dict[str, Any]:
        """Records both jtis *before* returning the tokens: an unrecorded token is an unrevokable one."""
        now = int(self._clock())
        family = new_jti()
        at_jti, rt_jti = new_jti(), new_jti()
        a_ttl = int(access_ttl if access_ttl is not None else self._s.access_ttl_s)
        r_ttl = self._s.refresh_ttl_s if kind == KIND_USER else max(60, a_ttl)
        access = self._tokens.issue(sub=user["id"], jti=at_jti, typ=TYP_ACCESS, ttl=a_ttl, org8=org8, role=role,
                                    parent_jti=parent_jti, now=now)
        refresh = self._tokens.issue(sub=user["id"], jti=rt_jti, typ=TYP_REFRESH, ttl=r_ttl, now=now)
        base = {"sub": user["id"], "issued_at": now, "ip": ip, "user_agent": user_agent, "family": family,
                "org8": org8, "role": role, "parent_jti": parent_jti, "kind": kind}
        async with self._control.tx():
            await self._control.record_session({**base, "jti": at_jti, "typ": TYP_ACCESS, "expires_at": now + a_ttl})
            await self._control.record_session({**base, "jti": rt_jti, "typ": TYP_REFRESH,
                                                "expires_at": now + r_ttl, "org8": None, "role": None})
        return {"access": access, "refresh": refresh, "csrf": csrf_for(self._s.capability_secret, access),
                "at_jti": at_jti, "rt_jti": rt_jti, "expires_at": now + a_ttl, "family": family}

    async def rotate(self, refresh_claims: Any, session: dict[str, Any], *, user: dict[str, Any],
                     org8: str | None, role: str | None, ip: str, user_agent: str) -> dict[str, Any]:
        """One-time-use refresh: the presenting jti is revoked as the new pair is written."""
        now = int(self._clock())
        minted = await self.mint(user=user, org8=org8, role=role, ip=ip, user_agent=user_agent)
        async with self._control.tx():
            await self._control.revoke_session(session["jti"], "rotated", now)
            # A refresh presented twice inside one tick is a theft signal: kill the family.
            if session.get("rotated_at"):
                await self._control.revoke_family(str(session.get("family") or ""), "reuse", now)
                log.warning("refresh reuse detected sub=%s", session.get("sub"))
        return minted

    async def revoke(self, jti: str, reason: str) -> None:
        await self._control.revoke_session(jti, reason, int(self._clock()))

    async def revoke_all(self, user_id: str, reason: str) -> int:
        return await self._control.revoke_user_sessions(user_id, reason, int(self._clock()))

    async def revoke_org(self, org8: str, reason: str) -> int:
        return await self._control.revoke_org_sessions(org8, reason, int(self._clock()))

    def cookie_headers(self, minted: dict[str, Any], *, max_age_access: int | None = None) -> list[str]:
        from app.core.security import cookie_header

        secure = self._s.cookie_secure
        a_ttl = int(max_age_access if max_age_access is not None else self._s.access_ttl_s)
        return [
            cookie_header(self._s.COOKIE_ACCESS, minted["access"], max_age=a_ttl, secure=secure),
            cookie_header(self._s.COOKIE_REFRESH, minted["refresh"], max_age=self._s.refresh_ttl_s, secure=secure),
            cookie_header(self._s.COOKIE_CSRF, minted["csrf"], max_age=self._s.refresh_ttl_s, secure=secure,
                          ),
        ]

    def clear_headers(self) -> list[str]:
        from app.core.security import cleared_cookie

        return [cleared_cookie(name, secure=self._s.cookie_secure)
                for name in (self._s.COOKIE_ACCESS, self._s.COOKIE_REFRESH, self._s.COOKIE_CSRF)]


def require_role(principal: Any, *roles: str) -> None:
    if principal.role not in roles:
        raise ApiError(403, ErrorCode.FORBIDDEN, "Your role in this organisation cannot perform this action.")


def effective_role(control_role: str | None, membership_role: str | None) -> str | None:
    """platform_admin is never a tenant role. Without a membership (or an impersonation grant)
    the admin has no handle at all — that is the whole point of the impersonation route."""
    if membership_role in ROLES_TENANT:
        return membership_role
    return None
