"""Tier1 — headless render without a session. ~20% of rows.

Used when a page needs JavaScript before its content exists, but does not need a
login. The renderer runs as a separate process under a cgroup ceiling (420 MB), so
a runaway document cannot take the worker container with it, and no cookie ever
exists for a hostile origin to read.

**The conversation signal.** Tier1's real output is not "the text of the page",
it is *whether anyone is talking there*. Raw comment counts are unusable across
layouts — a page can render 40 comment nodes for one thread — so we use the
**delta** against what we saw last tick on the same URL. A delta is comparable
across shapes and cancels the markup-count error; an absolute count does not.
A positive delta becomes a ``new_consumer`` style signal with
``source_tier = cross_match``: two observations of one page, not one platform
telling us something about itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from collectors import validate
from collectors.base import (
    TIER1,
    CollectContext,
    CollectRequest,
    CollectResult,
    CostRecord,
    Outcome,
)
from collectors.http import FetchError, extract_comment_count, item_from
from collectors.memory import ScopeUnsupported, UnknownTool
from collectors.tier0 import extract_article

#: How much the comment count has to move before we believe a conversation
#: happened. 1 filters the edit-count noise we saw on forum software that counts
#: a thread bump as a comment node; it is a floor, not a threshold for value.
MIN_COMMENT_DELTA: int = 1


@dataclass(frozen=True, slots=True)
class Tier1:
    tier: int = TIER1

    def collect(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        """Render ``seed_url`` and return the page plus its conversation delta."""
        try:
            url = validate.http_url(req.seed_url or req.target)
        except validate.UnsafeInput as exc:
            ctx.note("tier1_refused_input", field=exc.field, rule=exc.rule)
            return self._result(req, Outcome.UNSAFE, reason=f"unsafe_input:{exc.field}")

        runner = ctx.tools
        if runner is None or not runner.available("render"):
            return self._result(req, Outcome.UNAVAILABLE, reason="renderer_absent", degrade_to=TIER1)

        # Cap *before* the subprocess: a render is the expensive kind of request, so
        # paying for it after checking would defeat the cap entirely.
        grant = ctx.limiter.try_acquire(req.org8, req.platform)
        if not grant.allowed:
            return self._result(req, Outcome.DENIED, reason=grant.reason or "cap_exhausted")

        try:
            run = runner.run_tool(
                "render",
                ["--dump", "dom", "--timeout", str(int(ctx.settings.get("render_timeout_ms", 15000))), url],
                tier=TIER1,
                timeout_s=float(ctx.settings.get("render_timeout_s", 40.0)),
            )
        except (validate.UnsafeInput, UnknownTool, ScopeUnsupported, OSError) as exc:
            # ScopeUnsupported is the honest path on a box without cgroups: Tier1
            # refuses rather than rendering unbounded, and Tier0 answers instead.
            grant.refund()   # nothing left the box: the unit was never spent
            ctx.note("tier1_refused_run", kind=type(exc).__name__)
            return self._result(
                req,
                Outcome.UNAVAILABLE if not isinstance(exc, validate.UnsafeInput) else Outcome.UNSAFE,
                reason=f"runner_{type(exc).__name__}",
                degrade_to=TIER0,
            )

        if run.sniped_oom:
            return self._result(req, Outcome.MEMORY, reason="scoped_kill", degrade_to=TIER0)
        if run.exit_code != 0:
            outcome = runner.outcome_for(run)
            if outcome is Outcome.OK:
                outcome = Outcome.FAILED
            return self._result(req, outcome, reason=f"render_exit_{run.exit_code}", degrade_to=TIER0)

        document = run.stdout
        title, body = extract_article(document)
        observed = extract_comment_count(document)
        prior = req.prior.get("comment_count")
        delta = self.comment_delta(observed, prior)

        if not body and observed is None:
            return self._result(req, Outcome.EMPTY, reason="rendered_but_hollow", degrade_to=TIER0)

        item = item_from(
            platform=req.platform,
            handle=validate.free_text(req.target, max_len=80) or "page",
            display_name=title,
            text=body,
            source_url=url,
            comment_count=observed,
            meta={
                "comment_delta": delta if delta is not None else "first_observation",
                "has_conversation": bool(delta and delta >= MIN_COMMENT_DELTA),
            },
        )
        return self._result(
            req,
            Outcome.OK,
            items=(item,),
            degrade_to=None,
            observed={"comment_count": observed, "comment_delta": delta, "ram_peak_mb": run.peak_rss_mb},
            cost=run.cost(),
        )

    # -- helpers ------------------------------------------------------------ #

    @staticmethod
    def comment_delta(now: int | None, prior: Any) -> int | None:
        """Difference since the last look. ``None`` when there is no baseline.

        A missing baseline is *not* zero: reporting 0 would let a first sighting
        masquerade as "no conversation happened", which is the exact opposite
        conclusion from "we have not looked here before".
        """
        if now is None:
            return None
        try:
            before = int(prior)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return int(now) - before

    def conversation_signal(self, now: int | None, prior: Any) -> bool:
        delta = self.comment_delta(now, prior)
        return delta is not None and delta >= MIN_COMMENT_DELTA

    def _result(
        self,
        req: CollectRequest,
        outcome: Outcome,
        *,
        reason: str = "",
        degrade_to: int | None = None,
        items: tuple[Any, ...] = (),
        observed: dict[str, Any] | None = None,
        cost: CostRecord | None = None,
    ) -> CollectResult:
        return CollectResult(
            org8=req.org8,
            tier=TIER1,
            platform=req.platform,
            source_kind="rendered",
            outcome=outcome,
            items=tuple(items),
            reason=reason[:200],
            cost=cost or CostRecord(),
            degrade_to=degrade_to,
            observed=observed or {},
        )


TIER1_COLLECTOR = Tier1()
collect = TIER1_COLLECTOR.collect
