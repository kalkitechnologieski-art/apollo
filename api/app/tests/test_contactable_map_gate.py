"""Tests for Contactable-Only Map Gate, map router strict_both, SQL guard, and SSE filtering."""

from __future__ import annotations

import asyncio
import json

import pytest
from app.routers import map as map_router
from app.routers import stream as stream_router
from app.schemas.ops import MapSignalOut
from app.services.contactable_map_gate import (
    BADGE_DUAL_GOLD,
    BADGE_EMAIL_OK,
    BADGE_WA_OK,
    classify_contactability,
    classify_row,
    micro_offset,
    passes_map_gate,
    sql_contactable_clause,
)
from app.services.tenant_store import MAP_SIGNALS, MAP_SIGNALS_STRICT
from starlette.requests import Request


class TestClassifyContactability:
    def test_dual_gold_when_verified_email_and_wa_ready(self) -> None:
        res = classify_contactability(
            email="founder@example.in",
            email_verified=True,
            phone="+919876543210",
            wa_verified=True,
            wa_status="delivered",
        )
        assert res.tier == "DUAL_GOLD"
        assert res.email_ready is True
        assert res.wa_ready is True
        assert res.badge == BADGE_DUAL_GOLD

    def test_single_ready_wa_only(self) -> None:
        res = classify_contactability(
            email=None,
            email_verified=False,
            phone="9876543210",
            wa_verified=True,
            wa_status=None,
        )
        assert res.tier == "SINGLE_READY"
        assert res.email_ready is False
        assert res.wa_ready is True
        assert res.badge == BADGE_WA_OK

    def test_single_ready_email_only(self) -> None:
        res = classify_contactability(
            email="buyer@company.co.in",
            email_verified=True,
            phone=None,
            wa_verified=False,
            wa_status=None,
        )
        assert res.tier == "SINGLE_READY"
        assert res.email_ready is True
        assert res.wa_ready is False
        assert res.badge == BADGE_EMAIL_OK

    def test_handle_only_when_neither_verified(self) -> None:
        res = classify_contactability(
            email="unverified@example.com",
            email_verified=False,
            phone="+919876543210",
            wa_verified=False,
            wa_status="opted_out",
        )
        assert res.tier == "HANDLE_ONLY"
        assert res.email_ready is False
        assert res.wa_ready is False
        assert res.badge is None

    def test_blocked_wa_status_131026_downgrades_dual_gold_to_email_only(self) -> None:
        res = classify_contactability(
            email="buyer@example.in",
            email_verified=True,
            phone="+919876543210",
            wa_verified=True,
            wa_status="131026",
        )
        assert res.tier == "SINGLE_READY"
        assert res.email_ready is True
        assert res.wa_ready is False
        assert res.badge == BADGE_EMAIL_OK

    def test_invalid_indian_mobile_prefix_rejected(self) -> None:
        res = classify_contactability(phone="+915123456789", wa_verified=True)
        assert res.tier == "HANDLE_ONLY"
        assert res.wa_ready is False


class TestGateAndJitter:
    def test_passes_map_gate_never_allows_handle_only(self) -> None:
        assert passes_map_gate("HANDLE_ONLY", strict_both=False) is False
        assert passes_map_gate("HANDLE_ONLY", strict_both=True) is False
        assert passes_map_gate("SINGLE_READY", strict_both=False) is True
        assert passes_map_gate("SINGLE_READY", strict_both=True) is False
        assert passes_map_gate("DUAL_GOLD", strict_both=False) is True
        assert passes_map_gate("DUAL_GOLD", strict_both=True) is True

    def test_micro_offset_deterministic_and_bounded(self) -> None:
        dy1, dx1 = micro_offset("entity-abc-123")
        dy2, dx2 = micro_offset("entity-abc-123")
        assert (dy1, dx1) == (dy2, dx2)
        assert -0.008 <= dy1 <= 0.008
        assert -0.008 <= dx1 <= 0.008
        assert map_router._micro_offset("entity-abc-123") == (dy1, dx1)

    def test_sql_contactable_clause_and_map_signals_constants(self) -> None:
        loose = sql_contactable_clause(strict_both=False, alias="e")
        strict = sql_contactable_clause(strict_both=True, alias="e")
        assert " OR " in loose
        assert " AND " in strict
        assert loose in MAP_SIGNALS
        assert strict in MAP_SIGNALS_STRICT
        with pytest.raises(ValueError):
            sql_contactable_clause(alias="e; DROP TABLE users;--")

    def test_map_signals_survives_the_dbapi_percent_formatting(self) -> None:
        """The driver runs `query % args`; a bare `%` in a LIKE pattern is a format error.

        Reproduced live: GET /map/signals answered 500 with
        `ValueError: unsupported format character '_'` before MariaDB saw the statement.
        """
        for statement in (MAP_SIGNALS, MAP_SIGNALS_STRICT):
            rendered = statement % tuple([None] * statement.count("%s"))
            assert "LIKE '%_@_%.__%'" in rendered


