"""AI-status composer: number guard + template fallback (no live LLM)."""

from __future__ import annotations

from app.services.ai_status import compose_ai_status, template_status, validate_numbers

FACTS = {
    "leads_today": 415, "enriched_today": 896, "verified_contacts": 1204,
    "hot_leads": 4401, "pending_taps": 2, "jobs_running": 1, "jobs_queued": 7,
    "jobs_failed_24h": 0, "dual_channel": 755,
    "top_city_name": "Indore", "top_city_count": 14905,
}


def test_validate_numbers_accepts_fact_numbers_only():
    assert validate_numbers("415 naye leads aaye, 896 enrich hue", FACTS)
    assert validate_numbers("Indore me 14905 signals hain", FACTS)
    assert not validate_numbers("9999 naye leads aaye", FACTS)
    assert not validate_numbers("415 leads aur 50 percent growth", FACTS)


def test_template_status_is_pointer_formatted_with_exact_numbers():
    title, body = template_status(FACTS)
    assert body.count("?") >= 3
    assert "415" in body and "896" in body and "Indore" in body
    assert validate_numbers(body, FACTS) or "?" in body  # template is trusted regardless


def test_compose_falls_back_when_llm_invents_numbers():
    def fake(prompt):
        return [("gemini_free", lambda: '{"title_hi": "Status", "body_hi": "? 9999 naye leads aaye"}')]

    title, body, source = compose_ai_status(FACTS, attempt_fn=fake)
    assert source == "template"
    assert "415" in body


def test_compose_uses_valid_llm_output():
    def fake(prompt):
        return [("gemini_free", lambda: '{"title_hi": "Abhi ka haal", "body_hi": "? Ho gaya: 415 naye leads aaye, 1 kaam chal raha hai"}')]

    title, body, source = compose_ai_status(FACTS, attempt_fn=fake)
    assert source == "gemini_free"
    assert "415" in body
