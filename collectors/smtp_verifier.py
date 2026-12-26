"""Zero-send SMTP inbox verifier (MX + disposable + RCPT TO + catch-all probe).

Designed for low-RAM VPS hosts with outbound TCP port 25 open (verified live on AIC Cloud).
Strictly NEVER sends ``DATA``: performs ``EHLO`` -> ``MAIL FROM`` -> ``RCPT TO`` (plus one
random bogus address to detect catch-all domains) -> ``QUIT`` with short timeouts.
Gracefully degrades to ``unknown`` on greylisting, timeouts, or blocked port 25.
"""

from __future__ import annotations

import secrets
import smtplib
import socket
from dataclasses import dataclass
from typing import Literal

from collectors.email_hygiene import verify_email_hygiene

SmtpVerdict = Literal["deliverable", "catch_all", "invalid", "disposable", "no_mx", "unknown"]


@dataclass(frozen=True, slots=True)
class SmtpCheckResult:
    email: str
    status: SmtpVerdict
    deliverable: bool | None
    catch_all: bool | None
    mx_host: str | None
    smtp_code: int | None
    detail: str


def _resolve_mx_hosts(domain: str, *, timeout_s: float = 3.5) -> list[str]:
    try:
        import dns.resolver  # noqa: PLC0415

        answers = dns.resolver.resolve(domain, "MX", lifetime=timeout_s)
        ranked = sorted((int(r.preference), str(r.exchange).rstrip(".")) for r in answers if str(r.exchange).strip("."))
        return [host for _, host in ranked[:3]]
    except Exception:
        return []


def classify_smtp_codes(target_code: int | None, bogus_code: int | None) -> tuple[SmtpVerdict, bool | None, bool | None]:
    """Pure decision helper turning ``(target_rcpt_code, bogus_rcpt_code)`` into a verdict."""
    if target_code is None:
        return "unknown", None, None
    if target_code in (550, 551, 552, 553, 554):
        return "invalid", False, False
    if 200 <= target_code < 300:
        if bogus_code is not None and 200 <= bogus_code < 300:
            return "catch_all", True, True
        return "deliverable", True, False
    # 450/451/452/421 are greylist/temporary deferrals
    return "unknown", None, None


def verify_email_smtp(
    email: str,
    *,
    helo_domain: str = "kalki-intelligence.in",
    mail_from: str = "verify@kalki-intelligence.in",
    timeout_s: float = 6.0,
    check_catch_all: bool = True,
) -> SmtpCheckResult:
    """Perform a polite zero-send SMTP verification check for one email address."""
    eh = verify_email_hygiene(email, check_mx=False)
    clean = eh.normalized or (email or "").strip().lower()
    if not eh.valid_syntax or eh.is_junk:
        return SmtpCheckResult(clean, "invalid", False, None, None, None, "invalid_syntax_or_junk")
    if eh.is_disposable:
        return SmtpCheckResult(clean, "disposable", False, None, None, None, "disposable_domain")

    domain = clean.rsplit("@", 1)[1]
    mx_hosts = _resolve_mx_hosts(domain, timeout_s=min(4.0, timeout_s))
    if not mx_hosts:
        return SmtpCheckResult(clean, "no_mx", False, None, None, None, "no_mx_records")

    mx_host = mx_hosts[0]
    target_code: int | None = None
    bogus_code: int | None = None
    detail = "ok"

    try:
        with smtplib.SMTP(host=mx_host, port=25, timeout=timeout_s) as smtp:
            smtp.ehlo(helo_domain)
            code, _ = smtp.mail(mail_from)
            if not (200 <= code < 400):
                return SmtpCheckResult(clean, "unknown", None, None, mx_host, code, "mail_from_deferred")
            target_code, msg = smtp.rcpt(clean)
            detail = (msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg))[:120]
            if check_catch_all and target_code is not None and 200 <= target_code < 300:
                bogus = f"zz-probe-{secrets.token_hex(6)}@{domain}"
                try:
                    bogus_code, _ = smtp.rcpt(bogus)
                except Exception:
                    bogus_code = None
    except (smtplib.SMTPException, socket.timeout, OSError) as exc:
        return SmtpCheckResult(clean, "unknown", None, None, mx_host, None, type(exc).__name__)

    verdict, deliverable, catch_all = classify_smtp_codes(target_code, bogus_code)
    return SmtpCheckResult(clean, verdict, deliverable, catch_all, mx_host, target_code, detail)