class TestMapAndStreamIntegration:
    def test_map_signal_excludes_handle_only_and_enriches_tiers(self) -> None:
        handle_only = {
            "id": "sig-1",
            "entity_id": "ent-1",
            "lat": 28.6139,
            "lng": 77.2090,
            "email": None,
            "phone": None,
        }
        assert map_router._map_signal(handle_only) is None

        wa_only = {
            "id": "sig-2",
            "entity_id": "ent-2",
            "lat": 28.6139,
            "lng": 77.2090,
            "email": None,
            "whatsapp_e164": "+919876543210",
            "consumer_score": 82,
        }
        out_loose = map_router._map_signal(wa_only, strict_both=False)
        assert isinstance(out_loose, MapSignalOut)
        assert out_loose.contact_tier == "SINGLE_READY"
        assert out_loose.wa_ready is True
        assert out_loose.email_ready is False
        assert out_loose.contact_badge == BADGE_WA_OK
        assert map_router._map_signal(wa_only, strict_both=True) is None

        dual = {
            "id": "sig-3",
            "entity_id": "ent-3",
            "lat": 19.0760,
            "lng": 72.8777,
            "email": "lead@acme.in",
            "phone_e164": "+919811122233",
            "consumer_score": 91,
        }
        out_dual = map_router._map_signal(dual, strict_both=True)
        assert out_dual is not None
        assert out_dual.contact_tier == "DUAL_GOLD"
        assert out_dual.contact_badge == BADGE_DUAL_GOLD
        assert out_dual.email_ready is True
        assert out_dual.wa_ready is True

    def test_classify_row_respects_explicit_false_flags(self) -> None:
        res = classify_row(
            {"email": "a@b.in", "email_verified": False, "phone": "+919876543210", "wa_verified": False}
        )
        assert res.tier == "HANDLE_ONLY"

    @pytest.mark.asyncio
    async def test_stream_map_filters_handle_only_and_strict_both(self) -> None:
        class _FakeSub:
            def __init__(self, items: list[dict]) -> None:
                self._items = items

            async def messages(self):
                for item in self._items:
                    yield item

        class _FakeSettings:
            sse_max_seconds = 0.2
            sse_heartbeat_s = 0.05

        class _FakeSvc:
            settings = _FakeSettings()

        class _FakeRequest:
            def __init__(self) -> None:
                self.calls = 0

            async def is_disconnected(self) -> bool:
                self.calls += 1
                return self.calls > 4

        payloads = [
            {"id": "1", "platform": "instagram", "signal_type": "comment", "score": 90},
            {
                "id": "2",
                "platform": "instagram",
                "signal_type": "comment",
                "score": 90,
                "phone": "+919876543210",
            },
            {
                "id": "3",
                "platform": "instagram",
                "signal_type": "comment",
                "score": 90,
                "email": "ok@domain.in",
                "phone": "+919876543210",
            },
        ]

        frames_loose: list[str] = []
        async for chunk in stream_router._pump_map(
            _FakeRequest(),  # type: ignore[arg-type]
            _FakeSvc(),
            _FakeSub(payloads),
            platform=None,
            signal_type=None,
            min_score=0,
            strict_both=False,
        ):
            if chunk.startswith("event: signal_dot"):
                frames_loose.append(chunk)
        assert len(frames_loose) == 2
        parsed_loose = [json.loads(f.split("data: ", 1)[1]) for f in frames_loose]
        assert {p["id"] for p in parsed_loose} == {"2", "3"}
        assert parsed_loose[0]["contact_badge"] == BADGE_WA_OK
        assert parsed_loose[1]["contact_badge"] == BADGE_DUAL_GOLD

        frames_strict: list[str] = []
        async for chunk in stream_router._pump_map(
            _FakeRequest(),  # type: ignore[arg-type]
            _FakeSvc(),
            _FakeSub(payloads),
            platform=None,
            signal_type=None,
            min_score=0,
            strict_both=True,
        ):
            if chunk.startswith("event: signal_dot"):
                frames_strict.append(chunk)
        assert len(frames_strict) == 1
        assert json.loads(frames_strict[0].split("data: ", 1)[1])["id"] == "3"
        # Ensure starlette Request import isn't flagged as unused if inspected.
        assert Request is not None
        assert asyncio is not None
