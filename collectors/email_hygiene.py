"""Zero-cost email hygiene, disposable blocking, typo detection, and MX verification.

Works completely offline/in-process with optional local ``AfterShip/email-verifier``
microservice (``http://127.0.0.1:8090``) and DNS MX lookup fallback (via ``dnspython``
if installed, or ``dig``/``nslookup`` argv-only fallback). Zero ``shell=True``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import quote
from urllib.request import urlopen

_EMAIL_SYNTAX_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._%+-]{0,62}[A-Za-z0-9])?@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

# Common disposable/throwaway domains seen in social comments & scraped directories.
DISPOSABLE_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "mailinator.com", "guerrillamail.com", "tempmail.com", "temp-mail.org",
        "10minutemail.com", "yopmail.com", "trashmail.com", "throwawaymail.com",
        "sharklasers.com", "getnada.com", "dispostable.com", "maildrop.cc",
        "fakeinbox.com", "mohmal.com", "emailondeck.com", "mintemail.com",
        "burnermail.io", "mytemp.email", "tempr.email", "mailnesia.com",
        "example.com", "example.org", "example.net", "test.com", "domain.com",
        "sentry.io", "wixpress.com", "noreply.github.com", "linktr.ee",
        "5bestincity.com", "justdial.com", "indiamart.com", "sulekha.com",
        "scroll.in", "indiatoday.in", "ndtv.com", "timesofindia.com",
        "hindustantimes.com", "thehindu.com", "indianexpress.com", "bellmedia.ca",
    }
)

# Junk/asset/placeholder local parts that are never real lead inboxes.
_BAD_LOCAL_PARTS: Final[frozenset[str]] = frozenset(
    {
        "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
        "postmaster", "abuse", "privacy", "legal", "dmca", "security",
        "webmaster", "hostmaster", "unsubscribe", "bounce", "user", "name",
        "email", "yourname", "you", "test", "example", "letters", "editor",
        "editors", "newsroom", "feedback", "press", "media", "grievance",
    }
)

# Role inboxes still valid for B2B outreach, flagged separately from personal/direct.
_ROLE_LOCAL_PARTS: Final[frozenset[str]] = frozenset(
    {
        "info", "contact", "hello", "support", "sales", "business", "enquiry",
        "inquiry", "admin", "office", "team", "booking", "bookings", "appointments",
        "hr", "recruitment", "careers", "help", "care", "connect",
    }
)

_TYPO_DOMAINS: Final[dict[str, str]] = {
    "gmial.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmai.com": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.con": "gmail.com",
    "hotmial.com": "hotmail.com",
    "yaho.com": "yahoo.com",
    "yahoo.co": "yahoo.com",
    "outlok.com": "outlook.com",
    "redifmail.com": "rediffmail.com",
}

_BAD_EXTENSIONS: Final[tuple[str, ...]] = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")


@dataclass(frozen=True, slots=True)
class EmailHygieneResult:
    email: str
    normalized: str
    valid_syntax: bool
    is_disposable: bool
    is_role: bool
    is_junk: bool
    has_mx: bool | None
    suggestion: str | None
    status: Literal["verified_smtp", "mx_valid", "syntax_ok", "invalid", "disposable", "junk"]
    score_bonus: int


def _check_mx_dns(domain: str, *, timeout_s: float = 4.0) -> bool | None:
    """Return True/False for MX existence, or None if no DNS resolver tool is available."""
    try:
        import dns.resolver  # type: ignore[import-not-found]  # noqa: PLC0415

        answers = dns.resolver.resolve(domain, "MX", lifetime=timeout_s)
        return bool(answers)
    except ImportError:
        pass
    except Exception:
        return False

    dig_bin = shutil.which("dig")
    if dig_bin:
        try:
            proc = subprocess.run(
                (dig_bin, "+short", "+time=3", "+tries=1", "MX", domain),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode == 0:
                return bool(proc.stdout.strip())
            return None
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def _check_aftership_verifier(email: str, verifier_url: str, *, timeout_s: float = 6.0) -> dict[str, object] | None:
    url = f"{verifier_url.rstrip('/')}/v1/{quote(email, safe='')}/verification"
    try:
        with urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 - loopback service
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def verify_email_hygiene(
    raw_email: str,
    *,
    check_mx: bool = True,
    aftership_url: str | None = None,
) -> EmailHygieneResult:
    """Validate syntax, disposable/junk lists, typo suggestions, optional AfterShip & MX."""
    cleaned = (raw_email or "").strip().lower().rstrip(".,;:)")
    if not cleaned or len(cleaned) > 254 or any(cleaned.endswith(ext) for ext in _BAD_EXTENSIONS):
        return EmailHygieneResult(cleaned, cleaned, False, False, False, True, False, None, "invalid", 0)

    if not _EMAIL_SYNTAX_RE.match(cleaned):
        return EmailHygieneResult(cleaned, cleaned, False, False, False, False, False, None, "invalid", 0)

    local, domain = cleaned.rsplit("@", 1)
    suggestion = f"{local}@{_TYPO_DOMAINS[domain]}" if domain in _TYPO_DOMAINS else None
    is_disposable = domain in DISPOSABLE_DOMAINS or any(domain.endswith("." + d) for d in DISPOSABLE_DOMAINS)
    is_junk = (
        local in _BAD_LOCAL_PARTS
        or local.startswith("sentry")
        or "wixpress" in domain
        or "example" in domain
    )
    is_role = local in _ROLE_LOCAL_PARTS

    if is_disposable:
        return EmailHygieneResult(cleaned, cleaned, True, True, is_role, False, None, suggestion, "disposable", 0)
    if is_junk:
        return EmailHygieneResult(cleaned, cleaned, True, False, is_role, True, None, suggestion, "junk", 0)

    # Prefer local AfterShip/email-verifier if configured & reachable.
    if aftership_url:
        res = _check_aftership_verifier(cleaned, aftership_url)
        if res is not None:
            syntax_ok = bool((res.get("syntax") or {}).get("valid", True)) if isinstance(res.get("syntax"), dict) else True
            has_mx = bool(res.get("has_mx_records"))
            disposable = bool(res.get("disposable"))
            reach = str(res.get("reachable") or "unknown").lower()
            if not syntax_ok or not has_mx or disposable or reach == "no":
                return EmailHygieneResult(
                    cleaned, cleaned, syntax_ok, disposable, is_role, False, has_mx, suggestion,
                    "disposable" if disposable else "invalid", 0,
                )
            if reach == "yes":
                return EmailHygieneResult(
                    cleaned, cleaned, True, False, is_role, False, True, suggestion,
                    "verified_smtp", 15 if not is_role else 10,
                )
            return EmailHygieneResult(
                cleaned, cleaned, True, False, is_role, False, True, suggestion,
                "mx_valid", 12 if not is_role else 8,
            )

    has_mx = _check_mx_dns(domain) if check_mx else None
    if has_mx is False:
        return EmailHygieneResult(cleaned, cleaned, True, False, is_role, False, False, suggestion, "invalid", 0)
    if has_mx is True:
        return EmailHygieneResult(
            cleaned, cleaned, True, False, is_role, False, True, suggestion,
            "mx_valid", 12 if not is_role else 8,
        )
    return EmailHygieneResult(
        cleaned, cleaned, True, False, is_role, False, None, suggestion,
        "syntax_ok", 6 if not is_role else 4,
    )
