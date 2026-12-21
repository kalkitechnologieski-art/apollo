"""Tier0 — zero-browser collection. The workhorse: ~70% of all rows.

Nothing here opens a renderer, holds a cookie, or runs a browser engine, which is
why it can run inside the 260 MB worker container at all. The four paths are the
cheap ones, in the order they are tried for a given source:

* a platform's own JSON document endpoint (no key, no login, stable shape);
* a direct HTTP GET with a browser-shaped fingerprint for hosts that reject plain
  clients — the optional dependency, when installed, is a *fingerprint* upgrade,
  never a requirement;
* a media metadata probe for a video/podcast URL, via the allowlisted executable;
* article text extraction for a page we already have a URL for.

ToS posture for this tier: we only read documents a browser would fetch anyway, we
obey robots.txt (see ``http.Client.respect_robots``), and we send a real UA with a
contact URL. Where a platform's terms forbid automated access to a *specific*
endpoint, the platform is not wired here and the caller must go up the waterfall —
that is a deliberate gap, not an omission.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Mapping, Sequence

from collectors import validate
from collectors.base import (
    TIER0,
    CollectContext,
    CollectRequest,
    CollectResult,
    CollectedItem,
    CostRecord,
    Outcome,
    tier_label,
)
from collectors.http import FetchError, extract_comment_count, item_from
from collectors.memory import ScopeUnsupported, UnknownTool

#: Reddit's public listing endpoint. Documented as rate-limited rather than
#: forbidden; we treat it as untrusted input at 60 requests/day until the org
#: supplies OAuth, in which case the api layer raises the cap.
REDDIT_LISTING = "https://www.reddit.com/r/{sub}/{listing}.json?limit={limit}&raw_json=1"
REDDIT_USER = "https://www.reddit.com/user/{handle}/submitted.json?limit={limit}&raw_json=1"

MAX_ITEMS_DEFAULT = 25
JSON_KEYS = ("author", "title", "selftext", "permalink", "num_comments", "created_utc",
             "subreddit", "link_flair_text", "upvotes", "id", "url", "name", "score")


class _TextExtractor(HTMLParser):
    """Stdlib fallback when the optional extractor is absent.

    ~95% of prose extraction fidelity is enough for a *gate* decision, and this
    keeps Tier0 working on a box where the optional wheel failed to install.
    """

    _SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "form"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        if tag == "title":
            self._in_title = True
        if tag in {"p", "li", "h1", "h2", "h3", "br", "div"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title = (self.title + data).strip()[:200]
            return
        self.parts.append(data)

    def text(self, limit: int = 8000) -> str:
        joined = re.sub(r"[ \t]{2,}", " ", "".join(self.parts))
        return re.sub(r"\n\s*\n+", "\n", joined).strip()[:limit]


def html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(markup)
    except Exception:  # noqa: BLE001 - malformed markup is normal on the web
        return validate.free_text(re.sub(r"<[^>]+>", " ", markup), max_len=8000)
    return parser.text()


def extract_article(markup: str) -> tuple[str, str]:
    """(title, body). Optional dependency first, stdlib always.

    The optional extractor is chosen only if it returns usable prose: it is known
    to yield empty strings on heavily-templated pages, and an empty article must
    not become a silent empty signal.
    """
    title = ""
    body = ""
    try:  # pragma: no cover - optional dependency
        import trafilatura  # noqa: PLC0415

        body = (trafilatura.extract(markup, include_comments=False) or "").strip()
        meta = trafilatura.extract_metadata(markup)
        title = (getattr(meta, "title", "") or "").strip()
    except Exception:  # noqa: BLE001
        body = ""
    if len(body) < 200:
        fallback = html_to_text(markup)
        if len(fallback) > len(body):
            body = fallback
    if not title:
        found = re.search(r"(?is)<title[^>]*>(.{0,200}?)</title>", markup)
        title = validate.free_text(found.group(1) if found else "", max_len=200)
    return validate.free_text(title, max_len=200), validate.free_text(body, max_len=8000)


@dataclass(frozen=True, slots=True)
class Tier0:
    tier: int = TIER0

    # -- entry point -------------------------------------------------------- #

    def collect(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        """Never raises. A Tier0 failure returns a result the caller degrades on."""
        handler: Mapping[str, Any] = {
            "reddit": self._reddit,
            "telegram": self._telegram,
            "youtube": self._media,
            "web": self._article,
            "gmb": self._business_listing,
        }
        fn = handler.get(req.platform)
        if fn is None:
            return self._result(req, Outcome.UNAVAILABLE, reason="platform_not_wired_at_tier0",
                                degrade_to=TIER0)
        started = ctx.now
        try:
            return fn(req, ctx)
        except FetchError as exc:
            return self._result(
                req,
                Outcome.THROTTLED if exc.reason.startswith("throttled") else Outcome.BLOCKED
                if exc.reason.startswith("blocked") or "robots" in exc.reason
                else Outcome.FAILED,
                reason=exc.reason,
                degrade_to=TIER0,
                started=started,
                ctx=ctx,
            )
        except validate.UnsafeInput as exc:
            # Hostile input is a *result*: record the refusal, do not run it.
            ctx.note("tier0_refused_input", field=exc.field, rule=exc.rule)
            return self._result(req, Outcome.UNSAFE, reason=f"unsafe_input:{exc.field}", started=started, ctx=ctx)
        except Exception as exc:  # noqa: BLE001 - a tick must survive anything here
            ctx.note("tier0_error", kind=type(exc).__name__)
            return self._result(req, Outcome.FAILED, reason=f"internal:{type(exc).__name__}",
                                started=started, ctx=ctx)

    # -- reddit ------------------------------------------------------------- #

    def _reddit(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        limit = validate.bounded_int(req.limits.get("max_items", MAX_ITEMS_DEFAULT), lo=1, hi=100)
        if req.kind == "discover":
            sub = validate.handle(req.target)
            url = REDDIT_LISTING.format(sub=sub, listing="new", limit=limit)
        else:
            handle = validate.handle(req.target)
            url = REDDIT_USER.format(handle=handle, limit=limit)
        response = self._fetch(url, req, ctx)
        if response is None:
            return self._result(req, Outcome.DENIED, reason=ctx.http.throttle_reason or "grant_denied",
                                degrade_to=TIER0)
        payload = self._json(response.text)
        if payload is None:
            return self._result(req, Outcome.FAILED, reason="unparseable_document", degrade_to=TIER0)
        items = self._reddit_children(payload, req, ctx)
        if not items:
            return self._result(req, Outcome.EMPTY, reason="no_children", degrade_to=TIER0)
        return self._result(req, Outcome.OK, items=items, degrade_to=None)

    @staticmethod
    def _reddit_children(payload: Mapping[str, Any], req: CollectRequest, ctx: CollectContext) -> tuple[CollectedItem, ...]:
        out: list[CollectedItem] = []
        children = ((payload.get("data") or {}).get("children") or [])[:MAX_ITEMS_DEFAULT]
        for child in children:
            post = child.get("data") or {}
            if not isinstance(post, Mapping):
                continue
            try:
                author = validate.handle(post.get("author") or "unknown")
            except validate.UnsafeInput:
                # [deleted] and quarantined authors are normal, not attacks.
                continue
            body = validate.free_text(f"{post.get('title','')} {post.get('selftext','')}")
            comments = post.get("num_comments")
            out.append(
                item_from(
                    platform="reddit",
                    handle=author,
                    display_name=validate.free_text(post.get("author_flair_text") or author, max_len=120),
                    text=body,
                    source_url=f"https://www.reddit.com{post.get('permalink','')}"[:2048]
                    if post.get("permalink")
                    else None,
                    comment_count=int(comments) if isinstance(comments, int) else None,
                    posted_at=str(post.get("created_utc", ""))[:20] or None,
                    tags=tuple(
                        t for t in [validate.free_text(post.get("subreddit") or "", max_len=40)] if t
                    ),
                    meta={"flair": validate.free_text(post.get("link_flair_text") or "", max_len=60)},
                )
            )
            ctx.note("tier0_child", platform="reddit", handle=author)
        return tuple(out)

    # -- telegram ----------------------------------------------------------- #

    def _telegram(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        """MTProto read path. The client is *injected* by the worker.

        Credentials never come from a collector's own config: they are resolved per
        org from the control plane and handed in, so this module cannot be the place
        a session file leaks. A search is a read; nothing in this tier can post,
        because the injected client is a read-only facade (see ``TelegramReader``).
        """
        client = ctx.settings.get("telegram_reader")
        if client is None:
            return self._result(req, Outcome.UNAVAILABLE, reason="account_session_absent", degrade_to=TIER0)
        query = validate.free_text(req.target, max_len=120)
        limit = validate.bounded_int(req.limits.get("max_items", 25), lo=1, hi=50)
        grant = ctx.limiter.try_acquire(req.org8, "telegram")
        if not grant.allowed:
            return self._result(req, Outcome.DENIED, reason=grant.reason or "cap_exhausted", degrade_to=TIER0)
        try:
            rows: Sequence[Mapping[str, Any]] = client.search_messages(query, limit=limit)
        except Exception as exc:  # noqa: BLE001 - session dead, network down, flood wait
            grant.drop()
            ctx.note("tier0_telegram_error", kind=type(exc).__name__)
            return self._result(req, Outcome.FAILED, reason=f"reader_error:{type(exc).__name__}", degrade_to=TIER0)
        items: list[CollectedItem] = []
        for row in rows:
            text = validate.free_text(str(row.get("text", "")), max_len=4000)
            if not text:
                continue
            try:
                handle = validate.handle(str(row.get("sender") or "anon").lstrip("@"))
            except validate.UnsafeInput:
                continue
            items.append(
                item_from(
                    platform="telegram",
                    handle=handle,
                    text=text,
                    source_url=str(row.get("link", ""))[:2048] or None,
                    posted_at=str(row.get("date", ""))[:32] or None,
                    meta={"chat": validate.free_text(str(row.get("chat", "")), max_len=80)},
                )
            )
        return self._result(
            req, Outcome.OK if items else Outcome.EMPTY, items=tuple(items),
            reason="" if items else "no_messages", degrade_to=TIER0,
        )

    # -- media -------------------------------------------------------------- #

    def _media(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        url = validate.http_url(req.seed_url or req.target)
        runner = ctx.tools
        if runner is None or not runner.available("media_meta"):
            return self._result(req, Outcome.UNAVAILABLE, reason="runtime_unavailable", degrade_to=TIER0)
        try:
            run = runner.run_tool("media_meta", ["--dump-json", "--no-download", "--", url],
                                  tier=TIER0, timeout_s=45.0, scoped=False)
        except (validate.UnsafeInput, UnknownTool, ScopeUnsupported, OSError) as exc:
            ctx.note("tier0_media_refused", kind=type(exc).__name__)
            return self._result(req, Outcome.UNSAFE if isinstance(exc, validate.UnsafeInput) else Outcome.UNAVAILABLE,
                                reason="tool_refused", degrade_to=TIER0)
        if run.sniped_oom:
            return self._result(req, Outcome.MEMORY, reason="scoped_kill", degrade_to=TIER0)
        if run.exit_code != 0:
            return self._result(req, runner.outcome_for(run), reason=f"tool_exit_{run.exit_code}",
                                degrade_to=TIER0)
        payload = _first_json_object(run.stdout)
        if payload is None:
            return self._result(req, Outcome.FAILED, reason="unparseable_document", degrade_to=TIER0)
        uploader = str(payload.get("uploader") or payload.get("channel") or "")
        try:
            handle = validate.handle(uploader.replace(" ", "_")[:60] or "unknown")
        except validate.UnsafeInput:
            handle = "unknown"
        item = item_from(
            platform="youtube",
            handle=handle,
            display_name=validate.free_text(uploader, max_len=120),
            text=validate.free_text(str(payload.get("description", "")), max_len=4000),
            source_url=url,
            followers=_as_int(payload.get("channel_follower_count")),
            posted_at=str(payload.get("upload_date", ""))[:8] or None,
            meta={"duration_s": _as_int(payload.get("duration")), "view_count": _as_int(payload.get("view_count"))},
        )
        return self._result(req, Outcome.OK, items=(item,), degrade_to=None)

    # -- article ------------------------------------------------------------ #

    def _article(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        url = validate.http_url(req.seed_url or req.target)
        response = self._fetch(url, req, ctx)
        if response is None:
            return self._result(req, Outcome.DENIED, reason=ctx.http.throttle_reason or "grant_denied",
                                degrade_to=TIER0)
        title, body = extract_article(response.text)
        if not body:
            return self._result(req, Outcome.EMPTY, reason="no_extractable_text", degrade_to=TIER0)
        comments = extract_comment_count(response.text)
        items = (
            item_from(
                platform="web",
                handle=validate.free_text(title or url, max_len=80),
                display_name=validate.free_text(title, max_len=120),
                text=body,
                source_url=url,
                comment_count=comments,
                meta={"bytes": len(response.body)},
            ),
        )
        return self._result(req, Outcome.OK, items=items, degrade_to=None)

    # -- business listing (public, no login) -------------------------------- #

    def _business_listing(self, req: CollectRequest, ctx: CollectContext) -> CollectResult:
        """Public business directory page: name, category, phone, PIN.

        The phone is placed in ``secure`` so it cannot reach a log through a repr,
        and it is validated here rather than downstream — an unvalidated phone is
        both a PII hazard and a join-key hazard.
        """
        url = validate.http_url(req.seed_url or req.target)
        response = self._fetch(url, req, ctx)
        if response is None:
            return self._result(req, Outcome.DENIED, reason=ctx.http.throttle_reason or "grant_denied",
                                degrade_to=TIER0)
        title, body = extract_article(response.text)
        pin = _search_pin(body) or _search_pin(title)
        phones = re.findall(r"(?:\+91[\s-]?)?[6-9]\d{9}", body)
        secure: dict[str, str] = {}
        if phones:
            try:
                secure["phone"] = validate.phone_e164(phones[0])
            except validate.UnsafeInput:
                ctx.note("tier0_phone_refused", count=len(phones))
        email = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", body)
        if email:
            try:
                secure["email"] = validate.email(email[0])
            except validate.UnsafeInput:
                pass
        item = item_from(
            platform="gmb",
            handle=validate.free_text(title or url, max_len=80),
            display_name=validate.free_text(title, max_len=120),
            text=body[:4000],
            source_url=url,
            meta={"pin_code": pin} if pin else {},
            secure=secure,
        )
        return self._result(req, Outcome.OK, items=(item,), degrade_to=None)

    # -- plumbing ----------------------------------------------------------- #

    def _fetch(self, url: str, req: CollectRequest, ctx: CollectContext) -> Any:
        """Cap first, socket second — the only HTTP path this tier has.

        Returning ``None`` here means "we never sent": the caller reports DENIED and
        no platform-side counter moved. FetchError propagates to collect() so the
        throttle/block distinction survives with its reason token.
        """
        grant = ctx.limiter.try_acquire(req.org8, req.platform)
        if not grant.allowed:
            ctx.http.throttle_reason = grant.reason or "cap_exhausted"
            return None
        return ctx.http.fetch(url, org8=req.org8, platform=req.platform, grant=grant)

    def _json(self, text: str) -> Any:
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None

    def _result(
        self,
        req: CollectRequest,
        outcome: Outcome | str,
        *,
        items: Sequence[CollectedItem] = (),
        reason: str = "",
        degrade_to: int | None = None,
        started: float = 0.0,
        ctx: CollectContext | None = None,
    ) -> CollectResult:
        kind = outcome if isinstance(outcome, Outcome) else Outcome(outcome)
        cost = CostRecord()
        if ctx is not None and started:
            cost = CostRecord(elapsed_ms=int((ctx.now - started) * 1000), requests=len(ctx.http.calls))
        return CollectResult(
            org8=req.org8,
            tier=TIER0,
            platform=req.platform,
            source_kind="direct",
            outcome=kind,
            items=tuple(items),
            reason=reason[:200],
            cost=cost,
            degrade_to=degrade_to,
        )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_json_object(text: str) -> Any:
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
    return None


_PIN_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")


def _search_pin(text: str) -> str | None:
    found = _PIN_RE.search(text or "")
    return found.group(0) if found else None


TIER0_COLLECTOR = Tier0()
collect = TIER0_COLLECTOR.collect
