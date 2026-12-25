"""Smart proxy bandwidth router and 2.5 GB/mo budget guard for KALKI collectors.

**Priority Order (Top 5 Highest-ROI Uses of the 2.5 GB Indian 4G/5G Mobile Proxy):**

1. ``gbp`` (Google Maps / GBP + 1–3★ pain reviews — ~80% contactable, cap 800 MB/mo)
2. ``directories`` (Justdial / IndiaMART / Magicbricks / 99acres — ~75–85% contactable, cap 700 MB/mo)
3. ``searxng_fallback`` (Unblocking rate-limited search when VPS IP hits 429/empty, cap 250 MB/mo)
4. ``website_403_retry`` (Only when direct VPS website crawl returns 403/429/503, cap 200 MB/mo)
5. ``instagram`` / ``facebook`` / ``x`` (**STRICT FALLBACK ONLY** — business/creator & high-intent
   only, 1:1 sticky Indian carrier IP per platform; capped tightly so social never starves GBP/directories!)

**Zero-Proxy Direct VPS Lanes (0 MB):**
``telegram``, ``reddit_direct``, ``ats``, ``dns``, ``certstream``, ``socialscan``,
``website_direct``, ``email_verify``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Final, Literal

Lane = Literal[
    "gbp",
    "directories",
    "searxng_fallback",
    "website_403_retry",
    "reddit_fallback",
    "instagram",
    "facebook",
    "x",
    "website_direct",
    "telegram",
    "reddit",
    "ats",
    "dns",
    "certstream",
    "socialscan",
    "email_verify",
]

DIRECT_ONLY_LANES: Final[frozenset[str]] = frozenset(
    {
        "website_direct",
        "telegram",
        "reddit",
        "ats",
        "dns",
        "certstream",
        "socialscan",
        "email_verify",
    }
)

SOCIAL_FALLBACK_LANES: Final[frozenset[str]] = frozenset({"instagram", "facebook", "x"})

PROXY_ENV_BY_LANE: Final[dict[str, str]] = {
    # Priority 1–4 (High ROI): shared Indian mobile OSINT pool
    "gbp": "KALKI_PROXY_OSINT_URL",
    "directories": "KALKI_PROXY_OSINT_URL",
    "searxng_fallback": "KALKI_PROXY_OSINT_URL",
    "website_403_retry": "KALKI_PROXY_OSINT_URL",
    "reddit_fallback": "KALKI_PROXY_OSINT_URL",
    # Priority 5 (Strict fallback only): 1:1 sticky IN carrier IP per platform
    "instagram": "KALKI_PROXY_IG_URL",
    "facebook": "KALKI_PROXY_FB_URL",
    "x": "KALKI_PROXY_X_URL",
}

# Monthly per-lane soft ceilings inside the 2.5 GB (2,560 MB) mobile proxy plan.
# Reserve ~75% for GBP + Directories + Search/403 retries; cap IG/FB/X strictly.
DEFAULT_LANE_CAPS_MB: Final[dict[str, float]] = {
    "gbp": 800.0,
    "directories": 700.0,
    "searxng_fallback": 250.0,
    "website_403_retry": 200.0,
    "reddit_fallback": 100.0,
    "instagram": 220.0,
    "facebook": 180.0,
    "x": 110.0,
}

DEFAULT_BUDGET_MB: Final[float] = 2560.0
SOFT_ALERT_RATIO: Final[float] = 0.80  # 2.0 GB
HARD_PAUSE_RATIO: Final[float] = 0.95  # 2.375 GB
# When total budget crosses 70%, pause optional IG/FB/X fallback lanes automatically
# so the last 30% stays exclusively for high-ROI GBP & Directories.
SOCIAL_RESERVE_CUTOFF_RATIO: Final[float] = 0.70

BLOCKED_BROWSER_RESOURCE_TYPES: Final[tuple[str, ...]] = (
    "image",
    "media",
    "font",
    "stylesheet",
)


@dataclass
class ProxyBudgetTracker:
    """Tracks estimated proxy usage per lane against monthly total and per-lane ceilings."""

    budget_mb: float = DEFAULT_BUDGET_MB
    lane_caps_mb: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_LANE_CAPS_MB))
    used_mb_by_lane: dict[str, float] = field(default_factory=dict)

    @property
    def total_used_mb(self) -> float:
        return round(sum(self.used_mb_by_lane.values()), 3)

    @property
    def remaining_mb(self) -> float:
        return round(max(0.0, self.budget_mb - self.total_used_mb), 3)

    @property
    def usage_ratio(self) -> float:
        if self.budget_mb <= 0:
            return 1.0
        return self.total_used_mb / self.budget_mb

    @property
    def soft_alert(self) -> bool:
        return self.usage_ratio >= SOFT_ALERT_RATIO

    @property
    def hard_paused(self) -> bool:
        return self.usage_ratio >= HARD_PAUSE_RATIO

    def lane_exhausted(self, lane: str) -> bool:
        cap = self.lane_caps_mb.get(lane)
        if cap is None:
            return False
        # Scale lane cap proportionally when a smaller test budget is configured.
        scaled_cap = cap * (self.budget_mb / DEFAULT_BUDGET_MB) if self.budget_mb < DEFAULT_BUDGET_MB else cap
        return self.used_mb_by_lane.get(lane, 0.0) >= scaled_cap

    def record(self, lane: str, bytes_transferred: int) -> None:
        if lane in DIRECT_ONLY_LANES or bytes_transferred <= 0:
            return
        mb = bytes_transferred / (1024.0 * 1024.0)
        self.used_mb_by_lane[lane] = round(self.used_mb_by_lane.get(lane, 0.0) + mb, 4)

    def snapshot(self) -> dict[str, object]:
        return {
            "budget_mb": self.budget_mb,
            "total_used_mb": self.total_used_mb,
            "remaining_mb": self.remaining_mb,
            "usage_pct": round(self.usage_ratio * 100.0, 2),
            "soft_alert": self.soft_alert,
            "hard_paused": self.hard_paused,
            "social_fallback_paused": self.usage_ratio >= SOCIAL_RESERVE_CUTOFF_RATIO,
            "by_lane_mb": dict(self.used_mb_by_lane),
            "lane_caps_mb": dict(self.lane_caps_mb),
        }


def resolve_proxy_for_lane(
    lane: str,
    *,
    budget: ProxyBudgetTracker | None = None,
    direct_status_code: int | None = None,
    is_business_or_high_intent: bool = True,
) -> tuple[str | None, str]:
    """Return ``(proxy_url_or_none, reason)`` honoring Top-5 high-ROI proxy priority."""
    key = lane.strip().lower()

    if key in DIRECT_ONLY_LANES:
        return None, "direct_lane_zero_proxy"

    # Never spend paid mobile proxy bytes on casual private social profiles.
    if key in SOCIAL_FALLBACK_LANES and not is_business_or_high_intent:
        return None, "social_fallback_skipped_low_roi"

    # Website retry only uses proxy when direct VPS fetch failed with a block/limit.
    if key == "website_403_retry" and direct_status_code not in (None, 403, 429, 503):
        return None, "direct_fetch_ok_no_proxy_needed"

    if budget is not None:
        if budget.hard_paused:
            return None, "proxy_budget_hard_paused"
        if key in SOCIAL_FALLBACK_LANES and budget.usage_ratio >= SOCIAL_RESERVE_CUTOFF_RATIO:
            return None, "social_paused_reserved_for_high_roi"
        if budget.lane_exhausted(key):
            return None, f"lane_cap_exhausted_{key}"

    env_name = PROXY_ENV_BY_LANE.get(key)
    if not env_name:
        return None, "unknown_lane_direct_fallback"

    proxy_url = (os.environ.get(env_name) or "").strip()
    if not proxy_url:
        return None, f"missing_env_{env_name}"

    if key in SOCIAL_FALLBACK_LANES:
        return proxy_url, "social_fallback_proxy_assigned"
    if budget is not None and budget.soft_alert:
        return proxy_url, "proxy_assigned_soft_alert"
    return proxy_url, "proxy_assigned"
