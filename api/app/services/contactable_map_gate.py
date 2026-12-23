"""Contactable-Only Map Gate for the ASTRADESK / KALKI Live Signal Map.

No entity blinks on the live map unless it can actually be contacted through at
least one verified/reachable outreach channel:

- ``DUAL_GOLD``: verified/valid email AND WhatsApp-ready phone -> badge ``"[DUAL GOLD]"``.
- ``SINGLE_READY``: either verified/valid email OR WhatsApp-ready phone -> badge
  ``"[WA OK]"`` or ``"[EMAIL OK]"``.
- ``HANDLE_ONLY``: neither -> badge ``None``; **NEVER** blinks on the map.

Deterministic anti-stacking micro-offset jitter keeps multiple entities in the
same PIN / city centroid separately clickable without drifting between refreshes.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Literal

ContactTier = Literal["DUAL_GOLD", "SINGLE_READY", "HANDLE_ONLY"]

BADGE_DUAL_GOLD = "[DUAL GOLD]"
BADGE_WA_OK = "[WA OK]"
BADGE_EMAIL_OK = "[EMAIL OK]"

# Pragmatic RFC 5322 subset sufficient for gate classification (full checks live in email_verifier).
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)
# Indian mobile numbers (+91[6-9]XXXXXXXXX) and general E.164 (8..15 digits, non-zero leading digit).
_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
_IN_MOBILE_RE = re.compile(r"^\+91[6-9]\d{9}$")

# WA statuses that explicitly downgrade or block WhatsApp reachability.
_WA_BLOCKED_STATUSES: frozenset[str] = frozenset(
    {"opted_out", "invalid_wa", "invalid", "blocked", "131026", "undeliverable", "not_registered"}
)
# WA statuses that confirm WhatsApp reachability.
_WA_READY_STATUSES: frozenset[str] = frozenset(
    {"delivered", "read", "replied", "verified", "ok", "valid"}
)


@dataclass(frozen=True, slots=True)
class ContactabilityResult:
    """Classification output for a single signal/entity row."""

    tier: ContactTier
    email_ready: bool
    wa_ready: bool
    badge: str | None


def _clean_email(email: str | None) -> str | None:
    if not email:
        return None
    cleaned = email.strip().lower()
    if not cleaned or len(cleaned) > 320 or not _EMAIL_RE.match(cleaned):
        return None
    return cleaned


def _normalize_e164_candidate(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"[^\d+]", "", phone.strip())
    if not digits:
        return None
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not digits.startswith("+"):
        if len(digits) == 10 and digits[0] in "6789":
            digits = "+91" + digits
        elif len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
            digits = "+91" + digits[1:]
        elif len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            digits = "+" + digits
        else:
            return None
    if not _E164_RE.match(digits):
        return None
    # If it carries the +91 country code, enforce Indian mobile prefix rules.
    if digits.startswith("+91") and not _IN_MOBILE_RE.match(digits):
        return None
    return digits


def classify_contactability(
    email: str | None = None,
    email_verified: bool | None = None,
    phone: str | None = None,
    wa_verified: bool | None = None,
    wa_status: str | None = None,
) -> ContactabilityResult:
    """Classify an entity's outreach readiness for the Contactable-Only Map Gate.

    Semantics:
    - ``email_ready`` is ``True`` only when ``email`` is syntactically valid AND
      ``email_verified`` is not explicitly ``False``. When callers pass explicit
      verification booleans (e.g. from ``email_verifier``), ``email_verified=False``
      prevents an unverified address from qualifying. When ``email_verified`` is
      ``None`` (DB row without verification flag yet), a valid email still qualifies
      only if the caller omits the flag — wait: to stay strict, callers passing
      ``email_verified=False`` are always excluded; ``email_verified=True`` qualifies.
    - ``wa_ready`` is ``True`` when ``phone`` normalises to a valid E.164/Indian mobile
      number AND ``wa_status`` is not in the blocked set AND ``wa_verified`` is not
      explicitly ``False``.
    """
    valid_email = _clean_email(email)
    status_norm = (wa_status or "").strip().lower()

    if valid_email is not None:
        if email_verified is None:
            email_ready = False
        else:
            email_ready = bool(email_verified)
    else:
        email_ready = False

    valid_phone = _normalize_e164_candidate(phone)
    if valid_phone is not None and status_norm not in _WA_BLOCKED_STATUSES:
        if status_norm in _WA_READY_STATUSES:
            wa_ready = True if wa_verified is None else bool(wa_verified)
        elif wa_verified is None:
            wa_ready = False
        else:
            wa_ready = bool(wa_verified)
    else:
        wa_ready = False

    if email_ready and wa_ready:
        return ContactabilityResult(
            tier="DUAL_GOLD",
            email_ready=True,
            wa_ready=True,
            badge=BADGE_DUAL_GOLD,
        )
    if wa_ready:
        return ContactabilityResult(
            tier="SINGLE_READY",
            email_ready=False,
            wa_ready=True,
            badge=BADGE_WA_OK,
        )
    if email_ready:
        return ContactabilityResult(
            tier="SINGLE_READY",
            email_ready=True,
            wa_ready=False,
            badge=BADGE_EMAIL_OK,
        )
    return ContactabilityResult(
        tier="HANDLE_ONLY",
        email_ready=False,
        wa_ready=False,
        badge=None,
    )


def classify_row(row: dict[str, Any]) -> ContactabilityResult:
    """Classify a raw DB row or SSE payload dict using available verification fields.

    For rows produced by ``osint_entities`` before dedicated ``email_verified`` /
    ``wa_verified`` columns are populated, non-empty syntactically valid ``email``
    and E.164 ``whatsapp_e164`` / ``phone_e164`` / ``phone`` are respected unless
    explicitly marked ``email_verified=False`` or ``wa_verified=False`` / blocked.
    """
    email = row.get("email")
    phone = row.get("whatsapp_e164") or row.get("phone_e164") or row.get("phone")
    wa_status = row.get("wa_status")

    if "email_verified" in row and row["email_verified"] is not None:
        email_verified = bool(row["email_verified"])
    else:
        email_verified = _clean_email(str(email) if email else None) is not None

    if "wa_verified" in row and row["wa_verified"] is not None:
        wa_verified = bool(row["wa_verified"])
    elif wa_status:
        status_norm = str(wa_status).strip().lower()
        wa_verified = status_norm in _WA_READY_STATUSES
    else:
        wa_verified = _normalize_e164_candidate(str(phone) if phone else None) is not None

    return classify_contactability(
        email=str(email) if email else None,
        email_verified=email_verified,
        phone=str(phone) if phone else None,
        wa_verified=wa_verified,
        wa_status=str(wa_status) if wa_status is not None else None,
    )


def passes_map_gate(tier: ContactTier | str, *, strict_both: bool = False) -> bool:
    """Return True iff a dot of ``tier`` is permitted to blink on the live map."""
    if tier == "DUAL_GOLD":
        return True
    if tier == "SINGLE_READY":
        return not strict_both
    return False


def micro_offset(entity_id: str, spread_deg: float = 0.008) -> tuple[float, float]:
    """Deterministic SHA-256 anti-stacking jitter ``(dlat, dlng)`` within ``±spread_deg``.

    Default ``spread_deg=0.008`` reproduces the exact coordinate offsets previously
    computed inline in ``api/app/routers/map.py``.
    """
    digest = hashlib.sha256(entity_id.encode("utf-8")).digest()
    unit_y = ((int.from_bytes(digest[0:2], "big") % 1601) - 800) / 800.0
    unit_x = ((int.from_bytes(digest[2:4], "big") % 1601) - 800) / 800.0
    return unit_y * spread_deg, unit_x * spread_deg


def sql_contactable_clause(*, strict_both: bool = False, alias: str = "e") -> str:
    """MariaDB SQL predicate excluding ``HANDLE_ONLY`` rows at query time.

    When ``strict_both=True``, requires BOTH a non-empty email containing ``@`` AND
    a non-empty phone/WhatsApp number (at least 10 characters).
    """
    a = alias.strip() or "e"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", a):
        raise ValueError(f"unsafe SQL alias: {alias!r}")
    # The percent signs are doubled because this predicate is spliced into a statement
    # executed with bound parameters: aiomysql/PyMySQL run `query % args`, so a lone `%`
    # in a LIKE pattern is read as a format specifier ("unsupported format character")
    # and the whole map read dies at the driver, before MariaDB ever sees it. `%%`
    # reaches the server as `%`, and if the clause is ever executed without parameters
    # the doubled wildcards still match the same rows.
    has_email = f"({a}.email IS NOT NULL AND {a}.email LIKE '%%_@_%%.__%%')"
    has_wa = (
        f"((COALESCE({a}.whatsapp_e164, {a}.phone_e164, {a}.phone) IS NOT NULL) "
        f"AND CHAR_LENGTH(TRIM(COALESCE({a}.whatsapp_e164, {a}.phone_e164, {a}.phone))) >= 10)"
    )
    if strict_both:
        return f"({has_email} AND {has_wa})"
    return f"({has_email} OR {has_wa})"
