"""Unit tests for Smart Identity Confidence Formula, 6-layer DAG, tool registry & memory guard."""

from __future__ import annotations

import pytest

from collectors import memory
from collectors.identity_confidence import (
    ACTIVE_OSINT_TOOLS,
    DROPPED_OSINT_TOOLS,
    ENRICHMENT_DAG,
    HARD_REJECT_SCORE,
    MERGE_THRESHOLD,
    IdentitySignals,
    assert_tool_allowed,
    compute_identity_confidence,
    get_layer_summary,
    should_advance_layer,
)


class TestToolRegistry:
    def test_expected_keep_and_drop_sets_are_disjoint(self) -> None:
        assert len(ACTIVE_OSINT_TOOLS) == 20
        assert DROPPED_OSINT_TOOLS == {
            "nexfil",
            "detectdee",
            "ghosttrack",
            "userrecon",
            "socialpath",
            "thorndyke",
            "tookie-osint",
        }
        assert ACTIVE_OSINT_TOOLS.isdisjoint(DROPPED_OSINT_TOOLS)

    @pytest.mark.parametrize("dropped", sorted(DROPPED_OSINT_TOOLS))
    def test_assert_tool_allowed_rejects_dropped_tools(self, dropped: str) -> None:
        with pytest.raises(ValueError, match="permanently dropped"):
            assert_tool_allowed(dropped)

    def test_assert_tool_allowed_accepts_active_tools_and_normalizes(self) -> None:
        assert assert_tool_allowed("Scrapling") == "scrapling"
        assert assert_tool_allowed("email_verifier") == "email-verifier"
        assert assert_tool_allowed("Ominis-OSINT") == "ominis-osint"
        with pytest.raises(ValueError, match="not in ACTIVE_OSINT_TOOLS"):
            assert_tool_allowed("unknown-scraper-xyz")

    def test_memory_guard_stays_1100m_with_zero_dropped_tools(self) -> None:
        assert memory.TIER2_MEMORY_MAX_MB == 1100
        assert memory.TIER2_MEM_FLOOR_MB == 1100
        all_allowlisted = {v.lower() for v in memory.TOOL_ALLOWLIST.values()} | {
            k.lower() for k in memory.TOOL_ALLOWLIST
        }
        assert all_allowlisted.isdisjoint(DROPPED_OSINT_TOOLS)


class TestIdentityConfidenceFormula:
    def test_merge_when_score_reaches_75(self) -> None:
        res = compute_identity_confidence(
            IdentitySignals(verified_phone_match=True, verified_email_match=True)
        )
        assert res.score >= MERGE_THRESHOLD
        assert res.decision == "merge"
        assert res.should_merge is True
        assert res.hard_rejected is False

    def test_soft_signals_alone_do_not_merge(self) -> None:
        res = compute_identity_confidence(
            IdentitySignals(full_name_match=True, city_or_pin_match=True, handle_exact_match=True)
        )
        assert res.score < MERGE_THRESHOLD
        assert res.decision == "review"
        assert res.should_merge is False

    @pytest.mark.parametrize(
        "flag",
        [
            "conflicting_permanent_uid",
            "conflicting_gstin",
            "conflicting_email_domain",
            "conflicting_verified_phone",
            "is_known_rival",
            "is_bot_account",
        ],
    )
    def test_hard_reject_overrides_strong_positive_matches(self, flag: str) -> None:
        kwargs = {
            "permanent_uid_match": True,
            "gstin_match": True,
            "verified_phone_match": True,
            "verified_email_match": True,
            flag: True,
        }
        res = compute_identity_confidence(IdentitySignals(**kwargs))
        assert res.score == HARD_REJECT_SCORE
        assert res.decision == "reject"
        assert res.hard_rejected is True
        assert res.should_merge is False


class TestSixLayerDAG:
    def test_dag_has_six_layers_and_summary(self) -> None:
        assert len(ENRICHMENT_DAG) == 6
        summary = get_layer_summary()
        assert [s["layer"] for s in summary] == [1, 2, 3, 4, 5, 6]

    def test_layer_gating_rules(self) -> None:
        assert should_advance_layer(1, confidence_score=0, completed_layers=set()) == (True, "allowed")
        ok, reason = should_advance_layer(2, confidence_score=30, completed_layers=set())
        assert ok is False and "missing_dependencies" in reason
        ok, reason = should_advance_layer(2, confidence_score=10, completed_layers={1})
        assert ok is False and "confidence_below_gate" in reason
        ok, reason = should_advance_layer(
            4, confidence_score=80, completed_layers={1, 2, 3}, contact_consent=False
        )
        assert ok is False and reason == "contact_consent_required"
        assert should_advance_layer(
            4, confidence_score=80, completed_layers={1, 2, 3}, contact_consent=True
        ) == (True, "allowed")
        assert should_advance_layer(
            6, confidence_score=80, completed_layers={1, 2, 3, 4, 5}, contact_consent=True
        ) == (True, "allowed")
        ok, reason = should_advance_layer(
            6, confidence_score=80, completed_layers={1, 2, 3, 4, 5}, hard_rejected=True
        )
        assert ok is False and reason == "hard_rejected"
