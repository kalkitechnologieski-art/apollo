"""AI status composer: instant whole-platform status in short Hinglish pointers.

One soft LLM call (free-tier waterfall: Gemini -> Groq -> OpenRouter) turns
live facts into a compact status notification. Anti-hallucination guard:
every number in the LLM body must appear in the facts dict, otherwise the
deterministic template is used. No facts are ever invented by the template
either ? it is built from the same dict.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Any, Callable

_NUMBER_RE = re.compile(r"\d[\d,]*")

SYSTEM = (
    "Tum KALKI platform ke AI status writer ho. Sirf JSON do: "
    '{"title_hi": "...", "body_hi": "..."}. Hinglish me likho (Hindi Roman). '
    "title_hi: zyada se zyada 6 shabd. body_hi: 3-5 lines, har line '? ' se shuru, "
    "exact numbers ke saath. Pehle 'Ho gaya:' wali lines (aaj ke leads/enriched/verified), "
    "phir 'Abhi chal raha hai:' wali lines (running/queued jobs, pending approvals). "
    "Sirf diye gaye facts ke numbers use karo, koi number invent mat karo. "
    "Koi emoji nahi, koi link nahi, koi English jargon nahi."
)


def _extract_json(raw: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _gemini_text(prompt: str) -> str | None:
    key = os.environ.get("GEMINI_API_KEY") or ""
    if not key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    payload = {
        "contents": [{"parts": [{"text": f"{SYSTEM}\n{prompt}"}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 300, "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "KalkiAIStatus/1.0"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return str(data["candidates"][0]["content"]["parts"][0]["text"])
    except Exception:  # noqa: BLE001
        return None


def _openai_text(base: str, key: str, model: str, prompt: str) -> str | None:
    url = base.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "max_tokens": 300,
        "response_format": {"type": "json_object"},
    }
    headers = {"Content-Type": "application/json", "User-Agent": "KalkiAIStatus/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return str(data["choices"][0]["message"]["content"])
    except Exception:  # noqa: BLE001
        return None


def _default_attempts(prompt: str) -> list[tuple[str, Callable[[], str | None]]]:
    out: list[tuple[str, Callable[[], str | None]]] = []
    if os.environ.get("GEMINI_API_KEY"):
        out.append(("gemini_free", lambda: _gemini_text(prompt)))
    if os.environ.get("GROQ_API_KEY"):
        key = os.environ["GROQ_API_KEY"]
        out.append(("groq_free", lambda: _openai_text(
            "https://api.groq.com/openai/v1", key,
            os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"), prompt)))
        out.append(("groq_free", lambda: _openai_text(
            "https://api.groq.com/openai/v1", key, "qwen/qwen3.8-27b", prompt)))
    if os.environ.get("OPENROUTER_API_KEY"):
        key = os.environ["OPENROUTER_API_KEY"]
        out.append(("openrouter_free", lambda: _openai_text(
            "https://openrouter.ai/api/v1", key,
            os.environ.get("OPENROUTER_MODEL", "google/gemma-4-31b-it:free"), prompt)))
    return out


def validate_numbers(body: str, facts: dict[str, Any]) -> bool:
    """Every integer in the body must be a fact value (or its int-truncation)."""
    allowed: set[int] = set()
    for v in facts.values():
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            allowed.add(v)
        elif isinstance(v, float):
            allowed.add(int(v))
    for tok in _NUMBER_RE.findall(body or ""):
        try:
            n = int(tok.replace(",", ""))
        except ValueError:
            continue
        if n not in allowed:
            return False
    return True


def template_status(facts: dict[str, Any]) -> tuple[str, str]:
    """Deterministic pointer-format status from the same facts."""
    lines = [
        f"? Ho gaya: {facts.get('leads_today', 0)} naye leads aaye, "
        f"{facts.get('enriched_today', 0)} enrich hue",
        f"? Verified contacts: {facts.get('verified_contacts', 0)} ? "
        f"Hot leads: {facts.get('hot_leads', 0)} ? Dual channel: {facts.get('dual_channel', 0)}",
        f"? Abhi chal raha hai: {facts.get('jobs_running', 0)} kaam chal raha hai, "
        f"{facts.get('jobs_queued', 0)} queue me hai",
    ]
    if facts.get("pending_taps"):
        lines.append(f"? Ruka hua: {facts['pending_taps']} approval aapke tap ka wait kar raha hai")
    if facts.get("jobs_failed_24h"):
        lines.append(f"? Atka hua: {facts['jobs_failed_24h']} kaam fail hue (24 ghante me)")
    if facts.get("top_city_count"):
        lines.append(f"? Sabse zyada demand: {facts.get('top_city_name', '')} ({facts['top_city_count']})")
    return "Abhi ka haal", "\n".join(lines)


def compose_ai_status(
    facts: dict[str, Any],
    *,
    attempt_fn: Callable[[str], list[tuple[str, Callable[[], str | None]]]] | None = None,
) -> tuple[str, str, str]:
    """(title_hi, body_hi, source). LLM first (number-guarded), template last."""
    prompt = "Facts (JSON): " + json.dumps(facts, ensure_ascii=False, sort_keys=True)
    build = attempt_fn or _default_attempts
    try:
        attempts = build(prompt)
    except Exception:  # noqa: BLE001
        attempts = []
    for provider, attempt in attempts:
        try:
            raw = attempt()
        except Exception:  # noqa: BLE001
            raw = None
        obj = _extract_json(raw or "")
        if not obj:
            continue
        title = str(obj.get("title_hi") or "").strip()
        body = str(obj.get("body_hi") or "").strip()
        if not title or not body or len(title) > 120 or len(body) > 900:
            continue
        if "http" in (title + body).lower():
            continue
        if not validate_numbers(body, facts):
            continue
        return title, body, provider
    title, body = template_status(facts)
    return title, body, "template"

