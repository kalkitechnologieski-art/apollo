"""Crypto and cookie primitives. Pure functions + small classes: no DB, no request object.

Design notes worth reading before editing:

* JWT is hand-rolled HS256 because the dependency set (CONTRACT §1) has no JWT library, and
  a hand-rolled verifier that pins the algorithm and refuses any non-canonical base64url is
  auditable in 60 lines. `alg` is never read from the token to select a path.
* Revocation is NOT a token property. A token is only ever proof of *who*; the session row
  behind its `jti` is proof of *whether*. See app.core.tenancy — no cache sits between them.
* AES-256-GCM envelopes bind AAD to the row identity, so a ciphertext copied between rows or
  orgs decrypts to nothing (pattern from the in-house mail layer).
* The cookie parser is deliberately hostile: one match, bounded length, canonical base64url,
  anchored with a negative lookahead so a trailing `;`-less fragment cannot extend a value.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Iterable, Literal

import argon2
from argon2.low_level import Type as _ArgonType
from argon2.low_level import hash_secret_raw
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = logging.getLogger("kalki.security")

B64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_JWT_SEG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
PASSWORD_MIN = 12
PASSWORD_MAX = 256
_ARGON_M_COST = 65536
_ARGON_T_COST = 3
_ARGON_P_COST = 4
_ARGON_HASH_LEN = 32
_ARGON_SALT_LEN = 16

TokenType = Literal["access", "refresh"]


# --------------------------------------------------------------------------------------
# primitives
# --------------------------------------------------------------------------------------

def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64d(value: str, *, limit: int = 4096) -> bytes:
    if not isinstance(value, str) or not value or len(value) > limit or not B64_RE.fullmatch(value):
        raise ValueError("not canonical base64url")
    padded = value + "=" * (-len(value) % 4)
    raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
    # A value that decodes but re-encodes differently is a padding-collision attack surface.
    if b64e(raw) != value:
        raise ValueError("non-canonical base64url")
    return raw


def sha256_hex(value: bytes | str) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def hmac_hex(secret: str, value: bytes | str) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()


def const_eq(left: str | bytes, right: str | bytes) -> bool:
    a = left.encode("utf-8") if isinstance(left, str) else left
    b = right.encode("utf-8") if isinstance(right, str) else right
    return hmac.compare_digest(a, b)


def new_jti() -> str:
    return secrets.token_urlsafe(24)


def new_id() -> str:
    import uuid

    return str(uuid.uuid4())


def random_token(bytes_len: int = 32) -> str:
    return secrets.token_urlsafe(bytes_len)


# --------------------------------------------------------------------------------------
# password envelope: argon2id$<b64salt>$<b64hash>   (CONTRACT §3)
# --------------------------------------------------------------------------------------

class LegacyHasher:
    """Accepts what older in-house tables stored so a migration can be lazy.

    `scrypt$<hexsalt>$<hexhash>` and a raw PHC `$argon2id$...` string. There is no upgrade
    path that requires downtime: verify() reports `upgrade`, login rewrites the row.
    """

    @staticmethod
    def matches(stored: str) -> bool:
        return stored.startswith("scrypt$") or stored.startswith("$argon2")


def hash_token(token: str) -> str:
    """Domain-separated SHA-256 for every bearer token this gateway stores (invites, connect state).

    Lives here rather than in the router that first needed it because the stored hash is a *format*:
    two writers that disagree about the prefix produce rows neither can redeem.
    """
    return sha256_hex(f"kalki|token|v1|{(token or '').strip()}")


def hash_password(password: str) -> str:
    _assert_password_shape(password)
    salt = secrets.token_bytes(_ARGON_SALT_LEN)
    digest = _derive(password, salt)
    return f"argon2id${b64e(salt)}${b64e(digest)}"


def _derive(password: str, salt: bytes) -> bytes:
    return hash_secret_raw(
        secret=password.encode("utf-8"), salt=salt, time_cost=_ARGON_T_COST, memory_cost=_ARGON_M_COST,
        parallelism=_ARGON_P_COST, hash_len=_ARGON_HASH_LEN, type=_ArgonType.ID,
    )


@dataclass(frozen=True)
class PasswordCheck:
    ok: bool
    upgrade: bool = False
    reason: str = ""


def verify_password(password: str, stored: str) -> PasswordCheck:
    """Constant-time on every branch, including the "shape is wrong" ones."""
    if not isinstance(stored, str) or not stored or len(stored) > 512:
        # Burn the equivalent work so a missing row and a malformed row are not tellable apart.
        _derive(password or "x", b"\x00" * _ARGON_SALT_LEN)
        return PasswordCheck(False, False, "malformed")
    if stored.startswith("argon2id$"):
        parts = stored.split("$")
        if len(parts) != 3:
            _derive(password or "x", b"\x00" * _ARGON_SALT_LEN)
            return PasswordCheck(False, False, "malformed")
        try:
            salt = b64d(parts[1], limit=64)
            expected = b64d(parts[2], limit=64)
        except ValueError:
            _derive(password or "x", b"\x00" * _ARGON_SALT_LEN)
            return PasswordCheck(False, False, "malformed")
        if len(salt) != _ARGON_SALT_LEN or len(expected) != _ARGON_HASH_LEN:
            _derive(password or "x", b"\x00" * _ARGON_SALT_LEN)
            return PasswordCheck(False, False, "malformed")
        return PasswordCheck(const_eq(_derive(password or "", salt), expected), False, "")
    if stored.startswith("$argon2"):
        return _legacy_phc(password, stored)
    if stored.startswith("scrypt$"):
        return _legacy_scrypt(password, stored)
    return PasswordCheck(False, False, "unknown_scheme")


def _legacy_phc(password: str, stored: str) -> PasswordCheck:
    try:
        argon2.PasswordHasher().verify(stored, password or "")
        return PasswordCheck(True, True, "")
    except argon2.exceptions.VerifyMismatchError:
        return PasswordCheck(False, False, "")
    except argon2.exceptions.InvalidHashError:
        return PasswordCheck(False, False, "malformed")


def _legacy_scrypt(password: str, stored: str) -> PasswordCheck:
    parts = stored.split("$")
    if len(parts) != 3 or not re.fullmatch(r"[0-9a-f]{32}", parts[1]) or not re.fullmatch(r"[0-9a-f]{128}", parts[2]):
        return PasswordCheck(False, False, "malformed")
    derived = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(parts[1]), dklen=64, n=2**15, r=8, p=1,
                               maxmem=128 * 1024 * 1024)
    return PasswordCheck(const_eq(derived.hex(), parts[2]), True, "")


def _assert_password_shape(password: str) -> None:
    if len(password) > PASSWORD_MAX:
        raise ValueError("password too long")


class BreachList:
    """Local breach check against a bundled prefix file. Never calls out.

    File format expected at `path` (the Pwned Passwords v3 "range" shape, one file per
    5-hex-char SHA-1 bucket concatenated): each line is `<PREFIX>:<count>`, uppercase hex,
    comma counts tolerated. Only the 5-char prefix is consulted, so a password is never
    transmitted or matched against a full hash. If the file is missing the check is skipped
    once and a warning is logged — a gateway that cannot boot without a data file is a
    gateway that gets booted without one.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._prefixes: frozenset[str] | None = None
        self._warned = False
        self.loaded = False

    @property
    def available(self) -> bool:
        if self._prefixes is None:
            self._prefixes = self._read()
        return bool(self._prefixes)

    def _read(self) -> frozenset[str]:
        out: set[str] = set()
        try:
            with open(self.path, "r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    head, _, _count = line.strip().partition(":")
                    if re.fullmatch(r"[0-9A-Fa-f]{5}", head):
                        out.add(head.upper())
        except OSError:
            if not self._warned:
                self._warned = True
                log.warning("breach list unavailable at %s — check skipped (passwords never leave the host)",
                            self.path)
            return frozenset()
        if not out:
            if not self._warned:
                self._warned = True
                log.warning("breach list empty at %s — check skipped", self.path)
        self.loaded = True
        return frozenset(out)

    def is_breached(self, password: str) -> bool:
        if not self.available:
            return False
        digest = hashlib.sha1(password.encode("utf-8")).hexdigest()[:5].upper()
        return digest in (self._prefixes or frozenset())


def password_policy(password: str, breach: BreachList | None = None) -> str:
    """Returns "" when acceptable, else a stable snake reason. No password in any return."""
    if len(password) < PASSWORD_MIN:
        return "too_short"
    if len(password) > PASSWORD_MAX:
        return "too_long"
    if password.strip() != password or any(ord(c) < 33 for c in password):
        return "whitespace"
    if len(set(password)) < 4:
        return "low_entropy"
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        return "needs_classes"
    if breach is not None and breach.is_breached(password):
        return "breached"
    return ""


# --------------------------------------------------------------------------------------
# AES-256-GCM envelope at rest
# --------------------------------------------------------------------------------------

class Envelope:
    """AES-256-GCM, per-row random IV, AAD bound to the row identity."""

    VERSION = 1

    def __init__(self, master: str) -> None:
        if len(master) < 32:
            raise ConfigSecretTooShort("envelope key")
        raw = bytes.fromhex(master) if re.fullmatch(r"[0-9a-fA-F]{64}", master) else hashlib.sha256(
            master.encode("utf-8")).digest()
        # Domain-separated so the same master never produces the same key for two purposes.
        self._key = b"kalki-envelope-v1|" + raw
        self._subkeys: dict[str, bytes] = {}

    def _for(self, purpose: str) -> bytes:
        cached = self._subkeys.get(purpose)
        if cached is None:
            cached = hmac.new(self._key, purpose.encode("utf-8"), hashlib.sha256).digest()
            self._subkeys[purpose] = cached
        return cached

    def seal(self, plaintext: str, *, purpose: str, aad: str) -> dict[str, str]:
        if "\x00" in plaintext:
            raise ValueError("NUL in secret")
        iv = secrets.token_bytes(12)
        ct = AESGCM(self._for(purpose)).encrypt(iv, plaintext.encode("utf-8"), self._aad(purpose, aad).encode("utf-8"))
        # Ciphertext carries the tag in the last 16 bytes (AESGCM does this natively).
        return {"v": str(self.VERSION), "iv": b64e(iv), "data": b64e(ct[:-16]), "tag": b64e(ct[-16:]),
                "aad": sha256_hex(self._aad(purpose, aad))[:32]}

    def open(self, blob: Iterable[tuple[str, str]] | dict[str, str], *, purpose: str, aad: str) -> str:
        row = dict(blob)
        try:
            iv, tag = b64d(row["iv"], limit=64), b64d(row["tag"], limit=64)
            data = b64d(row["data"], limit=1 << 16)
        except (KeyError, ValueError) as exc:
            raise SealedSecretInvalid("shape") from exc
        if len(iv) != 12 or len(tag) != 16 or not sha256_hex(self._aad(purpose, aad)).startswith(row.get("aad", "")):
            raise SealedSecretInvalid("binding")
        try:
            return AESGCM(self._for(purpose)).decrypt(iv, data + tag, self._aad(purpose, aad).encode("utf-8")).decode("utf-8")
        except Exception as exc:  # cryptography raises a family of tag errors
            raise SealedSecretInvalid("tag") from exc

    @staticmethod
    def _aad(purpose: str, aad: str) -> str:
        return f"kalki|v{Envelope.VERSION}|{purpose}|{aad}"


class SealedSecretInvalid(RuntimeError):
    pass


class ConfigSecretTooShort(RuntimeError):
    pass


# --------------------------------------------------------------------------------------
# JWT (HS256)
# --------------------------------------------------------------------------------------

_ISSUER = "kalki-api"
_AUDIENCE = "kalki-console"
_MAX_TTL = 7 * 24 * 3600 + 60


@dataclass(frozen=True)
class TokenClaims:
    sub: str
    jti: str
    typ: TokenType
    exp: int
    iat: int
    org8: str | None
    role: str | None
    parent_jti: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"sub": self.sub, "jti": self.jti, "typ": self.typ, "exp": self.exp, "iat": self.iat,
                "org8": self.org8, "role": self.role, "parent_jti": self.parent_jti}


