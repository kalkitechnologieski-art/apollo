"""LLM funnel stability: circuit breaker, strict output gate, deterministic fallback.

All provider calls are monkeypatched fakes ? no live network, no real keys.
Breaker state is module-global; tests reset it via the fixture below.
"""

from __future__ import annotations

import inspect
import json
import sqlite3 as _sq

import pytest

from collectors import ai_funnel as funnel
from collectors import llm_router


@pytest.fixture(autouse=True)
def _reset_breaker():
    funnel._BREAKER_STATE.clear()
    yield
    funnel._BREAKER_STATE.clear()


@pytest.fixture()
def _groq_only(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    for var in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY",
                "MISTRAL_API_KEY", "KALKI_OMNIROUTE_URL", "KALKI_FREE_LLM_URL",
                "KALKI_FREELLMAPI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


VALID_OBJ = {
    "is_buyer": True,
    "role": "consumer",
    "confidence": 82,
    "score_delta": 10,
    "urgency": "HOT",
    "niche": "vastu",
    "reason": "explicit buyer",
    "suggested_opener": "Hi, saw your requirement",
    "should_deep_enrich": True,
}

GRAY_TEXT = "I am looking for a vastu consultant for my new flat in Indore, please share charges and availability this week."


def _cache(tmp_path):
    return funnel.AIFunnelCache(path=str(tmp_path / "funnel.sqlite3"))


def test_validate_llm_obj_strictness():
    assert funnel._validate_llm_obj(VALID_OBJ) is True
    assert funnel._validate_llm_obj({"role": "consumer"}) is False  # no is_buyer
    assert funnel._validate_llm_obj({**VALID_OBJ, "is_buyer": "yes"}) is False
    assert funnel._validate_llm_obj({**VALID_OBJ, "confidence": 150}) is False
    assert funnel._validate_llm_obj({**VALID_OBJ, "confidence": True}) is False
    assert funnel._validate_llm_obj({**VALID_OBJ, "score_delta": 99}) is False
    assert funnel._validate_llm_obj({**VALID_OBJ, "urgency": "MEH"}) is False
    assert funnel._validate_llm_obj("not a dict") is False


def test_breaker_opens_after_threshold_and_half_opens():
    funnel._breaker_record("groq_free", False, now=100.0)
    funnel._breaker_record("groq_free", False, now=100.0)
    assert funnel._breaker_allows("groq_free", now=100.0) is True
    funnel._breaker_record("groq_free", False, now=100.0)
    assert funnel._breaker_allows("groq_free", now=100.0) is False
    assert funnel._breaker_allows("groq_free", now=159.0) is False
    # half-open after cooldown: one probe allowed; success closes it
    assert funnel._breaker_allows("groq_free", now=161.0) is True
    funnel._breaker_record("groq_free", True, now=161.0)
    assert funnel._breaker_state_allows if False else funnel._breaker_allows("groq_free", now=161.0) is True
    funnel._breaker_record("groq_free", False, now=162.0)
    assert funnel._breaker_allows("groq_free", now=162.0) is True  # counter was reset


def test_dead_provider_falls_back_deterministically_and_breaker_opens(_groq_only, monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(llm_router, "_call_openai_compat",
                        lambda *a, **k: calls.append(a[2] if len(a) > 2 else "") or None)
    cache = _cache(tmp_path)
    for _ in range(3):
        decision = funnel.judge_signal(GRAY_TEXT, cache=cache, force_llm=True)
        assert decision.provider == "deterministic_120_rules"
    # groq primary + fallback models: breaker (3 fails) opens during run 2,
    # so run 3 must make zero provider calls.
    assert len(calls) <= 4
    assert funnel._breaker_allows("groq_free") is False


def test_valid_provider_answer_wins_and_resets_breaker(_groq_only, monkeypatch, tmp_path):
    monkeypatch.setattr(llm_router, "_call_openai_compat",
                        lambda *a, **k: json.dumps(VALID_OBJ))
    decision = funnel.judge_signal(GRAY_TEXT, cache=_cache(tmp_path), force_llm=True)
    assert decision.provider == "groq_free"
    assert decision.is_buyer is True
    assert funnel._BREAKER_STATE.get("groq_free", {}).get("fails", 0) == 0


def test_invalid_shape_counts_as_provider_failure(_groq_only, monkeypatch, tmp_path):
    # is_buyer missing -> strict gate rejects -> deterministic, breaker records fail
    monkeypatch.setattr(llm_router, "_call_openai_compat",
                        lambda *a, **k: json.dumps({"role": "consumer", "confidence": 90}))
    decision = funnel.judge_signal(GRAY_TEXT, cache=_cache(tmp_path), force_llm=True)
    assert decision.provider == "deterministic_120_rules"
    assert funnel._BREAKER_STATE["groq_free"]["fails"] >= 1


def test_cache_hit_skips_providers(_groq_only, monkeypatch, tmp_path):
    cache = _cache(tmp_path)
    monkeypatch.setattr(llm_router, "_call_openai_compat",
                        lambda *a, **k: json.dumps(VALID_OBJ))
    first = funnel.judge_signal(GRAY_TEXT, cache=cache, force_llm=True)
    monkeypatch.setattr(llm_router, "_call_openai_compat",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call")))
    second = funnel.judge_signal(GRAY_TEXT, cache=cache, force_llm=True)
    assert first.provider == second.provider == "groq_free"
    assert second.cached is True


def test_judge_signature_has_no_new_required_params():
    sig = inspect.signature(funnel.judge_signal)
    required = [p for p in sig.parameters.values()
                if p.default is inspect.Parameter.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    assert [p.name for p in required] == ["raw_text"]


def test_judge_log_records_agreement(_groq_only, monkeypatch, tmp_path):
    cache = _cache(tmp_path)
    monkeypatch.setattr(llm_router, "_call_openai_compat",
                        lambda *a, **k: json.dumps(VALID_OBJ))
    decision = funnel.judge_signal(GRAY_TEXT, cache=cache, force_llm=True)
    assert decision.provider == "groq_free"
    con = _sq.connect(str(tmp_path / "funnel.sqlite3"))
    rows = con.execute(
        "SELECT provider, llm_role, agreed FROM judge_log").fetchall()
    con.close()
    assert len(rows) == 1
    provider, llm_role, agreed = rows[0]
    assert provider == "groq_free"
    assert llm_role == "consumer"
    assert agreed == 1  # LLM consumer verdict matches deterministic consumer role


def test_judge_log_records_fallback_without_null_agreement(_groq_only, monkeypatch, tmp_path):
    cache = _cache(tmp_path)
    monkeypatch.setattr(llm_router, "_call_openai_compat", lambda *a, **k: None)
    decision = funnel.judge_signal(GRAY_TEXT, cache=cache, force_llm=True)
    assert decision.provider == "deterministic_120_rules"
    con = _sq.connect(str(tmp_path / "funnel.sqlite3"))
    rows = con.execute(
        "SELECT provider, agreed FROM judge_log").fetchall()
    con.close()
    assert rows and rows[0][0] == "deterministic_120_rules"
    assert rows[0][1] is None  # no LLM verdict -> excluded from agreement rate
