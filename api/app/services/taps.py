"""Tap Law: stage -> capability -> consume.

Ported in shape from the in-house staged-operation engine (`owner-auth.cjs:201-219`), with two
changes: the body is canonicalised before hashing (key order must not decide whether a send is
authorised) and the claim is a keyed row update rather than a separate table write, so a replay
cannot win the race against itself.

A capability proves *this exact body to this exact path* was approved by a named human within the
last 60 seconds. It is not a session, not a role, and not reusable.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any, Callable

from app.core.errors import ApiError, ErrorCode
from app.core.security import b64d, b64e, const_eq, new_id, sha256_hex
from app.services.redis_store import channel

CAPABILITY_TTL_S = 60
TAP_PATH_RE = re.compile(r"^/api/v1/[a-z0-9/_{}.-]{1,180}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9._-]{2,59}$")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def body_hash(body: Any) -> str:
    return sha256_hex(canonical_json(body if body is not None else {}))


class CapabilityEngine:
    def __init__(self, secret: str, *, ttl_s: int = CAPABILITY_TTL_S) -> None:
        if len(secret) < 32:
            raise ValueError("capability secret")
        self._secret = secret
        self._ttl = ttl_s
        self._clock = time.time

    # -- issue ----------------------------------------------------------------------------

    def issue(self, *, tap_id: str, method: str, path: str, action: str, body: Any,
              now: int | None = None) -> tuple[str, str]:
        """Returns (capability token, hash the tap row must store)."""
        if method != "POST" or not TAP_PATH_RE.fullmatch(path) or not ACTION_RE.fullmatch(action):
            raise ApiError(400, ErrorCode.INVALID_BODY, "That operation cannot be staged.")
        moment = int(now if now is not None else self._clock())
        digest = body_hash(body)
        payload = {"id": tap_id, "method": method, "path": path, "action": action, "hash": digest,
                   "iat": moment, "exp": moment + self._ttl}
        blob = b64e(canonical_json(payload).encode("utf-8"))
        return f"{blob}.{self._mac(blob)}", digest

    # -- verify -----------------------------------------------------------------------------

    def verify(self, token: str, *, tap_id: str, method: str, path: str, action: str, body: Any,
               now: int | None = None) -> dict[str, Any]:
        """Raises 403/409 on any mismatch. Never returns a partial claim."""
        moment = int(now if now is not None else self._clock())
        claims = self.decode(token, now=moment)
        if claims["id"] != tap_id or claims["method"] != method or claims["path"] != path:
            raise ApiError(409, ErrorCode.CAPABILITY_INVALID, "The capability does not match this operation.")
        if claims["action"] != action:
            raise ApiError(409, ErrorCode.CAPABILITY_INVALID, "The capability was issued for a different action.")
        if claims["hash"] != body_hash(body):
            # Same id, same path, different bytes: the owner approved something else.
            raise ApiError(409, ErrorCode.CAPABILITY_INVALID, "The approved payload changed.")
        if claims["exp"] <= moment:
            raise ApiError(403, ErrorCode.CAPABILITY_EXPIRED, "The capability expired; approve the action again.")
        return claims

    def decode(self, token: str, *, now: int | None = None) -> dict[str, Any]:
        if not isinstance(token, str) or not 20 < len(token) <= 2048:
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability is malformed.")
        blob, sep, signature = token.rpartition(".")
        if not sep or not re.fullmatch(r"[A-Za-z0-9_-]+", blob) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", signature):
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability is malformed.")
        if not const_eq(signature, self._mac(blob)):
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability signature was not accepted.")
        try:
            claims = json.loads(b64d(blob, limit=4096).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability payload is unreadable.") from exc
        if not isinstance(claims, dict) or set(claims) != {"id", "method", "path", "action", "hash", "iat", "exp"}:
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability claims are unexpected.")
        if not isinstance(claims["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", claims["id"]):
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability target is unexpected.")
        if not isinstance(claims["hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", claims["hash"]):
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability digest is unexpected.")
        iat, exp = claims.get("iat"), claims.get("exp")
        moment = int(now if now is not None else self._clock())
        if not isinstance(iat, int) or not isinstance(exp, int) or iat > moment + 5 or exp <= iat \
                or exp - iat > self._ttl:
            # A capability longer than the window is not a capability, it is a standing grant.
            raise ApiError(403, ErrorCode.CAPABILITY_INVALID, "Capability lifetime is not acceptable.")
        if exp <= moment:
            raise ApiError(403, ErrorCode.CAPABILITY_EXPIRED, "The capability expired; approve the action again.")
        return claims

    def _mac(self, blob: str) -> str:
        from hmac import new as hmac_new  # noqa: PLC0415
        from hashlib import sha256 as _sha  # noqa: PLC0415

        # `digestmod` must be the constructor (or a name), not an instance: hmac calls
        # `digestmod.new(...)` on a non-callable, and a hash object has no `.new`. Passing `_sha()`
        # made every `/taps/{id}/approve` answer 500 the moment a capability was actually minted.
        return b64e(hmac_new(self._secret.encode("utf-8"), f"capability|v1|{blob}".encode("utf-8"), _sha).digest())


def new_tap_id() -> str:
    return f"tap_{new_id()[:20]}"


def new_claim_token() -> str:
    return new_id().replace("-", "")[:32]


def random_state(hash_fn: Callable[[str], str] = sha256_hex, secret: str = "") -> str:
    """A 64-hex anti-forgery state for a provider handshake.

    Shaped by its two readers rather than by taste: `messaging_store.flow_by_token` only looks a flow up
    when the value satisfies `HEX64`, and `create_flow` derives `nonce_hash` from it separately, so this
    function's entire job is entropy of the right width. The secret is mixed in so a state minted by
    another instance is structurally foreign, not merely unknown.
    """
    return hash_fn(f"{secrets.token_hex(32)}|{secret or ''}")


# --------------------------------------------------------------------------------------
# the request-path flow: stage -> approve -> redeem
# --------------------------------------------------------------------------------------

CAPABILITY_HEADER = "x-kalki-capability"
# 60s is CONTRACT ?8.1 and the chk_tap_expiry ceiling is 900s: a staged tap
# must be approved inside a short window (the 3600s value violated the CHECK
# and every staging failed with a constraint error).
PENDING_TAP_TTL_S = 60
# Lanes that put a message in front of a human. The gateway never executes these itself: it hands
# the consumed capability to the worker, so "no send without a tap" and "no send from the API"
# are both true at the same time.
HUMAN_LANES = frozenset({"email", "official"})


async def stage(request: Any, svc: Any, repo: Any, *, actor: str, action: str, path: str, body: Any,
                lane: str, note: str = "") -> dict[str, Any]:
    """Record a pending tap. Nothing runs, nothing sends, nothing spends."""
    now = int(time.time())
    tap_id = new_tap_id()
    digest = body_hash(body)
    row = {"id": tap_id, "action": action, "method": "POST", "path": path, "lane": lane, "body_hash": digest,
           "body": body, "size": len(canonical_json(body)), "note": note[:400],
           "requested_by": actor, "created_at": now,
           "expires_at": now + PENDING_TAP_TTL_S}
    created = await repo.create_tap(row)
    await svc.audit.record(request, action="tap.stage", outcome="pending", target=tap_id,
                           actor=actor or None, org8=repo.org8,
                           meta={"lane": lane, "path": path, "hash": digest[:16]})
    await svc.pubsub.publish(channel(repo.org8, "tap_request"),
                             {"tap_id": tap_id, "action": action, "lane": lane, "at": now})
    return created if isinstance(created, dict) else row


async def redeem(request: Any, svc: Any, repo: Any, *, capability: str, action: str, path: str, body: Any,
                 tap: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify + single-use claim. Returns the approved tap row.

    Two independent locks: the HMAC capability (60 s, bound to id/method/path/action/body digest)
    and the row update that only fires while `status='approved' AND claim_token IS NULL`. A
    capability copied out of a log dies on the second one.
    """
    if not capability:
        raise ApiError(403, ErrorCode.TAP_REQUIRED, "This action needs an approved tap.")
    claims = svc.caps.decode(capability)
    if tap is None:
        tap = await repo.get_tap(str(claims["id"]))
    if tap is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Tap not found.")
    if str(tap.get("id")) != str(claims["id"]):
        # The caller loaded a row by path id; the capability names a different one. Refuse rather
        # than let one approved body authorise another tap's action.
        raise ApiError(409, ErrorCode.CAPABILITY_INVALID, "The capability does not match this operation.")
    svc.caps.verify(capability, tap_id=str(tap["id"]), method=str(tap.get("method") or "POST"),
                    path=path, action=action, body=body)
    if str(tap.get("status")) != "approved":
        raise ApiError(409, ErrorCode.CAPABILITY_USED, "That approval has already been used.")
    if not await repo.claim_tap(str(tap["id"]), new_claim_token()):
        # Lost the race: another redeem consumed it between the read and this update.
        raise ApiError(409, ErrorCode.CAPABILITY_USED, "That approval has already been used.")
    await svc.audit.record(request, action="tap.redeem", outcome="consumed", target=str(tap["id"]),
                           actor=str(tap.get("decided_by") or ""), org8=repo.org8,
                           meta={"action": action, "path": path})
    return {**tap, "status": "consumed"}


async def require_tap(request: Any, svc: Any, repo: Any, *, actor: str, action: str, path: str, body: Any,
                      lane: str = "manual", note: str = "") -> dict[str, Any] | None:
    """Gate for a spend/write endpoint. Returns the consumed tap, or raises 403 after staging one."""
    capability = (request.headers.get(CAPABILITY_HEADER) or "").strip()
    if not capability:
        tap = await stage(request, svc, repo, actor=actor, action=action, path=path, body=body, lane=lane,
                          note=note)
        raise ApiError(403, ErrorCode.TAP_REQUIRED,
                       "Nothing was run. The action is staged for approval; repeat it with the "
                       "capability header once a tap is approved.",
                       details={"tap_id": tap["id"]})
    return await redeem(request, svc, repo, capability=capability, action=action, path=path, body=body)

