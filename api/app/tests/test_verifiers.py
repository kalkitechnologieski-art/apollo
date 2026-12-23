"""Unit tests for email_verifier and 3-tier zero-ban wa_verifier."""

from __future__ import annotations

import socket

import pytest
from app.services import email_verifier
from app.services.email_verifier import verify_email
from app.services.wa_verifier import (
    build_wa_me_link,
    evaluate_webhook_feedback,
    normalize_e164,
    verify_whatsapp,
)


class TestEmailVerifier:
    @pytest.mark.asyncio
    async def test_invalid_syntax_rejected(self) -> None:
        res = await verify_email("not-an-email")
        assert res.syntax_valid is False
        assert res.reachable == "no"
        assert res.verified is False
        assert res.reason == "invalid_syntax"

    @pytest.mark.asyncio
    async def test_disposable_domain_blocked(self) -> None:
        res = await verify_email("throwaway@mailinator.com")
        assert res.syntax_valid is True
        assert res.disposable is True
        assert res.reachable == "no"
        assert res.verified is False
        assert res.reason == "disposable_domain"

    @pytest.mark.asyncio
    async def test_role_account_detected(self) -> None:
        res = await verify_email("INFO+sales@ExampleCorp.in")
        assert res.normalized == "info+sales@examplecorp.in"
        assert res.role_account is True
        assert res.disposable is False
        assert res.verified is True

    @pytest.mark.asyncio
    async def test_smtp_probe_graceful_timeout_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(email_verifier, "_try_go_email_verifier", lambda e, t: None)
        monkeypatch.setattr(
            email_verifier, "_lookup_mx_sync", lambda d, t: (True, ("mx.example.in",))
        )

        def _timeout(*args, **kwargs):
            raise TimeoutError("timed out")

        monkeypatch.setattr(socket, "create_connection", _timeout)

        res = await verify_email("lead@example.in", allow_smtp_probe=True, timeout_s=0.5)
        assert res.smtp_status == "timeout"
        assert res.reachable == "unknown"
        assert res.verified is True

    @pytest.mark.asyncio
    async def test_smtp_probe_250_accepted_and_550_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(email_verifier, "_try_go_email_verifier", lambda e, t: None)
        monkeypatch.setattr(
            email_verifier, "_lookup_mx_sync", lambda d, t: (True, ("mx.example.in",))
        )
        monkeypatch.setattr(
            email_verifier,
            "_smtp_rcpt_probe_sync",
            lambda email, host, timeout_s: ("accepted", 250, "250 OK"),
        )
        ok = await verify_email("real@example.in", allow_smtp_probe=True)
        assert ok.smtp_status == "accepted"
        assert ok.smtp_code == 250
        assert ok.reachable == "yes"
        assert ok.verified is True

        monkeypatch.setattr(
            email_verifier,
            "_smtp_rcpt_probe_sync",
            lambda email, host, timeout_s: ("rejected", 550, "550 User unknown"),
        )
        bad = await verify_email("ghost@example.in", allow_smtp_probe=True)
        assert bad.smtp_status == "rejected"
        assert bad.smtp_code == 550
        assert bad.reachable == "no"
        assert bad.verified is False


class TestWaVerifier:
    def test_normalize_e164_indian_variants(self) -> None:
        assert normalize_e164("98765 43210") == "+919876543210"
        assert normalize_e164("098765-43210") == "+919876543210"
        assert normalize_e164("919876543210") == "+919876543210"
        assert normalize_e164("+91 9876543210") == "+919876543210"
        assert normalize_e164("00919876543210") == "+919876543210"
        # Invalid Indian mobile starting digit (< 6)
        assert normalize_e164("+915876543210") is None
        assert normalize_e164("12345") is None

    def test_build_wa_me_link(self) -> None:
        assert build_wa_me_link("+91 98765 43210") == "https://wa.me/919876543210"
        link = build_wa_me_link("9876543210", text="Hi there!")
        assert link == "https://wa.me/919876543210?text=Hi%20there%21"
        assert build_wa_me_link("invalid") is None

    def test_webhook_feedback_upgrades_and_blocks(self) -> None:
        status, conf, _ = evaluate_webhook_feedback("read")
        assert status == "verified"
        assert conf >= 90

        blocked_status, blocked_conf, _ = evaluate_webhook_feedback("failed", error_code=131026)
        assert blocked_status == "blocked"
        assert blocked_conf == 0

        res_ok = verify_whatsapp("9876543210", webhook_event="delivered")
        assert res_ok.tier_reached == 3
        assert res_ok.status == "verified"
        assert res_ok.wa_ready is True
        assert res_ok.indian_mobile is True

        res_bad = verify_whatsapp("9876543210", webhook_event="opted_out")
        assert res_bad.tier_reached == 3
        assert res_bad.status == "blocked"
        assert res_bad.wa_ready is False
