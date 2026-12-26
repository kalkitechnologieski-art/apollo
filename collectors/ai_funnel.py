"""PII-Safe Free LLM API Funnel Judge & Hinglish/English Reply Drafter.

Only invoked for **gray-zone** signals (or top high-ticket leads) after the
0-token :mod:`collectors.scenario_engine` runs — cutting LLM usage by 80-90%.

Privacy & Reliability Guarantees:
  - Strips emails, phone numbers, URLs, and 6-digit PINs before any outbound LLM call.
  - SQLite SHA-256 response cache so identical text is never judged twice.
  - Strict hourly/daily call cap so free-tier quotas never get exhausted.
  - Automatic multi-provider Free LLM waterfall:
      1. ``KALKI_OMNIROUTE_URL`` / ``KALKI_FREE_LLM_URL`` (OpenAI-compatible local/tunnel)
      2. Groq Free Tier (``GROQ_API_KEY`` → ``llama-3.3-70b-versatile``)
      3. Google Gemini Free Tier (``GEMINI_API_KEY`` → ``gemini-2.5-flash``)
      4. OpenRouter Free Tier (``OPENROUTER_API_KEY`` → ``meta-llama/llama-3.3-70b-instruct:free``)
      5. Cerebras Free Tier (``CEREBRAS_API_KEY`` → ``llama-3.3-70b``)
      6. Mistral Free Tier (``MISTRAL_API_KEY`` → ``mistral-small-latest``)
      7. Deterministic fallback (never crashes or blocks the live pipeline!)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from collectors.scenario_engine import ScenarioVerdict, evaluate_scenarios

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12}")
_PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-()]{8,16}\d)")
_URL_RE = re.compile(r"https?://\S+", re.I)
_PIN_RE = re.compile(r"\b[1-8]\d{5}\b")


@dataclass(frozen=True, slots=True)
class AIFunnelDecision:
    is_buyer: bool
    role: str  # consumer | competitor | suppressed
    confidence: int  # 0..100
    score_delta: int  # -40..+25
    urgency: str  # HOT | WARM | COLD | KILL
    niche: str
    city_clue: str | None
    reason: str
    suggested_opener: str
    should_deep_enrich: bool
    provider: str
    cached: bool = False


def redact_pii(text: str) -> str:
    """Remove emails, phones, URLs, and PINs before sending text to any external LLM."""
    s = _URL_RE.sub("[URL]", text or "")
    s = _EMAIL_RE.sub("[EMAIL]", s)
    s = _PHONE_RE.sub("[PHONE]", s)
    s = _PIN_RE.sub("[PIN]", s)
    return re.sub(r"\s+", " ", s).strip()[:700]


def _prompt_for(redacted: str, verdict: ScenarioVerdict) -> str:
    return (
        "Classify this anonymized Indian/NRI social comment, review, or business launch signal.\n"
        "Role rule: 'consumer' includes BOTH individuals AND B2B businesses/developers/builders/interior designers/architects "
        "seeking Astrology, Vastu, websites, CRM, or leads. 'competitor' is ONLY rival astrologers/pandits/vastu consultants/"
        "tarot readers/agencies promoting their own services. 'suppressed' is spam/noise/opt-out.\n"
        f"Rule-engine baseline: family={verdict.primary_family}, scenario={verdict.primary_scenario_id} "
        f"({verdict.primary_label}), score={verdict.intent_score}.\n"
        "Respond ONLY with valid JSON keys:\n"
        '{"is_buyer":bool,"role":"consumer"|"competitor"|"suppressed","confidence":0-100,'
        '"score_delta":-40..25,"urgency":"HOT"|"WARM"|"COLD"|"KILL",'
        '"niche":"astrology"|"vastu"|"real_estate"|"interior_design"|"tech_saas"|"jewellery"|"local_pain"|"other",'
        '"city_clue":string|null,"reason":string(<=120 chars),'
        '"suggested_opener":string(<=180 chars, helpful non-spammy Hinglish or English),'
        '"should_deep_enrich":bool}\n'
        f"SIGNAL: {redacted}"
    )


def _extract_json(raw: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _call_openai_compat(base_url: str, api_key: str, model: str, prompt: str, *, timeout_s: float = 12.0) -> str | None:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a strict JSON lead-qualification judge. Output JSON only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "max_tokens": 600,
    }
    headers = {"Content-Type": "application/json", "User-Agent": "KalkiAIFunnel/2.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return str(data["choices"][0]["message"]["content"])
    except Exception:
        return None


def _call_gemini(api_key: str, model: str, prompt: str, *, timeout_s: float = 12.0) -> str | None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 600, "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "KalkiAIFunnel/2.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return str(data["candidates"][0]["content"]["parts"][0]["text"])
    except Exception:
        return None


def available_providers() -> list[str]:
    names: list[str] = []
    if os.environ.get("KALKI_OMNIROUTE_URL") or os.environ.get("KALKI_FREE_LLM_URL") or os.environ.get("KALKI_FREELLMAPI_BASE_URL"):
        names.append("omniroute_or_freellmapi")
    if os.environ.get("GROQ_API_KEY"):
        names.append("groq_free")
    if os.environ.get("GEMINI_API_KEY"):
        names.append("gemini_free")
    if os.environ.get("OPENROUTER_API_KEY"):
        names.append("openrouter_free")
    if os.environ.get("CEREBRAS_API_KEY"):
        names.append("cerebras_free")
    if os.environ.get("MISTRAL_API_KEY"):
        names.append("mistral_free")
    return names


class AIFunnelCache:
    """Tiny SQLite response cache + hourly/daily rate cap for zero-waste Free LLM calls."""

    def __init__(self, path: str = "/tmp/kalki_ai_funnel_cache.sqlite3", max_per_hour: int = 60, max_per_day: int = 500) -> None:
        self.path = path
        self.max_per_hour = max_per_hour
        self.max_per_day = max_per_day
        self._init()

    def _init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, provider TEXT NOT NULL, created_at TEXT NOT NULL)"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS usage (bucket TEXT PRIMARY KEY, hits INTEGER NOT NULL)"
            )

    def get(self, key: str) -> tuple[dict[str, Any], str] | None:
        with sqlite3.connect(self.path) as con:
            row = con.execute("SELECT payload, provider FROM cache WHERE key = ?", (key,)).fetchone()
            if row:
                return json.loads(row[0]), str(row[1])
        return None

    def can_call(self) -> bool:
        now = datetime.now(timezone.utc)
        hkey = "h:" + now.strftime("%Y-%m-%d-%H")
        dkey = "d:" + now.strftime("%Y-%m-%d")
        with sqlite3.connect(self.path) as con:
            hh = con.execute("SELECT hits FROM usage WHERE bucket = ?", (hkey,)).fetchone()
            dd = con.execute("SELECT hits FROM usage WHERE bucket = ?", (dkey,)).fetchone()
            return (hh[0] if hh else 0) < self.max_per_hour and (dd[0] if dd else 0) < self.max_per_day

    def put(self, key: str, payload: dict[str, Any], provider: str) -> None:
        now = datetime.now(timezone.utc)
        hkey = "h:" + now.strftime("%Y-%m-%d-%H")
        dkey = "d:" + now.strftime("%Y-%m-%d")
        with sqlite3.connect(self.path) as con:
            con.execute(
                "INSERT OR REPLACE INTO cache VALUES (?,?,?,?)",
                (key, json.dumps(payload, separators=(",", ":")), provider, now.isoformat()),
            )
            con.execute("INSERT INTO usage VALUES (?,1) ON CONFLICT(bucket) DO UPDATE SET hits=hits+1", (hkey,))
            con.execute("INSERT INTO usage VALUES (?,1) ON CONFLICT(bucket) DO UPDATE SET hits=hits+1", (dkey,))


def _deterministic_decision(verdict: ScenarioVerdict) -> AIFunnelDecision:
    cities = verdict.clues.get("cities")
    city_clue = str(cities[0]) if isinstance(cities, list) and cities else None
    is_buyer = verdict.entity_role == "consumer" and verdict.intent_score >= 50
    return AIFunnelDecision(
        is_buyer=is_buyer,
        role=verdict.entity_role,
        confidence=min(92, max(45, verdict.intent_score)),
        score_delta=0,
        urgency="KILL" if verdict.urgency_tier == "KILL" else ("HOT" if verdict.intent_score >= 80 else ("WARM" if verdict.intent_score >= 62 else "COLD")),
        niche=verdict.primary_family,
        city_clue=city_clue,
        reason=f"Rule {verdict.primary_scenario_id}: {verdict.primary_label}"[:120],
        suggested_opener=verdict.suggested_angle[:180],
        should_deep_enrich=verdict.entity_role == "consumer" and verdict.intent_score >= 68,
        provider="deterministic_120_rules",
        cached=False,
    )


def judge_signal(
    raw_text: str,
    *,
    verdict: ScenarioVerdict | None = None,
    cache: AIFunnelCache | None = None,
    force_llm: bool = False,
) -> AIFunnelDecision:
    """Run the 120-scenario gate first, then invoke Free LLM API only when ambiguous or forced."""
    v = verdict or evaluate_scenarios(raw_text)
    if not force_llm and not v.needs_ai_judge:
        return _deterministic_decision(v)

    redacted = redact_pii(raw_text)
    if len(redacted) < 20:
        return _deterministic_decision(v)

    c_key = hashlib.sha256(f"v2:{v.primary_scenario_id}:{redacted}".encode("utf-8")).hexdigest()
    ai_cache = cache or AIFunnelCache()
    hit = ai_cache.get(c_key)
    if hit:
        obj, prov = hit
        return _to_decision(obj, prov, v, cached=True)

    if not ai_cache.can_call() or not available_providers():
        return _deterministic_decision(v)

    prompt = _prompt_for(redacted, v)
    raw_resp: str | None = None
    used_provider = ""

    # Free LLM API waterfall (fastest free tiers first)
    local_url = (
        os.environ.get("KALKI_OMNIROUTE_URL")
        or os.environ.get("KALKI_FREE_LLM_URL")
        or os.environ.get("KALKI_FREELLMAPI_BASE_URL")
        or ""
    )
    if local_url and raw_resp is None:
        raw_resp = _call_openai_compat(
            local_url,
            os.environ.get("KALKI_FREE_LLM_KEY") or os.environ.get("KALKI_FREELLMAPI_KEY", ""),
            os.environ.get("KALKI_FREE_LLM_MODEL", "auto"),
            prompt,
            timeout_s=10.0,
        )
        used_provider = "omniroute_or_freellmapi"

    if os.environ.get("GROQ_API_KEY") and raw_resp is None:
        raw_resp = _call_openai_compat(
            "https://api.groq.com/openai/v1",
            os.environ["GROQ_API_KEY"],
            os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
            prompt,
        )
        if raw_resp is None:
            raw_resp = _call_openai_compat(
                "https://api.groq.com/openai/v1",
                os.environ["GROQ_API_KEY"],
                "qwen/qwen3.8-27b",
                prompt,
            )
        used_provider = "groq_free"

    if os.environ.get("GEMINI_API_KEY") and raw_resp is None:
        raw_resp = _call_gemini(
            os.environ["GEMINI_API_KEY"],
            os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite"),
            prompt,
        )
        if raw_resp is None:
            raw_resp = _call_gemini(
                os.environ["GEMINI_API_KEY"],
                "gemini-flash-latest",
                prompt,
            )
        used_provider = "gemini_free"

    if os.environ.get("OPENROUTER_API_KEY") and raw_resp is None:
        raw_resp = _call_openai_compat(
            "https://openrouter.ai/api/v1",
            os.environ["OPENROUTER_API_KEY"],
            os.environ.get("OPENROUTER_MODEL", "google/gemma-4-31b-it:free"),
            prompt,
        )
        used_provider = "openrouter_free"

    if os.environ.get("CEREBRAS_API_KEY") and raw_resp is None:
        raw_resp = _call_openai_compat(
            "https://api.cerebras.ai/v1",
            os.environ["CEREBRAS_API_KEY"],
            os.environ.get("CEREBRAS_MODEL", "llama-3.3-70b"),
            prompt,
        )
        used_provider = "cerebras_free"

    if os.environ.get("MISTRAL_API_KEY") and raw_resp is None:
        raw_resp = _call_openai_compat(
            "https://api.mistral.ai/v1",
            os.environ["MISTRAL_API_KEY"],
            os.environ.get("MISTRAL_MODEL", "mistral-small-latest"),
            prompt,
        )
        used_provider = "mistral_free"

    parsed = _extract_json(raw_resp or "")
    if not parsed:
        return _deterministic_decision(v)

    ai_cache.put(c_key, parsed, used_provider)
    return _to_decision(parsed, used_provider, v, cached=False)


def _to_decision(obj: dict[str, Any], provider: str, v: ScenarioVerdict, *, cached: bool) -> AIFunnelDecision:
    role = str(obj.get("role") or v.entity_role)
    if role not in ("consumer", "competitor", "suppressed"):
        role = v.entity_role
    urgency = str(obj.get("urgency") or v.urgency_tier).upper()
    if urgency not in ("HOT", "WARM", "COLD", "KILL"):
        urgency = "WARM" if v.intent_score >= 62 else "COLD"
    try:
        delta = max(-40, min(25, int(obj.get("score_delta") or 0)))
    except Exception:
        delta = 0
    try:
        conf = max(0, min(100, int(obj.get("confidence") or 60)))
    except Exception:
        conf = 60
    city = obj.get("city_clue")
    return AIFunnelDecision(
        is_buyer=bool(obj.get("is_buyer", role == "consumer")),
        role=role,
        confidence=conf,
        score_delta=delta,
        urgency=urgency,
        niche=str(obj.get("niche") or v.primary_family)[:32],
        city_clue=(str(city)[:80] if city else None),
        reason=str(obj.get("reason") or v.primary_label)[:120],
        suggested_opener=str(obj.get("suggested_opener") or v.suggested_angle)[:180],
        should_deep_enrich=bool(obj.get("should_deep_enrich", role == "consumer")),
        provider=provider,
        cached=cached,
    )
