"""Tier3 — the crawl farm. ~10% of rows, last resort, heaviest per byte.

Two paths, both off the hot path of the box:

* a **self-hosted crawler service** reached over the private network, which does the
  rendering, chunking and extraction we could not afford to do in-process; and
* the **domain-harvest** executable, which walks a domain's public surface
  (subdomains, contacts, registrations) in one scoped process.

Cost posture, and why this tier is guarded rather than free:
- A crawl is unbounded work by nature. ``max_pages`` is therefore a *hard* argument
  we always pass; a crawler started without it is a crawler that finds 40,000 URLs
  and 2 GB of HTML on a host with 2.4 GB available.
- The crawler service must be private-address reachable for the same reasons as
  Tier2: what we send it is a client's target list, which is client data.
- Robots posture is enforced by the service; we pass ``respect_robots`` down and
  refuse to override it from here. Any endpoint that a platform's terms place
  behind a login is not reachable at this tier — that is Tier2's opt-in problem.

If the service is not deployed (the common case today), the tier reports UNAVAILABLE
and the waterfall stops at Tier1. No tick fails because a luxury component is absent.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from collectors import validate
from collectors.base import (
    TIER1,
    TIER3,
    CollectContext,
    CollectRequest,
    CollectResult,
    CostRecord,
    Outcome,
)
from collectors.http import FetchError, item_from
from collectors.memory import ScopeUnsupported, UnknownTool
from collectors.tier0 import extract_article

#: Hard ceiling on pages per crawl request. The number is small on purpose: 25 pages
#: is enough to characterise a site, and beyond that the marginal signal per MB is
#: worse than the marginal RAM risk to the host.
MAX_PAGES_PER_CRAWL: int = 25
CRAWL_BUDGET_S: float = 180.0


@dataclass(frozen=True, slots=True)
class Tier3:
    tier: int = TIER3

    def collect(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        route = ctx.settings.get("crawl_service_url")
        if route:
            try:
                return self._via_service(req, ctx, str(route))
            except FetchError as exc:
                ctx.note("tier3_service_error", reason=exc.reason)
                return self._result(
                    req,
                    Outcome.THROTTLED if exc.reason.startswith("throttled") else Outcome.FAILED,
                    reason=exc.reason,
                    degrade_to=TIER1,
                )
        return self._via_harvester(req, ctx)

    # ------------------------------------------------------------------ #

    def _via_service(self, req: CollectRequest, ctx: CollectContext, base: str) -> CollectResult:
        """Private crawler service, budgeted page count, JSON contract."""
        try:
            endpoint = validate.http_url(base.rstrip("/") + "/crawl")
            target = validate.http_url(req.seed_url or req.target)
            validate.private_host(_host_of(endpoint))
        except validate.UnsafeInput as exc:
            # A public crawl-service URL means a client's target list leaves the
            # stack. Refuse outright; the caller sees UNSAFE and does not retry.
            ctx.note("tier3_refused_endpoint", field=exc.field, rule=exc.rule)
            return self._result(req, Outcome.UNSAFE, reason=f"unsafe_endpoint:{exc.field}", degrade_to=TIER1)

        grant = ctx.limiter.try_acquire(req.org8, "web")
        if not grant.allowed:
            return self._result(req, Outcome.DENIED, reason=grant.reason or "cap_exhausted", degrade_to=TIER1)

        pages = validate.bounded_int(
            req.limits.get("max_pages", 10), lo=1, hi=MAX_PAGES_PER_CRAWL, field="max_pages"
        )
        payload = json.dumps(
            {
                "org": validate.org8(req.org8),
                "url": target,
                "max_pages": pages,
                "respect_robots": True,
                "extract": "markdown",
            }
        )
        try:
            response = ctx.http.post_json(
                endpoint, payload, org8=req.org8, platform="web", grant=grant,
                timeout_s=float(req.limits.get("timeout_s", CRAWL_BUDGET_S)),
            )
        except FetchError as exc:
            grant.drop()
            raise
        data = _loads(response.text)
        pages_out = data.get("pages") if isinstance(data, Mapping) else None
        if not isinstance(pages_out, list) or not pages_out:
            return self._result(req, Outcome.EMPTY, reason="crawl_returned_nothing", degrade_to=TIER1)
        items = tuple(self._page_items(page, req) for page in pages_out[:pages] if isinstance(page, Mapping))
        items = tuple(i for i in items if i is not None)
        if not items:
            return self._result(req, Outcome.EMPTY, reason="pages_without_text", degrade_to=TIER1)
        return self._result(
            req, Outcome.OK, items=items, degrade_to=None,
            cost=CostRecord(requests=1, elapsed_ms=int(response.header("X-Elapsed-Ms", "0") or 0),
                            bytes_in=len(response.body), tool_calls=1),
            observed={"pages": len(items)},
        )

    @staticmethod
    def _page_items(page: Mapping[str, Any], req: CollectRequest) -> Any:
        raw_url = str(page.get("url") or "")
        try:
            url = validate.http_url(raw_url) if raw_url else None
        except validate.UnsafeInput:
            return None
        title = validate.free_text(str(page.get("title", "")), max_len=200)
        body = validate.free_text(str(page.get("content") or page.get("markdown") or ""), max_len=8000)
        if not body:
            title, body = extract_article(str(page.get("html", "")))
        if not body:
            return None
        return item_from(
            platform="web",
            handle=title or (url or "page"),
            display_name=title,
            text=body,
            source_url=url,
            meta={"from_crawl": True},
        )

    def _via_harvester(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        """Domain surface walk through the allowlisted executable, under a scope."""
        runner = ctx.tools
        domain = _safe_domain(req.target)
        if domain is None:
            return self._result(req, Outcome.UNSAFE, reason="unsafe_target", degrade_to=TIER1)
        if runner is None or not runner.available("harvest"):
            return self._result(req, Outcome.UNAVAILABLE, reason="harvester_absent", degrade_to=TIER1)
        grant = ctx.limiter.try_acquire(req.org8, "web")
        if not grant.allowed:
            return self._result(req, Outcome.DENIED, reason=grant.reason or "cap_exhausted", degrade_to=TIER1)
        try:
            run = runner.run_tool(
                "harvest",
                ["--domain", domain, "--json", "--limit", str(MAX_PAGES_PER_CRAWL)],
                tier=TIER3,
                timeout_s=CRAWL_BUDGET_S,
            )
        except (validate.UnsafeInput, UnknownTool, ScopeUnsupported, OSError) as exc:
            grant.refund()   # the process never started, so the cap was never spent
            ctx.note("tier3_harvest_refused", kind=type(exc).__name__)
            return self._result(req, Outcome.UNAVAILABLE, reason="harvest_refused", degrade_to=TIER1)
        if run.sniped_oom:
            return self._result(req, Outcome.MEMORY, reason="scoped_kill", degrade_to=TIER1)
        if run.exit_code != 0:
            return self._result(req, runner.outcome_for(run), reason=f"harvest_exit_{run.exit_code}",
                                degrade_to=TIER1)
        data = _loads(run.stdout)
        rows = data.get("hosts") or data.get("emails") or data.get("results") or []
        items = tuple(
            item_from(
                platform="web",
                handle=validate.free_text(str(r.get("host", "")), max_len=80) or domain,
                text=validate.free_text(str(r.get("value", "")), max_len=400),
                meta={"surface": validate.free_text(str(r.get("kind", "host")), max_len=32)},
                secure={"email": validate.email(r["value"])}
                if r.get("value") and "@" in str(r.get("value", "")) and _valid_email(r["value"])
                else {},
            )
            for r in rows[:MAX_PAGES_PER_CRAWL]
            if isinstance(r, Mapping)
        )
        return self._result(
            req, Outcome.OK if items else Outcome.EMPTY, items=items,
            reason="" if items else "no_surface", degrade_to=None,
            cost=run.cost(), observed={"ram_peak_mb": run.peak_rss_mb, "rows": len(items)},
        )

    def _result(
        self,
        req: CollectRequest,
        outcome: Outcome,
        *,
        reason: str = "",
        degrade_to: int | None = None,
        items: tuple[Any, ...] = (),
        cost: CostRecord | None = None,
        observed: Mapping[str, Any] | None = None,
    ) -> CollectResult:
        return CollectResult(
            org8=req.org8,
            tier=TIER3,
            platform=req.platform,
            source_kind="crawled",
            outcome=outcome,
            items=tuple(items),
            reason=reason[:200],
            cost=cost or CostRecord(),
            degrade_to=degrade_to,
            observed=dict(observed or {}),
        )


_DOMAIN_RE = re.compile(r"^(?!-)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.(?!-)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


def _safe_domain(value: Any) -> str | None:
    """Only a bare registrable domain may reach the harvester."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower().rstrip(".")
    if len(text) > 253 or not _DOMAIN_RE.match(text):
        return None
    return text


def _valid_email(value: Any) -> bool:
    try:
        validate.email(value)
        return True
    except validate.UnsafeInput:
        return False


def _loads(text: str) -> Mapping[str, Any]:
    first = (text or "").strip().lstrip("\ufeff")
    if not first:
        return {}
    try:
        data = json.loads(first)
        return data if isinstance(data, Mapping) else {}
    except (json.JSONDecodeError, ValueError):
        for line in first.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, Mapping):
                        return parsed
                except (json.JSONDecodeError, ValueError):
                    continue
    return {}


def _host_of(url: str) -> str:
    _, sep, rest = url.partition("://")
    if not sep:
        return url
    host, _, _ = rest.partition("/")
    tail = host.rpartition(":")[2]
    return host.rsplit(":", 1)[0] if tail.isdigit() else host


TIER3_COLLECTOR = Tier3()
collect = TIER3_COLLECTOR.collect
