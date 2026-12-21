"""Outbound mail for identity events only (verification, reset, invite, approval).

Nothing marketing- or campaign-shaped lives here: outreach sends run in the worker behind a
consumed tap capability, never from the request path.

Two implementations of the same port: `SmtpMailer` (production) and `RecordingMailer` (dev and
tests — it cannot open a socket). Tests always inject the recorder, so a test run can never
send, which is the property the owner asked for.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

from app.core.config import SmtpSettings

log = logging.getLogger("kalki.mail")


class MailBody(Exception):
    """Raised for a template problem. Delivery failures are logged, never raised: a failed
    verification email must not turn into a 500 on a request that already recorded the row."""


class SmtpMailer:
    def __init__(self, settings: SmtpSettings) -> None:
        self._s = settings

    async def send(self, *, to: str, subject: str, text: str, html: str | None = None) -> bool:
        return await asyncio.to_thread(self._send_sync, to, subject, text, html)

    def _send_sync(self, to: str, subject: str, text: str, html: str | None) -> bool:
        message = EmailMessage()
        message["From"] = self._s.sender
        message["To"] = to
        message["Subject"] = subject
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")
        try:
            with smtplib.SMTP(self._s.host, self._s.port, timeout=15) as server:
                if self._s.port == 465:
                    server.starttls(context=ssl.create_default_context())
                else:
                    server.ehlo()
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                server.login(self._s.user, self._s.password)
                server.send_message(message)
            return True
        except Exception as exc:  # noqa: BLE001 - never leak provider text upward
            log.warning("mail delivery failed kind=%s", type(exc).__name__)
            return False


class RecordingMailer:
    """Dev/test mailer. Records everything, sends nothing, cannot be tricked into a socket."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, *, to: str, subject: str, text: str, html: str | None = None) -> bool:
        self.sent.append({"to": to, "subject": subject, "text": text, "html": html})
        return True

    @property
    def last(self) -> dict[str, Any] | None:
        return self.sent[-1] if self.sent else None

    def to(self, address: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m["to"].lower() == address.lower()]


# --------------------------------------------------------------------------------------
# templates — neutral wording, no secrets, link-only tokens
# --------------------------------------------------------------------------------------

def verification_message(*, display_name: str, link: str) -> tuple[str, str]:
    subject = "Confirm your email for the KALKI OS console"
    text = (f"Hello {display_name},\n\n"
            f"Confirm this address to finish your access request:\n{link}\n\n"
            "The link works once and expires in 24 hours. Nothing is provisioned until an "
            "administrator approves the request, and no message from us will ever ask for your password.\n")
    return subject, text


def reset_message(*, link: str) -> tuple[str, str]:
    subject = "Password reset for the KALKI OS console"
    text = (f"Open this link to choose a new password:\n{link}\n\n"
            "It works once and expires in 30 minutes. If you did not ask for this, no action is "
            "needed — your password has not changed.\n")
    return subject, text


def invite_message(*, org_name: str, role: str, link: str) -> tuple[str, str]:
    subject = f"You have been invited to {org_name} on KALKI OS"
    text = (f"{org_name} invited you as {role}.\n\nAccept here:\n{link}\n\n"
            "The invitation works once and expires in 7 days.\n")
    return subject, text


def approval_message(*, org_name: str, link: str) -> tuple[str, str]:
    subject = f"{org_name} is live on KALKI OS"
    text = (f"Your organisation {org_name} has been approved and provisioned.\n\nSign in:\n{link}\n\n"
            "Founders must enrol a multi-factor device before the first sensitive action.\n")
    return subject, text
