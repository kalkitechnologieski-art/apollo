"""Sign-in, sign-up-as-request, sessions, MFA.

Two rules govern every handler here:

* No response may distinguish "no such account" from "wrong password" from "not approved yet".
  The body, the status and the work performed are identical in all three cases.
* Argon2id at m=65536 is ~200 ms of CPU on this box. It never runs on the event loop, and the
  unknown-identifier path still pays a full derivation so timing does not leak existence.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from app.core.audit import client_ip
from app.core.errors import ApiError, ErrorCode
from app.core.security import (b64e, hash_password, hash_token, new_id, normalize_code, password_policy,
                               recovery_codes, totp_valid, new_totp_secret, verify_password)
from app.deps import (PROFILE_ANON_ORIGIN, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, anonymous_mutation,
                      identity, profile, read_body, services_of)
from app.schemas.auth import (GenericAck, LoginOut, LoginRequest, MeOut, PasswordChangeRequest, PasswordResetRequest,
                              RefreshRequest,
                              RequestAccessOut, RequestAccessRequest, SessionOut, TotpEnrollRequest,
                              TotpVerifyRequest, VerifyEmailRequest)
from app.schemas.common import EMAIL_PATTERN
from app.services import mailer as templates
from app.services.session_service import KIND_USER, ROLES_TENANT, effective_role

log = logging.getLogger("kalki.auth")

router = APIRouter(prefix="/auth", tags=["auth"])

# One spelling of "is this an address", shared with the request models: the schema admits both cases
# so a typed capital never bounces, and this strict lowercase form runs after `.lower()` — the only
# place that decides whether an account can exist.
EMAIL_RE = re.compile(EMAIL_PATTERN)
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,39}$")
BAD_CREDS = "Sign-in was not accepted."
RESET_MESSAGE = "If that address is recognised, a single-use link has been sent."
TTL_VERIFY_S = 86_400


@router.post("/login", response_model=LoginOut, status_code=200,
             openapi_extra=profile(PROFILE_ANON_ORIGIN), dependencies=[Depends(anonymous_mutation)])
async def login(request: Request, response: Response, body: LoginRequest) -> LoginOut:
    svc = services_of(request)
    ip = client_ip(request)
    await _auth_ip_gate(request, ip)

    user = await _lookup(request, body.identifier)
    password_ok, needs_upgrade = await _verify_password_async(body.password, user)
    now = int(time.time())

    if user is None or not password_ok:
        # Identical shape, identical status, identical CPU spend on both branches.
        if user is not None:
            decision = await svc.limiter.account_failure(str(user["id"]))
            decision.raise_if_blocked(message=BAD_CREDS)
            await _audit(request, action="auth.login.failure", outcome="bad_credentials", ip=ip,
                         meta={"identifier_kind": "email" if "@" in body.identifier else "username"})
        raise ApiError(401, ErrorCode.UNAUTHENTICATED, BAD_CREDS)

    account = await svc.limiter.account(str(user["id"]))
    account.raise_if_blocked(message=BAD_CREDS)

    status = str(user.get("status"))
    if status != "active":
        await _audit(request, action="auth.login.blocked", outcome=status, ip=ip, actor=str(user["id"]))
        raise ApiError(401, ErrorCode.UNAUTHENTICATED, BAD_CREDS)

    if needs_upgrade:
        await _upgrade_envelope(request, user, body.password)

    role = str(user.get("role"))
    has_totp = bool(user.get("totp_sealed"))
    force_enroll = os.environ.get("KALKI_ENFORCE_FOUNDER_MFA", "0") == "1"
    needs_mfa = (has_totp or force_enroll) and (
        role in ("founder", "platform_admin") or await _org_role_is_founder(request, user)
    )
    mfa_verified = await _check_mfa(request, user, body.totp, body.recovery, requires=needs_mfa)
    if needs_mfa and not has_totp:
        # First login when strict enrollment is forced: no tenant handle, no role, 10-minute envelope.
        minted = await svc.sessions.mint(user=user, org8=None, role=None, ip=ip,
                                         user_agent=request.headers.get("user-agent", "")[:180],
                                         access_ttl=600)
        _emit_cookies(response, svc, minted)
        await _audit(request, action="auth.login.mfa_enrolment", outcome="mfa_required", ip=ip,
                     actor=str(user["id"]))
        return LoginOut(user=_user_out(user, mfa=False), orgs=[], csrf=minted["csrf"],
                        expires_at=minted["expires_at"], mfa_required=True)

    org8, org_role, _org_id = await _select_org(request, user, body.org)
    minted = await _mint(request, user=user, org8=org8, role=org_role, ip=ip)
    await svc.control.touch_login(str(user["id"]), now)
    await svc.limiter.account_success(str(user["id"]))
    _emit_cookies(response, svc, minted)
    await _audit(request, action="auth.login", outcome="ok", ip=ip, actor=str(user["id"]),
                 org8=org8, meta={"mfa": bool(mfa_verified), "org_selected": bool(org8)})
    return LoginOut(user=_user_out(user, mfa=bool(user.get("totp_verified_at"))),
                    orgs=await _org_list(request, user), csrf=minted["csrf"],
                    expires_at=minted["expires_at"], mfa_required=False)


@router.post("/refresh", response_model=GenericAck, status_code=200,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def refresh(request: Request, body: RefreshRequest, response: Response,
                  principal: Any = Depends(identity)) -> GenericAck:
    svc = services_of(request)
    raw_refresh = svc.tenancy.read_refresh_cookie(request)
    try:
        claims = svc.tokens.verify(raw_refresh, expect="refresh")
    except Exception as exc:
        _clear(request, svc)
        raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Session could not be renewed.") from exc
    row = await svc.control.get_session(claims.jti)
    if row is None or row.get("revoked_at") or int(row.get("expires_at") or 0) <= int(time.time()):
        _clear(request, svc)
        raise ApiError(401, ErrorCode.SESSION_EXPIRED, "Session could not be renewed.")
    if row.get("sub") != claims.sub or principal.user_id != claims.sub:
        _clear(request, svc)
        raise ApiError(401, ErrorCode.UNAUTHENTICATED, "Session could not be renewed.")
    if row.get("kind") == "impersonation":
        # A child session is deliberately short and non-renewable; exiting and re-entering is the
        # audited path, not an endless extension of an admin's reach into a tenant.
        raise ApiError(403, ErrorCode.FORBIDDEN, "An impersonated session cannot be renewed.")

    org8, org_role, _ = await _select_org(request, principal.user, body.org)
    minted = await svc.sessions.rotate(claims, row, user=principal.user, org8=org8, role=org_role,
                                       ip=client_ip(request), user_agent=request.headers.get("user-agent", "")[:180])
    _emit_cookies(response, svc, minted)
    await _audit(request, action="auth.refresh", outcome="ok", actor=principal.user_id, org8=org8,
                 meta={"family": minted["family"]})
    return GenericAck(ok=True, message="Session renewed.")


@router.post("/logout", response_model=GenericAck, status_code=200,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def logout(request: Request, response: Response, principal: Any = Depends(identity)) -> GenericAck:
    svc = services_of(request)
    now = int(time.time())
    async with svc.control.tx():
        # Family revoke kills the access token, its refresh token and any child impersonation in
        # one statement; revoking only the presented jti would leave the refresh alive for a week.
        await svc.control.revoke_family(str(principal.session.get("family") or principal.jti), "logout", now)
        await svc.control.revoke_session(principal.jti, "logout", now)
    response.headers["Cache-Control"] = "no-store"
    for header in svc.sessions.clear_headers():
        response.headers.append("set-cookie", header)
    await _audit(request, action="auth.logout", outcome="ok", actor=principal.user_id, org8=principal.org8,
                 meta={"kind": principal.kind})
    return GenericAck(ok=True, message="Signed out.")


@router.get("/me", response_model=MeOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def me(request: Request, principal: Any = Depends(identity)) -> MeOut:
    svc = services_of(request)
    memberships = await svc.control.memberships(principal.user_id)
    org = principal.org or {}
    return MeOut(user_id=principal.user_id, email=str(principal.user.get("email", "")),
                 display_name=str(principal.user.get("display_name", "")),
                 status=str(principal.user.get("status", "")), control_role=principal.control_role,
                 org8=principal.org8, org_name=str(org.get("name", "")) or None, role=principal.role or None,
                 mfa=bool(principal.user.get("totp_verified_at")), mfa_pending=principal.mfa_pending,
                 memberships=[{"org_id": str(m.get("org_id")), "org8": str(m.get("org8") or ""),
                               "role": str(m.get("role")), "status": str(m.get("status"))} for m in memberships],
                 csrf_hint_length=22)


@router.get("/sessions", response_model=list[SessionOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_sessions(request: Request, principal: Any = Depends(identity)) -> list[SessionOut]:
    svc = services_of(request)
    rows = await svc.control.list_sessions(principal.user_id)
    now = int(time.time())
    out: list[SessionOut] = []
    for row in rows:
        if row.get("revoked_at") or int(row.get("expires_at") or 0) <= now:
            continue
        out.append(SessionOut(jti=str(row["jti"]), kind=str(row.get("kind") or "user"),
                              org8=(str(row["org8"]) if row.get("org8") else None),
                              role=(str(row["role"]) if row.get("role") else None),
                              issued_at=int(row.get("issued_at") or 0), expires_at=int(row.get("expires_at") or 0),
                              current=str(row["jti"]) == principal.jti,
                              parent_jti=(str(row["parent_jti"]) if row.get("parent_jti") else None)))
    return out


@router.delete("/sessions/{jti}", response_model=GenericAck, status_code=200,
               openapi_extra=profile(PROFILE_SESSION_CSRF))
async def revoke_session(request: Request, jti: str, principal: Any = Depends(identity)) -> GenericAck:
    svc = services_of(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", jti):
        raise ApiError(404, ErrorCode.NOT_FOUND, "Session not found.")
    row = await svc.control.get_session(jti)
    if row is None or str(row.get("sub")) != principal.user_id:
        # Someone else's jti is simply not here; the response must not confirm it exists.
        raise ApiError(404, ErrorCode.NOT_FOUND, "Session not found.")
    await svc.control.revoke_session(jti, "user_revoked", int(time.time()))
    await _audit(request, action="auth.session.revoke", actor=principal.user_id, target=jti)
    return GenericAck(ok=True, message="Session ended.")


# --------------------------------------------------------------------------------------
# sign-up as a request, never as a grant
# --------------------------------------------------------------------------------------

@router.post("/request-access", response_model=RequestAccessOut, status_code=202,
             openapi_extra=profile(PROFILE_ANON_ORIGIN), dependencies=[Depends(anonymous_mutation)])
async def request_access(request: Request, body: RequestAccessRequest) -> RequestAccessOut:
    svc = services_of(request)
    ip = client_ip(request)
    email = str(body.email).lower()
    domain = email.split("@", 1)[-1]

    await _gate(request, svc.limiter.request_access_ip(ip), message="Too many access requests from this address.")
    await _gate(request, svc.limiter.request_access_domain(domain), message="Too many requests for this domain.")
    since = int(time.time()) - 86_400
    if await svc.control.request_count(domain=domain, since=since) >= 3:
        return RequestAccessOut()

    reason = password_policy(body.password, svc.breach)
    if reason:
        # Password quality is the one thing we may say: it does not reveal whether the address exists.
        raise ApiError(422, ErrorCode.PASSWORD_WEAK, "That password is not strong enough for this console.",
                       details={"reason": reason})
    if not EMAIL_RE.fullmatch(email) or not _name_ok(body.org_name) or not _name_ok(body.display_name):
        raise ApiError(422, ErrorCode.INVALID_BODY, "Check the details and try again.")

    existing = await svc.control.find_user_by_email(email)
    if existing is not None:
        # Existing address: same answer, nothing written, mail not re-sent more than hourly.
        await _maybe_resend_verification(request, existing, email)
        return RequestAccessOut()

    org_id, request_id, user_id = new_id(), new_id(), new_id()
    org8 = svc.org8_for(org_id)
    envelope = await asyncio.to_thread(hash_password, body.password)
    verify_token = new_id().replace("-", "") + new_id().replace("-", "")
    async with svc.control.tx():
        # The org row is created here, *pending*, for two reasons. `fk_invites_org` and
        # `fk_memberships_org` both point at `orgs`, so writing the founder's verification invite and
        # their membership against a merely-minted uuid fails with a 1452 and the whole transaction — the
        # self-serve funnel could not complete a single signup without it. And `chk_orgs_approval` wants
        # approval evidence for anything but `pending`, which is exactly the state a request leaves the
        # tenant in for an admin to act on.
        await svc.control.create_org_request({"id": request_id, "email": email, "org_name": body.org_name,
                                              "display_name": body.display_name, "ip": ip, "domain": domain,
                                              "note": body.note, "created_at": int(time.time())})
        await svc.control.create_org({"id": org_id, "org8": org8, "name": body.org_name})
        await svc.control.create_user({"id": user_id, "email": email, "username": _username_from(email),
                                       "display_name": body.display_name, "pw_envelope": envelope,
                                       "status": "pending", "role": "founder", "created_at": int(time.time()),
                                       "org_id": org_id, "org8": org8, "requested_by": user_id,
                                       "org_name": body.org_name})
        # `pending`, not `active`: a founder of an unapproved org has an account and no tenant to work in.
        await svc.control.add_membership({"org_id": org_id, "user_id": user_id, "org8": org8,
                                          "role": "founder", "status": "pending", "created_by": user_id})
        await svc.control.create_invite({"id": new_id(), "token_hash": hash_token(verify_token), "org_id": org_id,
                                         "email": email, "role": "founder", "invited_by": user_id,
                                         "expires_at": int(time.time()) + TTL_VERIFY_S,
                                         "created_at": int(time.time())})
    link = f"https://app.kalki.intelligence/in/v1/auth/verify?token={verify_token}"
    subject, text = templates.verification_message(display_name=body.display_name, link=link)
    await svc.mailer.send(to=email, subject=subject, text=text)
    await _audit(request, action="auth.request_access", outcome="pending", ip=ip, actor=user_id,
                 meta={"domain": domain, "request_id": request_id})
    return RequestAccessOut()


@router.post("/verify-email", response_model=GenericAck, status_code=200,
             openapi_extra=profile(PROFILE_ANON_ORIGIN), dependencies=[Depends(anonymous_mutation)])
async def verify_email(request: Request, body: VerifyEmailRequest) -> GenericAck:
    svc = services_of(request)
    won = await svc.control.consume_invite(hash_token(body.token), int(time.time()), purposes=("verify",))
    await _audit(request, action="auth.verify_email", outcome="ok" if won else "unknown",
                 meta={"claimed": bool(won)})
    if won is not None:
        user = await svc.control.find_user_by_email(str(won["email_lc"]))
        if user is not None:
            await svc.control.set_email_verified(str(user["id"]), int(time.time()))
    # One sentence either way: a bad, used or expired token says exactly what a good one says.
    return GenericAck(ok=True, message="If the link was valid, the address is now confirmed.")


@router.post("/password-reset", response_model=GenericAck, status_code=200,
             openapi_extra=profile(PROFILE_ANON_ORIGIN), dependencies=[Depends(anonymous_mutation)])
async def password_reset(request: Request, body: PasswordResetRequest) -> GenericAck:
    """Two phases, one answer. The caller can never tell which phase ran or whether the address exists."""
    svc = services_of(request)
    now = int(time.time())
    if body.token and body.new_password:
        won = await svc.control.consume_invite(hash_token(body.token), now, purposes=("reset",))
        if won is not None:
            user = await svc.control.find_user_by_email(str(won["email_lc"]))
            if user is not None:
                reason = password_policy(body.new_password, svc.breach)
                if not reason:
                    envelope = await asyncio.to_thread(hash_password, body.new_password)
                    async with svc.control.tx():
                        await svc.control.set_password(str(user["id"]), envelope)
                        # CONTRACT §3: a password change revokes every live session, no exceptions.
                        await svc.sessions.revoke_all(str(user["id"]), "password-change")
                    await _audit(request, action="auth.password_reset", outcome="ok", actor=str(user["id"]))
        return GenericAck(ok=True, message=RESET_MESSAGE)

    if body.email:
        email = str(body.email).lower()
        await _auth_ip_gate(request, client_ip(request))
        user = await svc.control.find_user_by_email(email)
        if user is not None:
            token = new_id().replace("-", "") + new_id().replace("-", "")
            await svc.control.create_invite({"id": new_id(), "token_hash": hash_token(token), "org_id": "",
                                             "email": email, "role": "reset", "invited_by": str(user["id"]),
                                             "expires_at": now + 1800, "created_at": now})
            subject, text = templates.reset_message(
                link=f"https://app.kalki.intelligence/in/v1/auth/reset?token={token}")
            await svc.mailer.send(to=email, subject=subject, text=text)
        await _audit(request, action="auth.password_reset.request", outcome="sent")
        return GenericAck(ok=True, message=RESET_MESSAGE)

    raise ApiError(422, ErrorCode.INVALID_BODY, "Nothing to do: provide an address or a token and a new password.")


# --------------------------------------------------------------------------------------
# MFA
# --------------------------------------------------------------------------------------

@router.post("/totp/enroll", response_model=dict, status_code=201,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def totp_enroll(request: Request, body: TotpEnrollRequest,
                      principal: Any = Depends(identity)) -> dict[str, Any]:
    svc = services_of(request)
    user = principal.user
    password_ok, _upgrade = await _verify_password_async(body.password, user)
    if not password_ok:
        await svc.limiter.account_failure(principal.user_id)
        raise ApiError(401, ErrorCode.UNAUTHENTICATED, BAD_CREDS)
    secret = new_totp_secret()
    sealed = svc.vault.seal_totp(user_id=principal.user_id, secret=secret)
    await svc.control.set_totp(principal.user_id, sealed, None)
    codes = recovery_codes(10)
    await svc.control.replace_recovery_codes(principal.user_id, svc.vault.seal_recovery_bundle(
        user_id=principal.user_id, codes=codes))
    await _audit(request, action="auth.totp.enroll", actor=principal.user_id, org8=principal.org8)
    label = str(user.get("email") or principal.user_id)
    return {"secret": secret, "otpauth": f"otpauth://totp/KALKI%20OS:{label}?secret={secret}&issuer=KALKI%20OS",
            "recovery_codes": codes, "window": 1, "algorithm": "sha1", "digits": 6, "period": 30,
            "note": "Recovery codes are shown once. Enrolment completes when you verify a code."}


@router.post("/totp/verify", response_model=GenericAck, status_code=200,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def totp_verify(request: Request, response: Response, body: TotpVerifyRequest,
                      principal: Any = Depends(identity)) -> GenericAck:
    """Confirms the enrolment, or clears a login challenge. Either way the session is re-minted:
    a privilege change never edits a live session in place."""
    svc = services_of(request)
    user = principal.user
    secret = svc.vault.open_totp(user) if user.get("totp_sealed") else None
    ok = bool(secret and totp_valid(secret, body.code))
    if not ok and body.recovery:
        ok = await _consume_recovery(request, principal.user_id, body.recovery)
    if not ok:
        decision = await svc.limiter.account_failure(principal.user_id)
        decision.raise_if_blocked(message="Too many attempts.")
        raise ApiError(401, ErrorCode.MFA_INVALID, "That code was not accepted.")
    now = int(time.time())
    await svc.control.set_totp(principal.user_id, user.get("totp_sealed"), now)
    minted = await svc.sessions.mint(user=user, org8=principal.org8, role=principal.role,
                                     ip=client_ip(request), user_agent=request.headers.get("user-agent", ""))
    await svc.control.revoke_session(principal.jti, "mfa-upgrade", now)
    _emit_cookies(response, svc, minted)
    await _audit(request, action="auth.totp.verify", actor=principal.user_id, org8=principal.org8,
                 meta={"via_recovery": bool(body.recovery)})
    return GenericAck(ok=True, message="Multi-factor is active for this session.")


@router.post("/password", response_model=GenericAck, status_code=200,
             openapi_extra=profile(PROFILE_SESSION_CSRF))
async def change_password(request: Request, response: Response, body: PasswordChangeRequest,
                          principal: Any = Depends(identity)) -> GenericAck:
    """Rotation is the whole point of this route; the new password is only the excuse."""
    svc = services_of(request)
    ok, _upgrade = await _verify_password_async(body.current, principal.user)
    if not ok:
        decision = await svc.limiter.account_failure(principal.user_id)
        decision.raise_if_blocked(message=BAD_CREDS)
        await _audit(request, action="auth.password.change", outcome="bad_current", actor=principal.user_id)
        raise ApiError(401, ErrorCode.UNAUTHENTICATED, BAD_CREDS)
    reason = password_policy(body.new, svc.breach)
    if reason:
        raise ApiError(422, ErrorCode.PASSWORD_WEAK, "That password is not strong enough for this console.",
                       details={"reason": reason})
    envelope = await asyncio.to_thread(hash_password, body.new)
    now = int(time.time())
    async with svc.control.tx():
        await svc.control.set_password(principal.user_id, envelope)
        # Every session of this account, not just this family: a stolen refresh token sitting in
        # another browser must die with the old password.
        await svc.sessions.revoke_all(principal.user_id, "password-change")
    response.headers["Cache-Control"] = "no-store"
    for header in svc.sessions.clear_headers():
        response.headers.append("set-cookie", header)
    await _audit(request, action="auth.password.change", outcome="ok", actor=principal.user_id,
                 org8=principal.org8, meta={"sessions_revoked": True})
    return GenericAck(ok=True, message="Password changed. Every session, including this one, signed out.")


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------

def _name_ok(value: str) -> bool:
    return bool(value) and 2 <= len(value.strip()) <= 120 and "\n" not in value


def _username_from(email: str) -> str:
    head = re.sub(r"[^a-z0-9._-]", "", email.split("@", 1)[0])[:32] or "member"
    return head if USERNAME_RE.fullmatch(head) else (head + "000")[:40]


async def _lookup(request: Request, identifier: str) -> dict[str, Any] | None:
    """Sign-in is by address only.

    A non-address identifier returns None *after* the caller has paid a full Argon2 derivation
    against the synthetic envelope, so "that is not a username" and "no such account" are not
    distinguishable by response, status or duration.
    """
    svc = services_of(request)
    value = identifier.strip().lower()
    if "@" in value:
        return await svc.control.find_user_by_email(value)
    return None


# Verifying a nonexistent account must cost exactly what verifying a real one costs, so the
# missing-row branch derives against this envelope instead of skipping the work.
SYNTHETIC_ENVELOPE = "argon2id$" + b64e(bytes(16)) + "$" + b64e(bytes(32))


async def _verify_password_async(password: str, user: dict[str, Any] | None) -> tuple[bool, bool]:
    """Returns (ok, needs_upgrade). Full derivation cost on every branch."""
    # `pw_envelope`, the column `USER_COLUMNS` selects and `_shape_user` passes through untouched. Reading
    # a prettier alias here yields "" for every real account, which fails closed as a wrong password and
    # quietly inverts the constant-cost rule below: a known address would skip argon2 and cost *less*.
    envelope = str(user.get("pw_envelope") or "") if user else SYNTHETIC_ENVELOPE
    check = await asyncio.to_thread(verify_password, password, envelope)
    return check.ok, (check.ok and check.upgrade)


async def _upgrade_envelope(request: Request, user: dict[str, Any], password: str) -> None:
    """Legacy hash verified: rewrite it while the plaintext is legitimately in hand."""
    svc = services_of(request)
    envelope = await asyncio.to_thread(hash_password, password)
    await svc.control.set_password(str(user["id"]), envelope)


async def _org_role_is_founder(request: Request, user: dict[str, Any]) -> bool:
    svc = services_of(request)
    for membership in await svc.control.memberships(str(user["id"])):
        if str(membership.get("status")) == "active" and str(membership.get("role")) == "founder":
            return True
    return False


async def _check_mfa(request: Request, user: dict[str, Any], code: str | None, recovery: str | None,
                     *, requires: bool) -> bool:
    if not requires:
        return False
    if not user.get("totp_sealed"):
        return False
    svc = services_of(request)
    secret = svc.vault.open_totp(user)
    if code and totp_valid(secret, code):
        return True
    if recovery:
        return await _consume_recovery(request, str(user["id"]), recovery)
    raise ApiError(401, ErrorCode.MFA_REQUIRED, "A multi-factor code is required for this account.")


async def _consume_recovery(request: Request, user_id: str, code: str) -> bool:
    svc = services_of(request)
    digest = svc.vault.code_hash(user_id=user_id, code=normalize_code(code))
    # The control store owns the row lock; the vault owns the crypto. Handing it the two
    # bundle operations keeps the plaintext out of the repository and makes the burn atomic.
    return await svc.control.claim_recovery_code(
        user_id, digest,
        open_bundle=lambda sealed: svc.vault.open_recovery_bundle(sealed, user_id=user_id),
        seal_bundle=lambda kept: svc.vault.seal_recovery_hashes(user_id=user_id, hashes=kept),
    )


async def _select_org(request: Request, user: dict[str, Any], wanted: str | None) -> tuple[str | None, str | None, str | None]:
    """The org a session is bound to is chosen here, from memberships only."""
    svc = services_of(request)
    memberships = [m for m in await svc.control.memberships(str(user["id"])) if str(m.get("status")) == "active"]
    orgs = [m for m in memberships if await _org_active(request, str(m["org_id"]))]
    chosen: dict[str, Any] | None = None
    if wanted:
        chosen = next((m for m in orgs if str(m["org_id"]).lower() == wanted.lower()), None)
        if chosen is None:
            # A member-of-nothing org id is refused before any tenant handle exists.
            raise ApiError(403, ErrorCode.NO_ACTIVE_ORG, "You are not an active member of that organisation.")
    elif orgs:
        chosen = orgs[0]
    if chosen is None:
        if str(user.get("role")) == "platform_admin":
            return None, None, None
        raise ApiError(403, ErrorCode.NO_ACTIVE_ORG, "This account has no active organisation.")
    org = await svc.control.get_org(str(chosen["org_id"]))
    return str((org or {}).get("org8") or ""), effective_role(str(user.get("role")), str(chosen.get("role"))), \
        str(chosen["org_id"])


async def _org_active(request: Request, org_id: str) -> bool:
    svc = services_of(request)
    org = await svc.control.get_org(org_id)
    return bool(org and org.get("status") == "active")


async def _org_list(request: Request, user: dict[str, Any]) -> list[dict[str, str]]:
    svc = services_of(request)
    out: list[dict[str, str]] = []
    for membership in await svc.control.memberships(str(user["id"])):
        if str(membership.get("status")) != "active":
            continue
        org = await svc.control.get_org(str(membership["org_id"]))
        if org:
            out.append({"org_id": str(org["id"]), "org8": str(org.get("org8", "")), "name": str(org.get("name", "")),
                        "role": str(membership.get("role", "")), "status": str(org.get("status", ""))})
    return out


def _user_out(user: dict[str, Any], *, mfa: bool) -> dict[str, Any]:
    return {"id": str(user.get("id")), "email": str(user.get("email", "")),
            "display_name": str(user.get("display_name", "")), "role": str(user.get("role", "")),
            "status": str(user.get("status", "")), "mfa": mfa}


async def _mint(request: Request, *, user: dict[str, Any], org8: str | None, role: str | None,
                ip: str) -> dict[str, Any]:
    svc = services_of(request)
    return await svc.sessions.mint(user=user, org8=org8, role=role, ip=ip,
                                  user_agent=request.headers.get("user-agent", "")[:180], kind=KIND_USER)


def _emit_cookies(response: Response, svc: Any, minted: dict[str, Any]) -> None:
    response.headers["Cache-Control"] = "no-store"
    for header in svc.sessions.cookie_headers(minted):
        response.headers.append("set-cookie", header)


def _clear(request: Request, svc: Any) -> None:
    from app.core.errors import CLEAR_COOKIE_STATE

    setattr(request.state, CLEAR_COOKIE_STATE, svc.sessions.clear_headers())


async def _auth_ip_gate(request: Request, ip: str) -> None:
    svc = services_of(request)
    decision = await svc.limiter.auth_ip(ip)
    decision.raise_if_blocked(message="Too many sign-in attempts from this address.")


async def _gate(request: Request, decision: Any, *, message: str) -> None:
    decision.raise_if_blocked(message=message)


async def _maybe_resend_verification(request: Request, user: dict[str, Any], email: str) -> None:
    svc = services_of(request)
    if user.get("email_verified_at"):
        return
    if await svc.control.window_count(f"mail|{user['id']}|verify", 3600, int(time.time())) >= 1:
        return
    token = new_id().replace("-", "") + new_id().replace("-", "")
    await svc.control.create_invite({"id": new_id(), "token_hash": hash_token(token), "org_id": "",
                                     "email": email, "role": "verify", "invited_by": str(user["id"]),
                                     "expires_at": int(time.time()) + TTL_VERIFY_S, "created_at": int(time.time())})
    subject, text = templates.verification_message(display_name=str(user.get("display_name", "")),
                                                  link=f"https://app.kalki.intelligence/in/v1/auth/verify?token={token}")
    await svc.mailer.send(to=email, subject=subject, text=text)


async def _audit(request: Request, *, action: str, outcome: str = "ok", actor: str | None = None,
                 org8: str | None = None, target: str = "", ip: str = "", meta: dict[str, Any] | None = None) -> None:
    svc = services_of(request)
    await svc.audit.record(request, action=action, outcome=outcome, actor=actor, org8=org8, target=target,
                           meta=meta or ({"ip": ip} if ip else None))
