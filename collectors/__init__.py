"""KALKI OS collection + enrichment engine (imported by the ARQ worker).

Sync library on purpose. The worker is async; the pipeline runs inside
``asyncio.to_thread`` so a 20-second scrape never stalls the event loop that is
also draining the Redis job queue on a 2-core box.
"""

from collectors.base import (
    TIER0,
    TIER1,
    TIER2,
    TIER3,
    CollectContext,
    CollectResult,
    CollectedItem,
    CostRecord,
    Outcome,
    next_tier_down,
    tier_label,
)

__all__ = [
    "TIER0",
    "TIER1",
    "TIER2",
    "TIER3",
    "CollectContext",
    "CollectResult",
    "CollectedItem",
    "CostRecord",
    "Outcome",
    "next_tier_down",
    "tier_label",
]
