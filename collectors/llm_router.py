"""Unified free-LLM orchestration for KALKI collectors.

One waterfall for every LLM caller (``ai_funnel.judge_signal``, smart_brain
triage via ``agentic_pivot.call_freellmapi``, reply drafting):

    local FreeLLM/OmniRoute endpoint (when configured)
    -> Groq free (primary + qwen fallback model)
    -> Gemini free (flash-lite + flash-latest)
    -> OpenRouter free
    -> Cerebras free
    -> Mistral free

Stability rules, shared by all callers:
  * per-provider circuit breaker ? after N consecutive failures a provider is
    skipped for a cooldown, then half-opened for one probe call;
  * a response only counts when it is non-empty (and, when ``require_json``,
    carries a parseable JSON object) ? garbage is a provider failure;
  * every caller keeps its own deterministic fallback when the waterfall
    returns ``ok=False``; this module never raises and never blocks a pipeline
    beyond the per-attempt timeouts.

No credentials are read anywhere except the documented env names; key values
never appear in results, health output, or logs.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


# --- circuit breaker (shared state; ai_funnel re-exports these names) ----------------

_BREAKER_LOCK = threading.Lock()
_BREAKER_STATE: dict[str, dict[str, Any]] = {}
BREAKER_FAILURE_THRESHOLD = 3
BREAKER_COOLDOWN_S = 60.0

# Order is evidence-based (re-probed live 2026-12-27): local endpoint first
# when configured, then Gemini (flash-lite answering), then Groq (fast when
# its key is accepted, 403-prone from datacenter IPs), then OpenRouter free.
PROVIDER_ORDER: tuple[str, ...] = (
    "omniroute_or_freellmapi",
    "gemini_free",
    "groq_free",
    "openrouter_free",
    "cerebras_free",
    "mistral_free",
)


def _breaker_conf() -> tuple[int, float]:
    try:
        thr = max(1, int(os.environ.get("KALKI_LLM_BREAKER_THRESHOLD") or BREAKER_FAILURE_THRESHOLD))
    except ValueError:
        thr = BREAKER_FAILURE_THRESHOLD
    try:
        cool = max(1.0, float(os.environ.get("KALKI_LLM_BREAKER_COOLDOWN_S") or BREAKER_COOLDOWN_S))
    except ValueError:
        cool = BREAKER_COOLDOWN_S
    return thr, cool


def breaker_allows(provider: str, *, now: float | None = None) -> bool:
    t = time.monotonic() if now is None else now
    with _BREAKER_LOCK:
        st = _BREAKER_STATE.get(provider)
        return st is None or st["open_until"] <= t


def breaker_record(provider: str, ok: bool, *, now: float | None = None) -> None:
    t = time.monotonic() if now is None else now
    thr, cool = _breaker_conf()
    with _BREAKER_LOCK:
        st = _BREAKER_STATE.setdefault(provider, {"fails": 0, "open_until": 0.0})
        if ok:
            st["fails"] = 0
            st["open_until"] = 0.0
            return
        st["fails"] += 1
        if st["fails"] >= thr:
            st["open_until"] = t + cool


# Back-compat private aliases (ai_funnel historically owned these names).
_breaker_allows = breaker_allows
_breaker_record = breaker_record


def provider_health() -> list[dict[str, Any]]:
    """Configured/breaker status per provider ? names and counters only."""
    configured = set(configured_providers())
    now = time.monotonic()
    out: list[dict[str, Any]] = []
    for name in PROVIDER_ORDER:
        st = _BREAKER_STATE.get(name) or {}
        out.append({
            "provider": name,
            "configured": name in configured,
            "fails": int(st.get("fails", 0)),
            "breaker_open": bool(st.get("open_until", 0.0) > now),
        })
    return out


# --- provider HTTP calls ---------------------------------------------------------------


def _call_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    *,
    timeout_s: float = 12.0,
    system: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 600,
    json_mode: bool = False,
) -> str | None:
    url = base_url.rstrip("/") + "/chat/completions"
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Content-Type": "application/json", "User-Agent": "KalkiLLMRouter/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return str(data["choices"][0]["message"]["content"])
    except Exception:  # noqa: BLE001 - provider failure is data, not an exception here
        return None


def _call_gemini(
    api_key: str,
    model: str,
    prompt: str,
    *,
    timeout_s: float = 12.0,
    temperature: float = 0.1,
    max_tokens: int = 600,
    json_mode: bool = True,
) -> str | None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    generation: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if json_mode:
        generation["responseMimeType"] = "application/json"
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": generation}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "KalkiLLMRouter/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return str(data["candidates"][0]["content"]["parts"][0]["text"])
    except Exception:  # noqa: BLE001
        return None


# --- attempt construction ---------------------------------------------------------------


def configured_providers() -> list[str]:
    names: list[str] = []
    if os.environ.get("KALKI_OMNIROUTE_URL") or os.environ.get("KALKI_FREE_LLM_URL") or os.environ.get("KALKI_FREELLMAPI_BASE_URL"):
        names.append("omniroute_or_freellmapi")
    if os.environ.get("GEMINI_API_KEY"):
        names.append("gemini_free")
    if os.environ.get("GROQ_API_KEY"):
        names.append("groq_free")
    if os.environ.get("OPENROUTER_API_KEY"):
        names.append("openrouter_free")
    if os.environ.get("CEREBRAS_API_KEY"):
        names.append("cerebras_free")
    if os.environ.get("MISTRAL_API_KEY"):
        names.append("mistral_free")
    return names


def build_attempts(
    prompt: str,
    *,
    max_tokens: int = 600,
    temperature: float = 0.1,
    timeout_s: float = 12.0,
    system: str | None = None,
    json_mode: bool = False,
) -> list[tuple[str, Callable[[], str | None]]]:
    """(breaker-name, zero-arg call) pairs in waterfall order, env-gated."""
    out: list[tuple[str, Callable[[], str | None]]] = []

    def compat(base: str, key: str, model: str, tmo: float = timeout_s) -> Callable[[], str | None]:
        return lambda: _call_openai_compat(
            base, key, model, prompt, timeout_s=tmo, system=system,
            temperature=temperature, max_tokens=max_tokens, json_mode=json_mode)

    local_url = (
        os.environ.get("KALKI_OMNIROUTE_URL")
        or os.environ.get("KALKI_FREE_LLM_URL")
        or os.environ.get("KALKI_FREELLMAPI_BASE_URL")
        or ""
    )
    if local_url:
        out.append(("omniroute_or_freellmapi", compat(
            local_url,
            os.environ.get("KALKI_FREE_LLM_KEY") or os.environ.get("KALKI_FREELLMAPI_KEY", ""),
            os.environ.get("KALKI_FREE_LLM_MODEL") or os.environ.get("KALKI_FREELLMAPI_MODEL", "auto"),
            tmo=10.0)))
    if os.environ.get("GROQ_API_KEY"):
        out.append(("groq_free", compat(
            "https://api.groq.com/openai/v1", os.environ["GROQ_API_KEY"],
            os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"))))
        out.append(("groq_free", compat(
            "https://api.groq.com/openai/v1", os.environ["GROQ_API_KEY"], "qwen/qwen3.8-27b")))
    if os.environ.get("GEMINI_API_KEY"):
        gemini_key = os.environ["GEMINI_API_KEY"]
        gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
        # Gemini helper has no system role: fold the instruction into the prompt
        # (judge/digest prompts are self-describing, but require_json callers
        # rely on the system text reaching the model).
        gemini_prompt = f"{system}\n{prompt}" if system else prompt
        out.append(("gemini_free", lambda: _call_gemini(
            gemini_key, gemini_model, gemini_prompt, timeout_s=timeout_s,
            temperature=temperature, max_tokens=max_tokens, json_mode=json_mode)))
        out.append(("gemini_free", lambda: _call_gemini(
            gemini_key, "gemini-flash-latest", gemini_prompt, timeout_s=timeout_s,
            temperature=temperature, max_tokens=max_tokens, json_mode=json_mode)))
    if os.environ.get("OPENROUTER_API_KEY"):
        out.append(("openrouter_free", compat(
            "https://openrouter.ai/api/v1", os.environ["OPENROUTER_API_KEY"],
            os.environ.get("OPENROUTER_MODEL", "google/gemma-4-31b-it:free"))))
    if os.environ.get("CEREBRAS_API_KEY"):
        out.append(("cerebras_free", compat(
            "https://api.cerebras.ai/v1", os.environ["CEREBRAS_API_KEY"],
            os.environ.get("CEREBRAS_MODEL", "llama-3.3-70b"))))
    if os.environ.get("MISTRAL_API_KEY"):
        out.append(("mistral_free", compat(
            "https://api.mistral.ai/v1", os.environ["MISTRAL_API_KEY"],
            os.environ.get("MISTRAL_MODEL", "mistral-small-latest"))))
    return out


# --- shared helpers -----------------------------------------------------------------------


def extract_json_object(raw: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


def validate_llm_obj(obj: Any) -> bool:
    """Strict shape gate for judge decisions: a complete in-range object or
    it counts as a provider failure (never a lenient default)."""
    if not isinstance(obj, dict):
        return False
    if not isinstance(obj.get("is_buyer"), bool):
        return False
    role = obj.get("role")
    if role is not None and role not in ("consumer", "competitor", "suppressed"):
        return False
    urgency = obj.get("urgency")
    if urgency is not None and str(urgency).upper() not in ("HOT", "WARM", "COLD", "KILL"):
        return False
    conf = obj.get("confidence")
    if conf is not None and (isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0 <= conf <= 100):
        return False
    delta = obj.get("score_delta")
    if delta is not None and (isinstance(delta, bool) or not isinstance(delta, (int, float)) or not -40 <= delta <= 25):
        return False
    return True


# --- the one entry point --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LlmResult:
    text: str | None
    provider: str  # "" when every attempt failed/skipped
    ok: bool
    attempts_made: int
    breaker_skipped: int


def llm_complete(
    prompt: str,
    *,
    max_tokens: int = 300,
    temperature: float = 0.0,
    timeout_s: float = 10.0,
    system: str | None = None,
    require_json: bool = False,
) -> LlmResult:
    """Run one prompt down the free-provider waterfall.

    Breaker-aware: open providers are skipped instantly. A response counts
    only when non-empty (and JSON-carrying when ``require_json``). Returns
    ``ok=False`` with ``text=None`` when nothing usable came back ? callers
    own their deterministic fallbacks.
    """
    max_tokens = max(16, int(max_tokens))
    attempts_made = 0
    breaker_skipped = 0
    # Free tiers rate-limit in bursts (parallel 429s across providers are
    # common): one backoff retry of the whole waterfall before giving up.
    # Breaker-open providers stay skipped on the retry round.
    for round_no in range(2):
        for provider_name, attempt in build_attempts(
            prompt, max_tokens=max_tokens, temperature=temperature,
            timeout_s=timeout_s, system=system, json_mode=require_json,
        ):
            if not breaker_allows(provider_name):
                breaker_skipped += 1
                continue
            attempts_made += 1
            try:
                resp = attempt()
            except Exception:  # noqa: BLE001 - a crashing provider is a failed provider
                resp = None
            good = bool(resp and resp.strip()) and (
                not require_json or extract_json_object(resp) is not None)
            breaker_record(provider_name, good)
            if good:
                return LlmResult(text=(resp or "").strip(), provider=provider_name,
                                 ok=True, attempts_made=attempts_made,
                                 breaker_skipped=breaker_skipped)
        if round_no == 0:
            time.sleep(2)
    return LlmResult(text=None, provider="", ok=False,
                     attempts_made=attempts_made, breaker_skipped=breaker_skipped)