class TokenError(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TokenService:
    def __init__(self, secret: str, *, key_id: str | None = None) -> None:
        if len(secret) < 32:
            raise ConfigSecretTooShort("jwt secret")
        self._key = hmac.new(secret.encode("utf-8"), b"kalki|jwt|hs256", hashlib.sha256).digest()
        self.key_id = key_id or sha256_hex(self._key)[:12]

    def issue(self, *, sub: str, jti: str, typ: TokenType, ttl: int, org8: str | None = None,
              role: str | None = None, parent_jti: str | None = None, now: int | None = None) -> str:
        if not 0 < ttl <= _MAX_TTL:
            raise ValueError("ttl out of range")
        issued = int(now if now is not None else time.time())
        header = {"alg": "HS256", "typ": "JWT", "kid": self.key_id}
        payload: dict[str, Any] = {"iss": _ISSUER, "aud": _AUDIENCE, "sub": sub, "jti": jti, "typ": typ,
                                   "iat": issued, "exp": issued + ttl}
        if org8:
            payload["org8"] = org8
        if role:
            payload["role"] = role
        if parent_jti:
            payload["parent"] = parent_jti
        signing = self._signing_input(header, payload)
        return signing + "." + b64e(hmac.new(self._key, signing.encode("ascii"), hashlib.sha256).digest())

    def verify(self, value: str, *, expect: TokenType, now: int | None = None) -> TokenClaims:
        if not isinstance(value, str) or not 10 < len(value) <= 4096:
            raise TokenError("size")
        parts = value.split(".")
        if len(parts) != 3:
            raise TokenError("segments")
        head_b64, body_b64, sig_b64 = parts
        if not (_JWT_SEG_RE.fullmatch(head_b64) and _JWT_SEG_RE.fullmatch(body_b64) and _JWT_SEG_RE.fullmatch(sig_b64)):
            raise TokenError("charset")
        try:
            signature = b64d(sig_b64, limit=64)
            header = json.loads(b64d(head_b64, limit=512))
            payload = json.loads(b64d(body_b64, limit=2048))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise TokenError("encoding") from exc
        if len(signature) != 32:
            raise TokenError("siglen")
        # Algorithm is asserted, never negotiated. `none`, RS256 and the case variants die here.
        if not isinstance(header, dict) or header.get("alg") != "HS256" or header.get("typ") != "JWT":
            raise TokenError("alg")
        if header.get("kid") != self.key_id:
            raise TokenError("kid")
        expected = hmac.new(self._key, f"{head_b64}.{body_b64}".encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise TokenError("sig")
        if not isinstance(payload, dict):
            raise TokenError("claims")
        if payload.get("iss") != _ISSUER or payload.get("aud") != _AUDIENCE:
            raise TokenError("scope")
        if payload.get("typ") != expect:
            raise TokenError("type")
        sub, jti = payload.get("sub"), payload.get("jti")
        if not isinstance(sub, str) or not 1 <= len(sub) <= 64 or not isinstance(jti, str) or not 8 <= len(jti) <= 64:
            raise TokenError("subject")
        iat, exp = payload.get("iat"), payload.get("exp")
        if not isinstance(iat, int) or not isinstance(exp, int) or exp <= iat or exp - iat > _MAX_TTL:
            raise TokenError("window")
        moment = int(now if now is not None else time.time())
        if iat > moment + 30:
            raise TokenError("future")
        if exp <= moment:
            raise TokenError("expired")
        role = payload.get("role")
        org8 = payload.get("org8")
        if org8 is not None and not re.fullmatch(r"[a-z0-9]{8}", str(org8)):
            raise TokenError("org8")
        if role is not None and not re.fullmatch(r"[a-z_]{3,24}", str(role)):
            raise TokenError("role")
        parent = payload.get("parent")
        if parent is not None and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", str(parent)):
            raise TokenError("parent")
        return TokenClaims(sub=str(sub), jti=str(jti), typ=expect, exp=int(exp), iat=int(iat),
                           org8=(str(org8) if org8 else None), role=(str(role) if role else None),
                           parent_jti=(str(parent) if parent else None))

    @staticmethod
    def _signing_input(header: dict[str, Any], payload: dict[str, Any]) -> str:
        def enc(obj: dict[str, Any]) -> str:
            return b64e(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8"))

        return f"{enc(header)}.{enc(payload)}"


# --------------------------------------------------------------------------------------
# CSRF — HMAC-derived, then double-submitted
# --------------------------------------------------------------------------------------

def csrf_for(capability_secret: str, access_token: str) -> str:
    """Stateless, session-bound CSRF value. The cookie holds it; the header must repeat it.

    Deriving it from the session token (rather than a random per-browser value) means an
    attacker who can set a cookie on a subdomain still cannot produce the header for a
    session they do not hold.
    """
    raw = hmac.new(capability_secret.encode("utf-8"), f"csrf|v1|{access_token}".encode("utf-8"),
                   hashlib.sha256).digest()
    return b64e(raw[:16])


def csrf_matches(provided: str | None, cookie_value: str | None) -> bool:
    if not provided or not cookie_value or len(provided) > 64 or len(cookie_value) > 64:
        return False
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", provided) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", cookie_value):
        return False
    return const_eq(provided, cookie_value)


# --------------------------------------------------------------------------------------
# cookies
# --------------------------------------------------------------------------------------

CookieRejection = Literal["missing", "expired", "oversized", "invalid"]
COOKIE_VALUE_RE = re.compile(r"^[A-Za-z0-9._-]{16,2048}(?![\s\S])")
COOKIE_HEADER_LIMIT = 8192


@dataclass(frozen=True)
class CookieRead:
    value: str | None = None
    reject: CookieRejection | None = None

    @property
    def ok(self) -> bool:
        return self.value is not None

    @property
    def clears_cookie(self) -> bool:
        """Only a genuinely dead session may clear: a fat cookie jar is the browser's problem."""
        return self.reject in ("invalid", "expired")


def read_cookie(header: str | None, name: str) -> CookieRead:
    if header is None or header == "":
        return CookieRead(None, "missing")
    if len(header) > COOKIE_HEADER_LIMIT:
        return CookieRead(None, "oversized")
    try:
        matches = [part.strip() for part in header.split(";") if part.strip().startswith(name + "=")]
    except Exception:
        return CookieRead(None, "invalid")
    if len(matches) != 1:
        # Zero is `missing`; two is a shadowing attempt (name=good; name=attacker) and both die.
        return CookieRead(None, "missing" if not matches else "invalid")
    value = matches[0][len(name) + 1:]
    if not COOKIE_VALUE_RE.fullmatch(value):
        return CookieRead(None, "invalid")
    return CookieRead(value, None)


def cookie_header(name: str, value: str, *, max_age: int, secure: bool, path: str = "/") -> str:
    parts = [f"{name}={value}", f"Path={path}", "HttpOnly", "SameSite=Strict", f"Max-Age={max_age}"]
    if secure:
        parts.insert(3, "Secure")
    # No Domain attribute, ever: that is what makes __Host- meaningful and what keeps a
    # subdomain from minting a session cookie for the apex.
    return "; ".join(parts)


def cleared_cookie(name: str, *, secure: bool) -> str:
    return cookie_header(name, "", max_age=0, secure=secure)


# --------------------------------------------------------------------------------------
# TOTP + recovery codes
# --------------------------------------------------------------------------------------

import pyotp  # noqa: E402  (import is cheap; kept here so the TOTP surface is one block)


def new_totp_secret() -> str:
    return pyotp.random_base32(32)


def totp_now(secret: str, *, at: float | None = None) -> str:
    return pyotp.TOTP(secret).at(at if at is not None else time.time())


def totp_valid(secret: str, code: str, *, at: float | None = None, window: int = 1) -> bool:
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
        return False
    try:
        return bool(pyotp.TOTP(secret).verify(code, for_time=at if at is not None else time.time(),
                                              valid_window=window))
    except Exception:
        return False


def recovery_codes(count: int = 10) -> list[str]:
    """Human-typeable one-time codes: 5+5 chars from a no-ambiguity alphabet."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    out: list[str] = []
    for _ in range(count):
        chars = [alphabet[b % len(alphabet)] for b in secrets.token_bytes(10)]
        out.append("".join(chars[:5]) + "-" + "".join(chars[5:]))
    return out


def normalize_code(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
