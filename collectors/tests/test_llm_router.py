"""Unified free-LLM router: waterfall order, breaker integration, health shape.

Provider HTTP calls are monkeypatched fakes ? no live network, no real keys.
"""

from __future__ import annotations

import json

import pytest

from collectors import llm_router as router


@pytest.fixture(autouse=True)
def _reset_breaker():
    router._BREAKER_STATE.clear()
    yield
    router._BREAKER_STATE.clear()


@pytest.fixture()
def _groq_only(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    for var in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY",
                "MISTRAL_API_KEY", "KALKI_OMNIROUTE_URL", "KALKI_FREE_LLM_URL",
                "KALKI_FREELLMAPI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_configured_providers_env_gated(_groq_only):
    assert router.configured_providers() == ["groq_free"]


def test_build_attempts_order_local_first(monkeypatch):
    for var in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY", "MISTRAL_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("KALKI_FREELLMAPI_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("KALKI_FREELLMAPI_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "g")
    attempts = router.build_attempts("hi")
    names = [n for n, _ in attempts]
    assert names[0] == "omniroute_or_freellmapi"
    assert names[1:3] == ["groq_free", "groq_free"]  # primary + fallback model


def test_llm_complete_success_records_provider(_groq_only, monkeypatch):
    monkeypatch.setattr(router, "_call_openai_compat", lambda *a, **k: "hello from groq")
    result = router.llm_complete("say hi", max_tokens=20)
    assert result.ok is True
    assert result.provider == "groq_free"
    assert result.text == "hello from groq"
    assert result.attempts_made == 1


def test_llm_complete_require_json_rejects_plain_text(_groq_only, monkeypatch):
    monkeypatch.setattr(router, "_call_openai_compat", lambda *a, **k: "not json at all")
    result = router.llm_complete("give json", require_json=True)
    assert result.ok is False
    assert result.text is None


def test_llm_complete_breaker_skips_open_provider(_groq_only, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(router, "_call_openai_compat",
                        lambda *a, **k: calls.append(1) or None)
    for _ in range(3):
        router.llm_complete("x")  # 2 attempts each (primary+fallback) -> breaker opens
    before = len(calls)
    result = router.llm_complete("x")
    assert result.ok is False
    assert result.attempts_made == 0
    assert result.breaker_skipped >= 1
    assert len(calls) == before  # no new provider calls while open


def test_provider_health_shape(_groq_only):
    router.breaker_record("groq_free", False, now=router.time.monotonic())
    health = {h["provider"]: h for h in router.provider_health()}
    assert health["groq_free"]["configured"] is True
    assert health["groq_free"]["fails"] == 1
    assert health["groq_free"]["breaker_open"] is False
    assert health["gemini_free"]["configured"] is False
    # no key-shaped values ever leak into health output
    assert "test-key" not in json.dumps(router.provider_health())


def test_llm_complete_no_providers_is_honest_failure(monkeypatch):
    for var in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY",
                "MISTRAL_API_KEY", "KALKI_OMNIROUTE_URL", "KALKI_FREE_LLM_URL",
                "KALKI_FREELLMAPI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    result = router.llm_complete("nobody home")
    assert result.ok is False
    assert result.attempts_made == 0
    assert result.provider == ""

