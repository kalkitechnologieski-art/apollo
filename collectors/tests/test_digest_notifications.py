"""Digest composer: LLM-first Hinglish prime notification, template fallback."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location(
    "digest_notifications", ROOT / "scripts" / "digest-notifications.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

FACTS = {
    "new_leads_today": 415,
    "enriched_today": 896,
    "verified_contacts": 1204,
    "pending_approvals": 2,
    "failed_jobs_24h": 0,
    "hot_leads": 4495,
}


def _fake_llm(payload: dict, provider="gemini_free"):
    def _complete(prompt, **kw):
        return SimpleNamespace(
            ok=True, provider=provider, text=json.dumps(payload),
            attempts_made=1, breaker_skipped=0)

    return _complete


def test_fallback_digest_from_facts():
    title, body = mod.fallback_digest(FACTS)
    assert "hisab" not in title  # ASCII-safe check below instead
    assert "415" in body and "896" in body and "2 approval" in body
    assert "http" not in body.lower()


def test_fallback_digest_empty_state():
    title, body = mod.fallback_digest({
        "new_leads_today": 0, "enriched_today": 0, "verified_contacts": 0,
        "pending_approvals": 0, "failed_jobs_24h": 0, "hot_leads": 0})
    assert title and body
    assert "http" not in body.lower()


def test_compose_prefers_valid_llm_output():
    fake = _fake_llm({"title_hi": "Aaj ka hisaab", "body_hi": "415 naye leads aaye, 896 enrich hue."})
    title, body, source = mod.compose_digest(FACTS, llm_complete=fake)
    assert source == "gemini_free"
    assert body.startswith("415")


def test_compose_falls_back_on_invalid_llm_output():
    fake = _fake_llm({"title_hi": "x"})  # body missing -> invalid
    title, body, source = mod.compose_digest(FACTS, llm_complete=fake)
    assert source == "template"
    assert "415" in body


def test_compose_falls_back_when_llm_fails():
    def dead(prompt, **kw):
        return SimpleNamespace(ok=False, provider="", text=None, attempts_made=6, breaker_skipped=0)

    title, body, source = mod.compose_digest(FACTS, llm_complete=dead)
    assert source == "template"
    assert title

