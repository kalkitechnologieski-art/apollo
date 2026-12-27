"""Unified AI-guided multi-lane enrichment brain for ASTRADESK / KALKI Intelligence.

Orchestrates every public lane discussed in the architecture blueprint behind one
budget-aware decision layer:

- **Lane 1 — GBP Reviewer Enrichment** (:mod:`collectors.gbp_reviewer_enrich`):
  past-review majority-city clustering -> targeted SearXNG search -> photo/identity
  disambiguation -> direct company website contact crawl (0 MB proxy).
- **Lane 2 — IG / FB / X Public Pivot** (:mod:`collectors.agentic_pivot`):
  noise/rival drop -> private-header public clue extraction -> SearXNG pivot ->
  cover-photo OCR (:mod:`collectors.vision_quality`) -> Track B Hinglish/Hindi/English
  human reply drafting when no public contact exists.
- **Lane 3 — Business Directories / Local B2B** (Justdial / IndiaMART / Magicbricks):
  routes through ``KALKI_PROXY_OSINT_URL`` only when needed, extracting verified
  phones, emails, and cities.
- **AI Brain (`FreeLLMAPI` / `OmniRoute` compatible)**:
  - Gray-zone intent triage (buyer vs. rival vs. spam + topic + language).
  - Smart pivot query suggestions (safe sanitized strings).
  - Natural, human-sounding Track B reply drafting.
  - Strictly deterministic fallback when the LLM is offline or unreachable.
- **Proxy Budget Discipline** (:mod:`collectors.proxy_router`):
  tracks every paid byte against the 2.5 GB/mo DataImpulse mobile proxy cap.

Hard boundaries:
- Public data only (never bypasses private account walls or login protections).
- Never grabs or infers user IP addresses.
- Never executes shell commands.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from collectors.agentic_pivot import (
    ExtractedContacts,
    PivotCandidate,
    SignalSeed,
    call_freellmapi,
    detect_language,
    draft_human_reply,
    run_agentic_pivot,
)
from collectors.gbp_reviewer_enrich import (
    GbpReviewerSeed,
    enrich_gbp_reviewer,
)
from collectors.proxy_router import (
    ProxyBudgetTracker,
    resolve_proxy_for_lane,
)


# --------------------------------------------------------------------------- #
# AI Triage models & helper
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class AiTriageDecision:
    is_buyer: bool
    intent_topic: str
    recommended_action: Literal["enrich_gbp", "enrich_social", "track_b_opt_in", "drop"]
    language: Literal["en", "hi", "hinglish"]
    suggested_queries: tuple[str, ...] = ()
    used_llm: bool = False


@dataclass(frozen=True, slots=True)
class UnifiedBrainResult:
    source_lane: str
    record_id: str
    contact_tier: Literal["DUAL_GOLD", "SINGLE_READY", "SIGNAL_ONLY", "DROPPED"]
    inferred_city: str | None
    matched_url: str | None
    identity_score: int
    should_merge: bool
    contacts: ExtractedContacts = field(default_factory=ExtractedContacts)
    proxy_used: bool = False
    proxy_reason: str = ""
    ai_triage: AiTriageDecision | None = None
    draft_reply: str | None = None
    reason: str = ""


def _parse_json_object(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    text = raw.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        obj = json.loads(text[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _fallback_intent_topic(text: str) -> str:
    """Deterministic topic label for the no-LLM path (keyword tiers, stable)."""
    low = (text or "").lower()
    if any(k in low for k in ("vastu", "vaastu")):
        return "vastu_consult"
    if any(k in low for k in ("kundli", "kundali", "jyotish", "astrolog", "horoscope", "rashifal")):
        return "astrology_consult"
    if any(k in low for k in ("flat", "plot", "project", "rera", "property", "builder")):
        return "real_estate"
    if any(k in low for k in ("saas", "software", "website", "crm", "app for")):
        return "tech_saas"
    if any(k in low for k in ("clinic", "doctor", "treatment", "dental")):
        return "clinic_visit"
    if any(k in low for k in ("coaching", "class", "course", "admission", "tutor")):
        return "coaching_enquiry"
    return "general_intent"


def ai_triage_signal(
    *,
    platform: str,
    comment_text: str,
    display_name: str = "",
    city_hint: str = "",
    llm_caller: Callable[[str], str | None] | None = None,
) -> AiTriageDecision:
    """Classify buyer intent, topic, language, and next pivot queries (zero PII)."""
    lang = detect_language(comment_text)
    default_action: Literal["enrich_gbp", "enrich_social", "track_b_opt_in", "drop"] = (
        "enrich_gbp" if platform.lower() == "gbp" else "enrich_social"
    )

    caller = llm_caller or call_freellmapi
    prompt = (
        "Return ONLY valid JSON with keys: "
        '{"is_buyer": true/false, "intent_topic": "short_snake_case", '
        '"recommended_action": "enrich_gbp|enrich_social|track_b_opt_in|drop", '
        '"language": "en|hi|hinglish", "suggested_queries": ["q1", "q2"]}. '
        "Evaluate if this public comment is a genuine buyer (not spam/gamer/rival): "
        f"platform={platform!r}, text={comment_text[:240]!r}, city_hint={city_hint!r}."
    )
    parsed = _parse_json_object(caller(prompt))
    # Stability gate: a decision object without a real boolean is_buyer is not a
    # decision at all ? fall through to the deterministic path instead of
    # defaulting it to buyer=True on the LLM's behalf.
    if parsed is not None and not isinstance(parsed.get("is_buyer"), bool):
        parsed = None
    if parsed is not None:
        raw_action = str(parsed.get("recommended_action") or default_action)
        if raw_action not in ("enrich_gbp", "enrich_social", "track_b_opt_in", "drop"):
            raw_action = default_action
        raw_lang = str(parsed.get("language") or lang)
        if raw_lang not in ("en", "hi", "hinglish"):
            raw_lang = lang
        raw_queries = parsed.get("suggested_queries")
        queries: tuple[str, ...] = ()
        if isinstance(raw_queries, list):
            queries = tuple(str(q).strip() for q in raw_queries if str(q).strip())[:3]
        return AiTriageDecision(
            is_buyer=bool(parsed.get("is_buyer", True)),
            intent_topic=str(parsed.get("intent_topic") or "general_intent")[:48],
            recommended_action=raw_action,  # type: ignore[arg-type]
            language=raw_lang,  # type: ignore[arg-type]
            suggested_queries=queries,
            used_llm=True,
        )

    # Deterministic safe fallback when LLM is unreachable or unconfigured.
    fallback_queries: tuple[str, ...] = ()
    if display_name.strip() and city_hint.strip():
        fallback_queries = (f'"{display_name.strip()}" "{city_hint.strip()}"',)
    return AiTriageDecision(
        is_buyer=True,
        intent_topic=_fallback_intent_topic(comment_text),
        recommended_action=default_action,
        language=lang,
        suggested_queries=fallback_queries,
        used_llm=False,
    )


# --------------------------------------------------------------------------- #
# Unified orchestrator entry points
# --------------------------------------------------------------------------- #


def process_gbp_lead(
    seed: GbpReviewerSeed,
    *,
    budget: ProxyBudgetTracker | None = None,
    search_fn: Callable[[str], list[PivotCandidate]] | None = None,
    fetch_fn: Callable[[str], str] | None = None,
    llm_caller: Callable[[str], str | None] | None = None,
    avatar_match_fn: Callable[[GbpReviewerSeed, PivotCandidate], bool] | None = None,
) -> UnifiedBrainResult:
    """Process a Google Maps reviewer lead through city clustering + AI + contact crawl."""
    proxy_url, proxy_reason = resolve_proxy_for_lane("gbp", budget=budget)
    triage = ai_triage_signal(
        platform="gbp",
        comment_text=seed.review_text,
        display_name=seed.reviewer_name,
        city_hint=seed.fallback_city,
        llm_caller=llm_caller,
    )
    if not triage.is_buyer or triage.recommended_action == "drop":
        return UnifiedBrainResult(
            source_lane="gbp",
            record_id=seed.review_id,
            contact_tier="DROPPED",
            inferred_city=None,
            matched_url=None,
            identity_score=0,
            should_merge=False,
            proxy_used=bool(proxy_url),
            proxy_reason=proxy_reason,
            ai_triage=triage,
            reason="ai_dropped_non_buyer",
        )

    res = enrich_gbp_reviewer(
        seed,
        search_fn=search_fn,
        fetch_fn=fetch_fn,
        avatar_match_fn=avatar_match_fn,
    )
    # Estimate lightweight JSON/HTML transfer for GBP reviewer lookup (~120 KB).
    if budget is not None and proxy_url:
        budget.record("gbp", 120 * 1024)

    draft: str | None = None
    if res.contact_tier == "SIGNAL_ONLY":
        _, draft = draft_human_reply(
            SignalSeed(
                signal_id=seed.review_id,
                platform="gbp",
                handle=seed.reviewer_name,
                full_name=seed.reviewer_name,
                comment_text=seed.review_text,
                city_hint=res.inferred_city.city or "",
                intent_score=80,
            ),
            opt_in_url=f"https://kalki.link/c/{seed.review_id}",
            llm_caller=llm_caller,
        )

    return UnifiedBrainResult(
        source_lane="gbp",
        record_id=seed.review_id,
        contact_tier=res.contact_tier,
        inferred_city=res.inferred_city.city,
        matched_url=res.matched_candidate.url if res.matched_candidate else None,
        identity_score=res.identity.score if res.identity else 0,
        should_merge=bool(res.identity and res.identity.should_merge),
        contacts=res.contacts,
        proxy_used=bool(proxy_url),
        proxy_reason=proxy_reason,
        ai_triage=triage,
        draft_reply=draft,
        reason=res.reason,
    )


def process_social_lead(
    seed: SignalSeed,
    *,
    budget: ProxyBudgetTracker | None = None,
    search_fn: Callable[[str], list[PivotCandidate]] | None = None,
    ocr_fn: Callable[[str], str] | None = None,
    llm_caller: Callable[[str], str | None] | None = None,
) -> UnifiedBrainResult:
    """Process an IG/FB/X public comment lead through AI triage, SearXNG pivot, and OCR."""
    lane = seed.platform.strip().lower()
    if lane not in ("instagram", "facebook", "x"):
        lane = "instagram"
    proxy_url, proxy_reason = resolve_proxy_for_lane(lane, budget=budget)

    triage = ai_triage_signal(
        platform=lane,
        comment_text=seed.comment_text,
        display_name=seed.full_name,
        city_hint=seed.city_hint,
        llm_caller=llm_caller,
    )
    if not triage.is_buyer or triage.recommended_action == "drop":
        return UnifiedBrainResult(
            source_lane=lane,
            record_id=seed.signal_id,
            contact_tier="DROPPED",
            inferred_city=None,
            matched_url=None,
            identity_score=0,
            should_merge=False,
            proxy_used=bool(proxy_url),
            proxy_reason=proxy_reason,
            ai_triage=triage,
            reason="ai_dropped_non_buyer",
        )

    verdict = run_agentic_pivot(
        seed,
        search_fn=search_fn,
        ocr_fn=ocr_fn,
        llm_caller=llm_caller,
    )
    # Estimate lightweight JSON/XHR transfer with images/video/fonts blocked (~150 KB).
    if budget is not None and proxy_url:
        budget.record(lane, 150 * 1024)

    city = verdict.contacts.cities[0] if verdict.contacts.cities else (seed.city_hint or None)
    return UnifiedBrainResult(
        source_lane=lane,
        record_id=seed.signal_id,
        contact_tier=verdict.contact_tier,
        inferred_city=city,
        matched_url=verdict.matched_candidate.url if verdict.matched_candidate else None,
        identity_score=verdict.identity.score if verdict.identity else 0,
        should_merge=bool(verdict.identity and verdict.identity.should_merge),
        contacts=verdict.contacts,
        proxy_used=bool(proxy_url),
        proxy_reason=proxy_reason,
        ai_triage=triage,
        draft_reply=verdict.draft_reply,
        reason=verdict.reason,
    )
