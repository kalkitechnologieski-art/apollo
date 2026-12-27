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
import threading
import time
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


from collectors.llm_router import (  # noqa: E402 - single free-LLM orchestration home
    BREAKER_COOLDOWN_S,
    BREAKER_FAILURE_THRESHOLD,
    _BREAKER_STATE,
    _call_gemini,
    _call_openai_compat,
    build_attempts,
    configured_providers,
)
from collectors.llm_router import breaker_allows as _breaker_allows  # noqa: E402
from collectors.llm_router import breaker_record as _breaker_record  # noqa: E402
from collectors.llm_router import extract_json_object as _extract_json  # noqa: E402
from collectors.llm_router import validate_llm_obj as _validate_llm_obj  # noqa: E402

available_providers = configured_providers

_JUDGE_SYSTEM = "You are a strict JSON lead-qualification judge. Output JSON only."


class AIFunnelCache:
    """Tiny SQLite response cache + hourly/daily rate cap for zero-waste Free LLM calls."""

    def __init__(self, path: str | None = None, max_per_hour: int = 60, max_per_day: int = 500) -> None:
        # Path overridable via env so the cache + judge_log persist on a
        # mounted volume (worker collector-cache / cron state dir) instead
        # of dying with the container tmpfs.
        self.path = path or os.environ.get("KALKI_AI_FUNNEL_CACHE_PATH") or "/tmp/kalki_ai_funnel_cache.sqlite3"
        self.max_per_hour = max_per_hour
        self.max_per_day = max_per_day
        try:
            self._init()
        except (OSError, sqlite3.OperationalError):
            # Configured path exists but is not writable by this uid (e.g.
            # root-owned cache volume): tmpfs fallback instead of a dead funnel.
            self.path = "/tmp/kalki_ai_funnel_cache.sqlite3"
            self._init()

    def _init(self) -> None:
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Configured volume parent not writable by this uid (e.g. root-owned
            # cache volume): fall back to container tmpfs rather than failing.
            self.path = "/tmp/kalki_ai_funnel_cache.sqlite3"
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, provider TEXT NOT NULL, created_at TEXT NOT NULL)"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS usage (bucket TEXT PRIMARY KEY, hits INTEGER NOT NULL)"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS judge_log (hash TEXT NOT NULL, provider TEXT NOT NULL, "
                "deterministic_role TEXT, deterministic_score INTEGER, llm_role TEXT, "
                "llm_is_buyer INTEGER, agreed INTEGER, created_at TEXT NOT NULL, "
                "PRIMARY KEY (hash, provider))"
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

    def log_judge(self, key: str, deterministic_role: str, deterministic_score: int,
                  llm_role: str, llm_is_buyer: bool | None, provider: str,
                  agreed: bool | None) -> None:
        """Record one judge outcome for agreement analytics (best-effort)."""
        try:
            with sqlite3.connect(self.path) as con:
                con.execute(
                    "INSERT OR REPLACE INTO judge_log VALUES (?,?,?,?,?,?,?,?)",
                    (key, provider, deterministic_role, int(deterministic_score), llm_role,
                     None if llm_is_buyer is None else int(llm_is_buyer),
                     None if agreed is None else int(agreed),
                     datetime.now(timezone.utc).isoformat()),
                )
        except Exception:  # noqa: BLE001 - logging must never break judging
            pass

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
    def _log_outcome(decision: AIFunnelDecision, llm_obj: dict[str, Any] | None) -> None:
        det_buyer = v.entity_role == "consumer" and v.intent_score >= 50
        if llm_obj is None:
            ai_cache.log_judge(c_key, v.entity_role, v.intent_score, "", None,
                               decision.provider, None)
            return
        llm_role = str(llm_obj.get("role") or "")
        llm_buyer = llm_obj.get("is_buyer")
        agreed = (llm_role == v.entity_role) and (bool(llm_buyer) == det_buyer)
        ai_cache.log_judge(c_key, v.entity_role, v.intent_score, llm_role,
                           llm_buyer if isinstance(llm_buyer, bool) else None,
                           decision.provider, agreed)

    hit = ai_cache.get(c_key)
    if hit:
        obj, prov = hit
        decision = _to_decision(obj, prov, v, cached=True)
        _log_outcome(decision, obj)
        return decision

    if not ai_cache.can_call() or not available_providers():
        return _deterministic_decision(v)

    prompt = _prompt_for(redacted, v)

    parsed: dict[str, Any] | None = None
    used_provider = ""
    for provider_name, attempt in build_attempts(prompt, system=_JUDGE_SYSTEM):
        if not _breaker_allows(provider_name):
            continue
        try:
            resp = attempt()
        except Exception:  # noqa: BLE001 - a crashing provider is a failed provider
            resp = None
        candidate = _extract_json(resp or "")
        if candidate and _validate_llm_obj(candidate):
            _breaker_record(provider_name, True)
            parsed = candidate
            used_provider = provider_name
            break
        _breaker_record(provider_name, False)
    if not parsed:
        decision = _deterministic_decision(v)
        _log_outcome(decision, None)
        return decision

    ai_cache.put(c_key, parsed, used_provider)
    decision = _to_decision(parsed, used_provider, v, cached=False)
    _log_outcome(decision, parsed)
    return decision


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
