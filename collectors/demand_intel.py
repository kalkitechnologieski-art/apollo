"""Demand intelligence math: deterministic, pure, testable.

Wave-10 expert layer over captured demand. Everything here is computed from
facts (keyword evidence, contactability, freshness, source trust, window
counts) ? no model calls, no estimates dressed as measurements. The API
analytics sections and the quality report consume these functions so the
numbers on screen are reproducible from the same code the tests pin.
"""

from __future__ import annotations

import math
import re
from typing import Any

# --- intent keyword tiers (weights are evidence points, capped per group) ---------------

_STRONG_BUY = (
    "looking for", "need urgently", "urgently need", "require", "want to buy",
    "booking now", "book now", "price quote", "get a quote", "whatsapp me",
    "call me", "contact me", "ready to buy", "want to hire", "need a",
)
_PAIN = (
    "problem", "issue", "delay", "delayed", "complaint", "worst", "help needed",
    "not working", "struggling", "frustrated", "urgent help",
)
_ADVISE = (
    "recommend", "suggest", "best", "top rated", "good", "review", "reviews",
    "anyone knows", "which is better", "references",
)
_COMMERCIAL = (
    "price", "cost", "charges", "fees", "package", "quotation", "estimate",
    "budget", "discount", "offer",
)

# Source trust priors by lane family: first-party business surfaces outrank
# aggregators; unknown sources sit in the middle. Values are 0..1.
SOURCE_TRUST: dict[str, float] = {
    "gbp_listing": 0.9,
    "maharera_listing": 0.95,
    "telegram_preview": 0.7,
    "linkedin_posts": 0.6,
    "linkedin_profiles": 0.6,
    "instagram": 0.55,
    "facebook": 0.55,
    "fb_group_demand": 0.65,
    "reddit": 0.5,
    "reddit_ask": 0.65,
    "youtube_rss": 0.5,
    "youtube_comment": 0.45,
    "google_news_rss": 0.4,
    "hn_algolia": 0.45,
    "hiring": 0.7,
    "reviews": 0.65,
    "company_launch": 0.6,
    "rera_project": 0.85,
    "osm_construction": 0.6,
}


def _hits(text: str, phrases: tuple[str, ...]) -> int:
    low = text.lower()
    return sum(1 for p in phrases if p in low)


def intent_score(
    text: str,
    *,
    has_email: bool = False,
    has_phone: bool = False,
    has_whatsapp: bool = False,
    age_hours: float = 0.0,
    source_kind: str = "",
) -> int:
    """0..100 deterministic demand-quality score for one signal/entity text.

    Composition (all caps visible in tests):
      * explicit-buy evidence up to 40, pain up to 15, advise up to 10,
        commercial terms up to 10  (keyword ceiling 55)
      * contactability: email +10, phone +15, WhatsApp +20 (ceiling +30)
      * freshness: 15 * 0.5**(age_hours/72) ? a 3-day half-life bonus
      * source trust: prior(kind) * 15
    """
    body = text or ""
    keyword = min(40, 20 * _hits(body, _STRONG_BUY))
    keyword += min(15, 5 * _hits(body, _PAIN))
    keyword += min(10, 5 * _hits(body, _ADVISE))
    keyword += min(10, 5 * _hits(body, _COMMERCIAL))
    contact = 0
    if has_email:
        contact += 10
    if has_phone:
        contact += 15
    if has_whatsapp:
        contact += 20
    contact = min(30, contact)
    freshness = 15.0 * (0.5 ** (max(0.0, age_hours) / 72.0)) if age_hours is not None else 0.0
    trust = SOURCE_TRUST.get(source_kind, 0.5) * 15.0
    return max(0, min(100, round(keyword + contact + freshness + trust)))


def tier_for(score: int) -> str:
    """HOT/WARM/COLD/LOW ? aligned with the funnel urgency vocabulary."""
    if score >= 80:
        return "HOT"
    if score >= 62:
        return "WARM"
    if score >= 45:
        return "COLD"
    return "LOW"


def velocity_per_hour(count: int, hours: float) -> float:
    return round(count / hours, 3) if hours > 0 else 0.0


def delta_pct(current: float, previous: float) -> float:
    if previous <= 0:
        return 100.0 if current > 0 else 0.0
    return round(100.0 * (current - previous) / previous, 1)


def spike_zscore(recent_count: int, recent_hours: float,
                 baseline_count: int, baseline_hours: float) -> float:
    """Poisson z-score of the recent rate against the baseline rate.

    ``z >= 3`` is a genuine spike (expected false-positive rate ~0.1% under
    Poisson arrivals); guards keep empty baselines honest (0.0, no signal).
    """
    if recent_hours <= 0 or baseline_hours <= 0 or baseline_count <= 0:
        return 0.0
    expected = baseline_count * (recent_hours / baseline_hours)
    if expected <= 0:
        return 0.0
    return round((recent_count - expected) / math.sqrt(expected), 2)


def is_spike(z: float) -> bool:
    return z >= 3.0


def funnel_rates(stages: list[tuple[str, int]]) -> list[dict[str, Any]]:
    """Stage counts -> per-stage share of first stage + conversion from previous."""
    out: list[dict[str, Any]] = []
    first = stages[0][1] if stages else 0
    prev: int | None = None
    for name, count in stages:
        out.append({
            "stage": name,
            "count": int(count),
            "pct_of_first": round(100.0 * count / first, 1) if first else 0.0,
            "conv_from_prev_pct": (
                round(100.0 * count / prev, 1) if prev else 0.0
            ),
        })
        prev = int(count)
    return out


_INTL_PURITY_RE = re.compile(r"[^a-z0-9 ]+")


def normalize_for_match(text: str) -> str:
    """Lowercase alnum-space normal form for dedupe/keyword equality checks."""
    return _INTL_PURITY_RE.sub(" ", (text or "").lower()).strip()

