"""3-tier zero-ban WhatsApp verification ladder.

Zero automated scraping or ban risk — operates strictly on carrier/E.164 rules,
official ``wa.me`` deep links, and real delivery/opt-out webhook feedback:

- **Tier 1 (E.164 & carrier check)**: normalises raw numbers into E.164, enforcing
  Indian mobile carrier prefix rules (``+91[6-9]\\d{9}``) and general E.164 bounds.
- **Tier 2 (``wa.me`` deep-link builder)**: constructs validated ``https://wa.me/<digits>``
  deep links (with optional URL-encoded message text) — zero network scraping.
- **Tier 3 (Webhook feedback evaluation)**: evaluates delivery/read/reply events
  to upgrade confidence and opt-out / Meta error ``131026`` / invalid-WA events to
  downgrade and block future outreach.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

WaTierStatus = Literal["verified", "candidate", "blocked", "invalid"]

_NON_DIGIT_PLUS = re.compile(r"[^\d+]")
_IN_MOBILE_RE = re.compile(r"^\+91[6-9]\d{9}$")
_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")

_UPGRADE_EVENTS: frozenset[str] = frozenset({"delivered", "read", "replied", "sent_ok", "verified"})
_BLOCK_EVENTS: frozenset[str] = frozenset(
    {"opted_out", "invalid_wa", "not_registered", "blocked", "131026", "undeliverable"}
)


@dataclass(frozen=True, slots=True)
class WaVerificationResult:
    """Result from evaluating a phone number across Tiers 1-3."""

    raw: str
    e164: str | None
    tier_reached: Literal[0, 1, 2, 3]
    status: WaTierStatus
    indian_mobile: bool
    wa_me_url: str | None
    wa_ready: bool
    confidence: int
    reason: str = ""


def normalize_e164(phone: str | None, *, default_country: str = "91") -> str | None:
    """Tier 1: normalise raw phone input to E.164 (with Indian mobile validation)."""
    if not phone:
        return None
    cleaned = _NON_DIGIT_PLUS.sub("", phone.strip())
    if not cleaned:
        return None

    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]

    if not cleaned.startswith("+"):
        digits = cleaned.lstrip("+")
        if default_country == "91":
            if len(digits) == 10 and digits[0] in "6789":
                cleaned = "+91" + digits
            elif len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
                cleaned = "+91" + digits[1:]
            elif len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
                cleaned = "+" + digits
            else:
                return None
        else:
            cleaned = f"+{default_country}{digits}"

    if not _E164_RE.match(cleaned):
        return None
    if cleaned.startswith("+91") and not _IN_MOBILE_RE.match(cleaned):
        return None
    return cleaned


def build_wa_me_link(phone_e164: str, *, text: str | None = None) -> str | None:
    """Tier 2: build an official ``https://wa.me/<digits>`` deep link (zero scraping)."""
    normalized = normalize_e164(phone_e164)
    if not normalized:
        return None
    digits = normalized[1:]
    base = f"https://wa.me/{digits}"
    if text:
        return f"{base}?text={quote(text.strip(), safe='')}"
    return base


def evaluate_webhook_feedback(
    event: str | None,
    *,
    error_code: str | int | None = None,
) -> tuple[WaTierStatus | None, int, str]:
    """Tier 3: translate a WhatsApp webhook status or error code into reachability state."""
    code = str(error_code).strip() if error_code is not None else ""
    ev = (event or "").strip().lower()

    if code == "131026" or ev in _BLOCK_EVENTS:
        reason = f"webhook_blocked:{code or ev}"
        return "blocked", 0, reason
    if ev in _UPGRADE_EVENTS:
        score = 98 if ev in ("read", "replied") else 90
        return "verified", score, f"webhook_{ev}"
    return None, 50, "no_feedback"


def verify_whatsapp(
    phone: str | None,
    *,
    default_country: str = "91",
    webhook_event: str | None = None,
    error_code: str | int | None = None,
    prefill_text: str | None = None,
) -> WaVerificationResult:
    """Run the full 3-tier zero-ban WhatsApp verification ladder."""
    raw = str(phone or "")
    e164 = normalize_e164(raw, default_country=default_country)
    if not e164:
        return WaVerificationResult(
            raw=raw,
            e164=None,
            tier_reached=0,
            status="invalid",
            indian_mobile=False,
            wa_me_url=None,
            wa_ready=False,
            confidence=0,
            reason="invalid_e164",
        )

    is_in_mobile = bool(_IN_MOBILE_RE.match(e164))
    wa_link = build_wa_me_link(e164, text=prefill_text)
    tier_reached: Literal[0, 1, 2, 3] = 2 if wa_link else 1
    status: WaTierStatus = "candidate"
    confidence = 65 if is_in_mobile else 55
    reason = "wa_me_ready_in_mobile" if is_in_mobile else "wa_me_ready_e164"

    fb_status, fb_conf, fb_reason = evaluate_webhook_feedback(webhook_event, error_code=error_code)
    if fb_status is not None:
        tier_reached = 3
        status = fb_status
        confidence = fb_conf
        reason = fb_reason

    return WaVerificationResult(
        raw=raw,
        e164=e164,
        tier_reached=tier_reached,
        status=status,
        indian_mobile=is_in_mobile,
        wa_me_url=wa_link,
        wa_ready=status in ("candidate", "verified"),
        confidence=confidence,
        reason=reason,
    )
