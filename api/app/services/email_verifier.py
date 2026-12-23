"""Email verification service aligned with ``AfterShip/email-verifier``.

Performs multi-stage genuine checks without blocking or crashing the API:
1. RFC syntax normalization & validation (local-part, domain labels, length limits).
2. Disposable / burner domain blocklist screening.
3. Role-account detection (``info@``, ``admin@``, ``noreply@``, etc.).
4. Optional DNS MX lookup (uses ``dnspython`` if installed, else stdlib/system
   ``dig`` or socket fallback, or optional Go ``email-verifier`` binary hook when
   present on ``PATH``).
5. Graceful Port 25 SMTP ``RCPT TO`` probe with explicit timeout and clean fallback
   (VPS outbound Port 25 is open, but networks/firewalls may block or greylist;
   250 -> accepted, 550/551/553 -> rejected, timeout/blocked/4xx -> unknown/fallback).
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from typing import Any, Literal

SmtpStatus = Literal["skipped", "accepted", "rejected", "greylisted", "blocked", "timeout", "error"]

_EMAIL_RE = re.compile(
    r"^(?P<local>[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64})@"
    r"(?P<domain>(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63})$"
)

DISPOSABLE_DOMAINS: frozenset[str] = frozenset(
    {
        "10minutemail.com",
        "10minutemail.net",
        "dispostable.com",
        "dropmail.me",
        "fakeinbox.com",
        "getnada.com",
        "guerrillamail.com",
        "guerrillamail.net",
        "guerrillamail.org",
        "maildrop.cc",
        "mailinator.com",
        "mailinator.net",
        "mailnesia.com",
        "mintemail.com",
        "mohmal.com",
        "sharklasers.com",
        "temp-mail.org",
        "tempail.com",
        "tempmail.com",
        "tempmail.dev",
        "throwawaymail.com",
        "trashmail.com",
        "trashmail.net",
        "yopmail.com",
        "yopmail.fr",
        "yopmail.net",
    }
)

ROLE_LOCAL_PARTS: frozenset[str] = frozenset(
    {
        "abuse",
        "admin",
        "billing",
        "compliance",
        "contact",
        "hello",
        "help",
        "hr",
        "info",
        "legal",
        "mail",
        "marketing",
        "no-reply",
        "noreply",
        "office",
        "postmaster",
        "privacy",
        "sales",
        "security",
        "support",
        "team",
        "webmaster",
    }
)


@dataclass(frozen=True, slots=True)
class EmailVerificationResult:
    """Structured result mirroring AfterShip/email-verifier signals."""

    email: str
    normalized: str
    syntax_valid: bool
    disposable: bool
    role_account: bool
    has_mx: bool | None = None
    mx_hosts: tuple[str, ...] = ()
    smtp_status: SmtpStatus = "skipped"
    smtp_code: int | None = None
    reachable: Literal["yes", "no", "unknown"] = "unknown"
    used_go_binary: bool = False
    reason: str = ""
    raw_checks: dict[str, Any] = field(default_factory=dict)

    @property
    def verified(self) -> bool:
        """True when email is usable for outreach (valid syntax, non-disposable, not rejected)."""
        if not self.syntax_valid or self.disposable:
            return False
        if self.has_mx is False:
            return False
        if self.smtp_status == "rejected":
            return False
        return self.reachable in ("yes", "unknown")


def _check_syntax(email: str) -> tuple[str, bool, str, str]:
    normalized = (email or "").strip().lower()
    if not normalized or len(normalized) > 320 or ".." in normalized:
        return normalized, False, "", ""
    match = _EMAIL_RE.match(normalized)
    if not match:
        return normalized, False, "", ""
    local = match.group("local")
    domain = match.group("domain")
    if local.startswith(".") or local.endswith("."):
        return normalized, False, "", ""
    return normalized, True, local, domain


def _is_disposable(domain: str) -> bool:
    if domain in DISPOSABLE_DOMAINS:
        return True
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        parent = ".".join(parts[i:])
        if parent in DISPOSABLE_DOMAINS:
            return True
    return False


def _lookup_mx_sync(domain: str, timeout_s: float) -> tuple[bool | None, tuple[str, ...]]:
    """Resolve MX records via dnspython if present, else ``dig``, else A/AAAA fallback."""
    try:
        import dns.resolver  # type: ignore[import-not-found]

        resolver = dns.resolver.Resolver()
        resolver.lifetime = max(0.5, timeout_s)
        answers = resolver.resolve(domain, "MX")
        hosts = tuple(
            str(r.exchange).rstrip(".")
            for r in sorted(answers, key=lambda rec: int(rec.preference))
            if str(r.exchange).rstrip(".")
        )
        return bool(hosts), hosts
    except ImportError:
        pass
    except (OSError, RuntimeError, ValueError):
        return False, ()

    dig = shutil.which("dig")
    if dig:
        try:
            proc = subprocess.run(
                [dig, "+short", "+time=2", "+tries=1", "MX", domain],
                capture_output=True,
                text=True,
                timeout=max(1.0, timeout_s),
                check=False,
            )
            if proc.returncode == 0:
                parsed: list[tuple[int, str]] = []
                for line in proc.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) == 2 and parts[0].isdigit():
                        host = parts[1].rstrip(".")
                        if host:
                            parsed.append((int(parts[0]), host))
                if parsed:
                    parsed.sort(key=lambda item: item[0])
                    return True, tuple(h for _, h in parsed)
                return False, ()
        except (subprocess.TimeoutExpired, OSError):
            return None, ()

    # Final stdlib fallback: verify domain resolves at all (cannot distinguish MX absence).
    try:
        socket.getaddrinfo(domain, 25, type=socket.SOCK_STREAM)
        return None, (domain,)
    except OSError:
        return None, ()


def _smtp_rcpt_probe_sync(
    email: str,
    mx_host: str,
    timeout_s: float,
    *,
    helo_domain: str = "kalki.local",
    mail_from: str = "verify@kalki.local",
) -> tuple[SmtpStatus, int | None, str]:
    """Perform a single Port 25 SMTP ``RCPT TO`` probe with clean fallback on blocks/timeouts."""
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((mx_host, 25), timeout=timeout_s)
        sock.settimeout(timeout_s)

        def _recv_line() -> tuple[int | None, str]:
            assert sock is not None
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
                if b"\n" in chunk:
                    # Wait only until final line of multi-line SMTP reply (code followed by space).
                    lines = data.decode("utf-8", errors="replace").splitlines()
                    if lines and len(lines[-1]) >= 4 and lines[-1][:3].isdigit() and lines[-1][3] == " ":
                        break
            text = data.decode("utf-8", errors="replace").strip()
            code = int(text[:3]) if len(text) >= 3 and text[:3].isdigit() else None
            return code, text

        def _send(cmd: str) -> tuple[int | None, str]:
            assert sock is not None
            sock.sendall((cmd + "\r\n").encode("ascii", errors="ignore"))
            return _recv_line()

        banner_code, banner_text = _recv_line()
        if banner_code != 220:
            return "error", banner_code, banner_text[:160]

        ehlo_code, _ = _send(f"EHLO {helo_domain}")
        if ehlo_code not in (250, 220):
            _send(f"HELO {helo_domain}")

        mail_code, mail_text = _send(f"MAIL FROM:<{mail_from}>")
        if mail_code is None or mail_code >= 400:
            return "greylisted" if (mail_code and 400 <= mail_code < 500) else "error", mail_code, mail_text[:160]

        rcpt_code, rcpt_text = _send(f"RCPT TO:<{email}>")
        try:
            _send("QUIT")
        except OSError:
            pass

        if rcpt_code in (250, 251):
            return "accepted", rcpt_code, rcpt_text[:160]
        if rcpt_code in (550, 551, 553, 554):
            return "rejected", rcpt_code, rcpt_text[:160]
        if rcpt_code is not None and 400 <= rcpt_code < 500:
            return "greylisted", rcpt_code, rcpt_text[:160]
        return "error", rcpt_code, rcpt_text[:160]
    except TimeoutError:
        return "timeout", None, "smtp_timeout"
    except ConnectionRefusedError:
        return "blocked", None, "port_25_refused"
    except OSError as exc:
        msg = str(exc).lower()
        if "timed out" in msg:
            return "timeout", None, "smtp_timeout"
        if "refused" in msg or "unreachable" in msg or "permission" in msg:
            return "blocked", None, f"smtp_blocked:{type(exc).__name__}"
        return "error", None, f"smtp_oserror:{type(exc).__name__}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _try_go_email_verifier(email: str, timeout_s: float) -> dict[str, Any] | None:
    """Optional hook for the Go ``email-verifier`` single binary when installed on PATH."""
    binary = shutil.which("email-verifier")
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "-email", email, "-json"],
            capture_output=True,
            text=True,
            timeout=max(1.0, timeout_s),
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip().startswith("{"):
            return dict(json.loads(proc.stdout))
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return None
    return None


async def verify_email(
    email: str,
    *,
    allow_smtp_probe: bool = False,
    check_mx: bool = False,
    timeout_s: float = 3.0,
) -> EmailVerificationResult:
    """Verify an email address asynchronously with graceful Port 25 fallback.

    Default ``allow_smtp_probe=False`` and ``check_mx=False`` keep unit tests and
    high-volume batch paths fast and deterministic; pass ``check_mx=True`` and/or
    ``allow_smtp_probe=True`` in live worker enrichment jobs (VPS Port 25 is open).
    """
    normalized, syntax_valid, local, domain = _check_syntax(email)
    if not syntax_valid:
        return EmailVerificationResult(
            email=email,
            normalized=normalized,
            syntax_valid=False,
            disposable=False,
            role_account=False,
            has_mx=False,
            smtp_status="skipped",
            reachable="no",
            reason="invalid_syntax",
        )

    disposable = _is_disposable(domain)
    role_account = local.split("+", 1)[0] in ROLE_LOCAL_PARTS
    if disposable:
        return EmailVerificationResult(
            email=email,
            normalized=normalized,
            syntax_valid=True,
            disposable=True,
            role_account=role_account,
            has_mx=None,
            smtp_status="skipped",
            reachable="no",
            reason="disposable_domain",
        )

    go_result = await asyncio.to_thread(_try_go_email_verifier, normalized, timeout_s)
    if go_result is not None:
        reachable_raw = str(go_result.get("reachable", "unknown")).lower()
        reachable: Literal["yes", "no", "unknown"] = (
            reachable_raw if reachable_raw in ("yes", "no", "unknown") else "unknown"  # type: ignore[assignment]
        )
        return EmailVerificationResult(
            email=email,
            normalized=normalized,
            syntax_valid=bool(go_result.get("syntax", {}).get("valid", True)),
            disposable=bool(go_result.get("disposable", False)),
            role_account=bool(go_result.get("role_account", role_account)),
            has_mx=go_result.get("has_mx_records"),
            reachable=reachable,
            smtp_status="accepted" if reachable == "yes" else ("rejected" if reachable == "no" else "skipped"),
            used_go_binary=True,
            reason="go_email_verifier",
            raw_checks=go_result,
        )

    has_mx: bool | None = None
    mx_hosts: tuple[str, ...] = ()
    if check_mx or allow_smtp_probe:
        has_mx, mx_hosts = await asyncio.to_thread(_lookup_mx_sync, domain, timeout_s)
        if has_mx is False:
            return EmailVerificationResult(
                email=email,
                normalized=normalized,
                syntax_valid=True,
                disposable=False,
                role_account=role_account,
                has_mx=False,
                mx_hosts=(),
                smtp_status="skipped",
                reachable="no",
                reason="no_mx_records",
            )

    smtp_status: SmtpStatus = "skipped"
    smtp_code: int | None = None
    reason = "syntax_ok"
    reachable = "unknown"

    if allow_smtp_probe and mx_hosts:
        smtp_status, smtp_code, detail = await asyncio.to_thread(
            _smtp_rcpt_probe_sync, normalized, mx_hosts[0], timeout_s
        )
        if smtp_status == "accepted":
            reachable = "yes"
            reason = "smtp_250_accepted"
        elif smtp_status == "rejected":
            reachable = "no"
            reason = f"smtp_rejected:{smtp_code}"
        else:
            # Timeout / block / greylist -> clean fallback to unknown (never crashes).
            reachable = "unknown"
            reason = detail or smtp_status

    return EmailVerificationResult(
        email=email,
        normalized=normalized,
        syntax_valid=True,
        disposable=False,
        role_account=role_account,
        has_mx=has_mx,
        mx_hosts=mx_hosts,
        smtp_status=smtp_status,
        smtp_code=smtp_code,
        reachable=reachable,
        reason=reason,
    )
