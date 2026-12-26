#!/usr/bin/env python3
"""Keyless public fetchers for the lanes in sourcemap.py (stdlib only).

Every lane here fetches a *public document* a logged-out browser could fetch:
Google News RSS, Reddit RSS (Atom), the Telegram ``t.me/s/`` web preview, and
public ATS job-board JSON. There are no cookies (the urllib opener is built
without a cookie processor), no credentials, no Authorization headers and no
login flows anywhere in this module -- the fetcher test asserts the wire
headers carry neither ``Cookie`` nor ``Authorization``.

All parsers emit the discovery JSONL record shape: raw parser output is fed
through normalize.normalize_results (canonical URL, platform classification,
noise drop, cross-run dedupe) and then stamped with niche/source/city/query/
fetched_at, exactly like run.py does for SearXNG results.
"""

from __future__ import annotations
import re

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

try:  # run as `python3 lanes.py` from discovery/
    from client import Pacing
    from normalize import clean_text, normalize_results
    import sourcemap as sm
except ImportError:  # pragma: no cover - package-style fallback
    from .client import Pacing  # type: ignore
    from .normalize import clean_text, normalize_results  # type: ignore
    from . import sourcemap as sm  # type: ignore

DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "out"
DEFAULT_USER_AGENT = "kalki-discovery/0.1 (public-data OSINT; polite; keyless lanes)"
MAX_BYTES_DEFAULT = 2_000_000
TIMEOUT_DEFAULT = 20.0


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Parsers (pure functions over already-fetched bodies; unit-tested, no network)
# ---------------------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem, names: tuple[str, ...]) -> str:
    for child in elem:
        if _local(child.tag) in names:
            return (child.text or "").strip()
    return ""


def _link_href(elem) -> str:
    """RSS <link> text, or Atom <link href=...> (prefer rel=alternate)."""
    fallback = ""
    for child in elem:
        if _local(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        text = (child.text or "").strip()
        url = href or text
        if not url:
            continue
        if child.attrib.get("rel") in (None, "alternate"):
            return url
        fallback = fallback or url
    return fallback


def parse_rss_feed(body, *, source_id: str = "rss", max_items: int = 50) -> list[dict]:
    """Parse RSS 2.0 and Atom (Reddit/YouTube style) feeds into raw records.

    Handles Google News RSS (item/title/link/description/pubDate), Reddit RSS
    (Atom entry/title/link/summary) and YouTube Atom (entry/title/link).
    Malformed XML yields [] -- a lane never crashes the hourly chain.
    """
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "replace")
    else:
        text = body or ""
    if not text.strip():
        return []
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError:
        return []
    out: list[dict] = []
    items = [e for e in root.iter() if _local(e.tag) in ("item", "entry")]
    for elem in items:
        if len(out) >= max_items:
            break
        link = _link_href(elem)
        if not link:
            continue
        title = _child_text(elem, ("title",))
        desc = _child_text(elem, ("description", "summary", "content", "media:description"))
        published = _child_text(elem, ("pubdate", "published", "updated", "dc:date", "date"))
        out.append({
            "url": link,
            "title": title,
            "content": desc,
            "snippet": desc,
            "engine": source_id,
            "score": 1.0,
            "published_at": published or None,
        })
    return out


def parse_youtube_rss(body, *, source_id: str = "youtube_rss", max_items: int = 50) -> list[dict]:
    """YouTube Atom feed parser. The lane is disabled until channel ids are
    seeded in sourcemap.YOUTUBE_CHANNEL_IDS; the parser itself is complete."""
    return parse_rss_feed(body, source_id=source_id, max_items=max_items)


class _TelegramPreviewParser(HTMLParser):
    """Collects tgme_widget_message blocks from a t.me/s/ preview page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.messages: list[dict] = []
        self._cur: dict | None = None
        self._capture = False
        self._capture_depth = 0

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if tag == "div" and "tgme_widget_message" in classes and attr.get("data-post"):
            if self._cur is not None:
                self.messages.append(self._cur)
            self._cur = {"post": attr["data-post"], "parts": [], "published_at": None}
            self._capture = False
            return
        if self._cur is None:
            return
        if tag == "div" and "tgme_widget_message_text" in classes:
            self._capture = True
            self._capture_depth = 1
            return
        if self._capture and tag == "div":
            self._capture_depth += 1
        if tag == "time" and attr.get("datetime") and not self._cur["published_at"]:
            self._cur["published_at"] = attr["datetime"]

    def handle_endtag(self, tag):
        if self._capture and tag == "div":
            self._capture_depth -= 1
            if self._capture_depth <= 0:
                self._capture = False

    def handle_data(self, data):
        if self._capture and self._cur is not None:
            self._cur["parts"].append(data)

    def close(self):
        super().close()
        if self._cur is not None:
            self.messages.append(self._cur)
            self._cur = None


def parse_telegram_preview(body, *, channel: str = "", source_id: str = "telegram_preview",
                           max_items: int = 50) -> list[dict]:
    """Parse a t.me/s/<channel> preview page into raw records.

    The generic Contact/View shell served for non-preview handles contains no
    ``tgme_widget_message`` blocks, so it correctly yields [].
    """
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "replace")
    else:
        text = body or ""
    parser = _TelegramPreviewParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed markup is normal input here
        return []
    out: list[dict] = []
    for msg in parser.messages:
        if len(out) >= max_items:
            break
        body_text = " ".join("".join(msg["parts"]).split()).strip()
        if not body_text:
            continue
        post = msg["post"].strip().lstrip("/")
        out.append({
            "url": f"https://t.me/{post}",
            "title": body_text[:120],
            "content": body_text,
            "snippet": body_text,
            "engine": source_id,
            "score": 1.0,
            "published_at": msg.get("published_at"),
            "channel": channel or post.split("/")[0],
        })
    return out


def parse_ats_json(body, *, kind: str, slug: str = "", company: str = "",
                   source_id: str = "ats_boards", max_items: int = 50) -> list[dict]:
    """Parse Greenhouse / Lever / Ashby public job-board JSON into raw records."""
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", "replace")
    if isinstance(body, str):
        try:
            data = json.loads(body)
        except ValueError:
            return []
    else:
        data = body
    out: list[dict] = []

    def add(url, title, snippet, published=None, location=""):
        if not url or len(out) >= max_items:
            return
        out.append({
            "url": url,
            "title": title or "",
            "content": snippet or "",
            "snippet": snippet or "",
            "engine": source_id,
            "score": 1.0,
            "published_at": published,
            "job_title": (title or "")[:180],
            "company": company,
            "ats_kind": kind,
            "location": location or "",
        })

    if kind == "greenhouse":
        jobs = (data or {}).get("jobs") or [] if isinstance(data, dict) else []
        for job in jobs:
            loc = ((job.get("location") or {}).get("name") or "") if isinstance(job, dict) else ""
            add(job.get("absolute_url"), job.get("title"),
                job.get("company_name") or company or loc,
                job.get("first_published") or job.get("updated_at"), loc)
    elif kind == "lever":
        jobs = data if isinstance(data, list) else []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            cats = job.get("categories") or {}
            loc = cats.get("location") or ""
            desc = job.get("descriptionPlain") or ""
            snippet = desc[:500] or company or loc
            created = job.get("createdAt")
            published = None
            if isinstance(created, (int, float)) and created > 0:
                published = datetime.fromtimestamp(created / 1000.0, tz=timezone.utc).isoformat()
            add(job.get("hostedUrl") or job.get("applyUrl"), job.get("text"),
                snippet, published, loc)
    elif kind == "ashby":
        jobs = (data or {}).get("jobs") or [] if isinstance(data, dict) else []
        for job in jobs:
            if job.get("isListed") is False:
                continue
            loc = job.get("location") or ""
            dept = job.get("department") or job.get("team") or ""
            add(job.get("jobUrl") or job.get("applyUrl"), job.get("title"),
                " · ".join(x for x in (company, dept, loc) if x),
                job.get("publishedAt"), loc)
    else:
        raise ValueError(f"unknown ATS kind {kind!r}")
    return out




_MAHARERA_REGNO_RE = re.compile(r"#\s*(P\d{11,})")


def _clean_html_text(fragment: str) -> str:
    import html as _html_lib

    text = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", _html_lib.unescape(text)).strip()


def parse_maharera_listing(body, *, source_id: str = "maharera_listing",
                           max_items: int = 20) -> list[dict]:
    """Parse MahaRERA SSR listing cards into raw records (listing-only).

    Card shape (verified live 2026-12-26): regno in ``<p class="p-0"># P?</p>``,
    project in ``<h4 class="title4"><strong>``, promoter company in
    ``<p class="darkBlue bold ">``, Maps coords + locality text in the
    listingList, District/Pincode label-value pairs, and the public detail
    href (maharerait ?/public/project/view/<id>). Promoter phone/email/PAN
    are deliberately never extracted. Malformed/absent markup yields [].
    """
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "replace")
    else:
        text = body or ""
    if not text.strip():
        return []
    out: list[dict] = []
    matches = list(_MAHARERA_REGNO_RE.finditer(text))
    for i, m in enumerate(matches):
        if len(out) >= max_items:
            break
        end = matches[i + 1].start() if i + 1 < len(matches) else m.start() + 3500
        chunk = text[m.start():end]
        proj_m = re.search(r'<h4 class="title4"><strong>(.*?)</strong>', chunk, re.S)
        project = _clean_html_text(proj_m.group(1)) if proj_m else ""
        if not project:
            continue
        regno = m.group(1)
        prom_m = re.search(r'<p class="darkBlue bold[^"]*">(.*?)</p>', chunk, re.S)
        promoter = _clean_html_text(prom_m.group(1)) if prom_m else ""
        dist_m = re.search(r'District</div>\s*<p>(.*?)</p>', chunk, re.S)
        district = _clean_html_text(dist_m.group(1)) if dist_m else ""
        pin_m = (re.search(r'Pincode</div>\s*<p>(\d{6})</p>', chunk)
                 or re.search(r"\b([1-9][0-9]{5})\b", chunk))
        pin = pin_m.group(1) if pin_m else ""
        detail_m = re.search(r'href="(https://maharerait\.maharashtra\.gov\.in/public/project/view/\d+)"', chunk)
        coords_m = re.search(r"query=(-?\d+\.\d+),(-?\d+\.\d+)", chunk)
        url = (detail_m.group(1) if detail_m else
               f"https://www.maharera.maharashtra.gov.in/projects-search-result?regno={regno}")
        snippet = f"Real estate project {project} ({regno})"
        if promoter:
            snippet += f" by {promoter}"
        if district:
            snippet += f", {district}"
        if pin:
            snippet += f" {pin}"
        snippet += " - MahaRERA registered project"
        rec: dict = {
            "url": url,
            "title": project,
            "content": snippet,
            "snippet": snippet,
            "engine": source_id,
            "score": 1.0,
            "published_at": None,
            "company": promoter,
            "district": district,
            "pin_code": pin,
        }
        if coords_m:
            rec["lat"] = float(coords_m.group(1))
            rec["lng"] = float(coords_m.group(2))
        out.append(rec)
    return out




def parse_hn_algolia(body, *, source_id: str = "hn_algolia", max_items: int = 25) -> list[dict]:
    """Parse HN Algolia search_by_date JSON into raw records.

    Hit shape: title, url (may be null for Ask HN), story_text/text (HTML),
    created_at, objectID. URL-less hits point at the HN discussion page.
    Malformed JSON yields [] -- a lane never crashes the hourly chain.
    """
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "replace")
    else:
        text = body or ""
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return []
    out: list[dict] = []
    for hit in hits:
        if len(out) >= max_items or not isinstance(hit, dict):
            continue
        title = _clean_html_text(str(hit.get("title") or hit.get("story_title") or ""))
        if not title:
            continue
        url = str(hit.get("url") or "").strip()
        if not url and hit.get("objectID"):
            url = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        if not url:
            continue
        snippet = _clean_html_text(str(hit.get("story_text") or hit.get("text") or ""))[:600]
        out.append({
            "url": url,
            "title": title,
            "content": snippet,
            "snippet": snippet,
            "engine": source_id,
            "score": 1.0,
            "published_at": hit.get("created_at") or None,
        })
    return out


def records_from_raw(raws, seen, *, niche, source, city, query, fetched_at,
                     max_items=20, lane_url="", extra_by_url=None) -> list[dict]:
    """Normalize raw parser output into the discovery JSONL record shape.

    Reuses normalize.normalize_results for canonicalisation/dedupe/platform
    classification, then stamps the lane fields run.py stamps.
    """
    kept = normalize_results(raws, seen, max_per_query=max_items)
    by_url = {}
    for raw in raws:
        u = raw.get("url") or ""
        if u:
            by_url[u] = raw
    for rec in kept:
        raw = by_url.get(rec["url"], {})
        rec.update({
            "niche": niche,
            "source": source,
            "city": city,
            "query": query,
            "fetched_at": fetched_at,
            "lane_url": lane_url,
        })
        if raw.get("published_at"):
            rec["published_at"] = raw["published_at"]
        for key in ("job_title", "company", "ats_kind", "location", "channel", "pin_code", "district"):
            if raw.get(key):
                rec[key] = raw[key]
        if extra_by_url and rec["canonical_url"] in extra_by_url:
            rec.update(extra_by_url[rec["canonical_url"]])
    return kept


# ---------------------------------------------------------------------------
# Keyless fetcher: pacing >= source floor, retry once, size cap, no cookies
# ---------------------------------------------------------------------------

@dataclass
class FetchOutcome:
    url: str
    status: int | None = None
    body: str = ""
    error: str = ""
    attempts: int = 0


class KeylessFetcher:
    """Stdlib-urllib fetcher for public documents only.

    ``transport(url, headers) -> (status, body_bytes)`` is injectable for
    tests; the default transport builds an opener with *no* cookie processor,
    so no Cookie header can ever be sent or stored.
    """

    def __init__(self, *, timeout: float = TIMEOUT_DEFAULT, max_bytes: int = MAX_BYTES_DEFAULT,
                 max_retries: int = 1, user_agent: str = DEFAULT_USER_AGENT,
                 transport=None, clock=time.monotonic, sleep=time.sleep):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_retries = max_retries  # retry-once by default (1 retry after the first attempt)
        self.user_agent = user_agent
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._pacers: dict[str, Pacing] = {}
        self.stats: dict[str, int] = {"requests": 0, "retries": 0, "errors": 0, "ok": 0}

    def _pacer(self, pacing_s: float) -> Pacing:
        key = f"{pacing_s:.3f}"
        if key not in self._pacers:
            self._pacers[key] = Pacing(max(2.0, pacing_s), clock=self._clock, sleep=self._sleep)
        return self._pacers[key]

    def _default_transport(self, url: str, headers: dict) -> tuple[int, bytes]:
        req = urllib.request.Request(url, headers=headers)
        opener = urllib.request.build_opener()  # no HTTPCookieProcessor -> no cookies, ever
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                return resp.status, resp.read(self.max_bytes + 1)
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read(self.max_bytes + 1)
            except Exception:  # noqa: BLE001
                return exc.code, b""

    def fetch(self, url: str, *, pacing_s: float = 2.0) -> FetchOutcome:
        headers = {"User-Agent": self.user_agent,
                   "Accept": "application/rss+xml, application/atom+xml, application/json, text/html;q=0.9, */*;q=0.5"}
        outcome = FetchOutcome(url=url)
        pacer = self._pacer(pacing_s)
        for attempt in range(self.max_retries + 1):
            if attempt:
                self.stats["retries"] += 1
                self._sleep(2.0 * attempt)
            self.stats["requests"] += 1
            outcome.attempts += 1
            pacer.wait()
            try:
                transport = self._transport or self._default_transport
                status, body = transport(url, dict(headers))
            except Exception as exc:  # noqa: BLE001 - network failure is a lane outcome, not a crash
                outcome.status = None
                outcome.error = f"unreachable:{type(exc).__name__}"
                self.stats["errors"] += 1
                if attempt < self.max_retries:
                    continue
                return outcome
            outcome.status = int(status)
            if isinstance(body, str):
                body = body.encode("utf-8", "replace")
            if len(body) > self.max_bytes:
                outcome.error = "too_large"
                outcome.body = ""
                self.stats["errors"] += 1
                return outcome
            outcome.body = body.decode("utf-8", "replace")
            outcome.error = ""
            if status == 429 or 500 <= status < 600:
                self.stats["errors"] += 1
                if attempt < self.max_retries:
                    continue
                return outcome
            if 200 <= status < 300:
                self.stats["ok"] += 1
            else:
                self.stats["errors"] += 1
            return outcome
        return outcome


# ---------------------------------------------------------------------------
# Run plan (built from sourcemap; budgets/cadences live there, not here)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LaneRequest:
    source_id: str
    niche: str
    url: str
    city: str | None = None
    query: str = ""
    ats_kind: str = ""
    ats_slug: str = ""
    company: str = ""


def build_plan(niches, source_ids, *, city_override=None) -> list[LaneRequest]:
    """Ordered lane requests for the given niches x sources, per-source capped
    at the sourcemap budget_cap. SearXNG (run.py) and disabled lanes are skipped."""
    plan: list[LaneRequest] = []
    for source_id in source_ids:
        spec = sm.get_source(source_id)
        if spec.id == "searxng_dorks":
            continue  # run.py owns SearXNG; lanes.py never talks to it
        if not spec.enabled:
            continue
        reqs: list[LaneRequest] = []
        for niche in niches:
            if niche not in spec.niches:
                continue
            niche_spec = sm.NICHES[niche]
            city = city_override or niche_spec["cities"][0]
            if spec.kind == "google_news_rss":
                for q in sm.google_news_queries(niche, city=city):
                    reqs.append(LaneRequest(spec.id, niche, sm.google_news_url(q),
                                            city=city, query=q))
            elif spec.kind == "reddit_rss":
                for sub in sm.REDDIT_SUBREDDITS[niche]:
                    reqs.append(LaneRequest(spec.id, niche, sm.reddit_rss_url(sub),
                                            city=city, query=f"r/{sub}"))
            elif spec.kind == "telegram_preview":
                for ch in sm.TELEGRAM_CHANNELS[niche]:
                    reqs.append(LaneRequest(spec.id, niche, sm.telegram_preview_url(ch),
                                            city=city, query=ch))
            elif spec.kind == "ats_boards":
                for board in sm.ATS_BOARDS:
                    if board["niche"] != niche:
                        continue
                    reqs.append(LaneRequest(spec.id, niche, sm.ats_url(board["kind"], board["slug"]),
                                            city=city, query=f"{board['kind']}:{board['slug']}",
                                            ats_kind=board["kind"], ats_slug=board["slug"],
                                            company=board.get("company", "")))
            elif spec.kind == "maharera_listing":
                for page in range(1, spec.budget_cap + 1):
                    reqs.append(LaneRequest(spec.id, niche,
                                            sm.MAHARERA_TEMPLATE.format(page=page),
                                            city=city, query=f"page={page}"))
            elif spec.kind == "hn_algolia":
                for role in sm.NICHES[niche]["roles"]:
                    reqs.append(LaneRequest(
                        spec.id, niche,
                        sm.HN_ALGOLIA_TEMPLATE.format(q=urllib.parse.quote_plus(role)),
                        city=city, query=role))
            elif spec.kind == "youtube_rss":
                for cid in sm.YOUTUBE_CHANNEL_IDS[niche]:
                    reqs.append(LaneRequest(spec.id, niche,
                                            sm.YOUTUBE_TEMPLATE.format(channel_id=cid),
                                            city=city, query=cid))
        plan.extend(reqs[: spec.budget_cap])
    return plan


def due_sources(plan, state: dict, now_epoch: float) -> set[str]:
    """Source ids in plan whose cadence has elapsed since the last attempt."""
    due: set[str] = set()
    last = (state or {}).get("last_attempt") or {}
    for req in plan:
        spec = sm.get_source(req.source_id)
        prev = last.get(req.source_id)
        if prev is None or now_epoch - float(prev) >= spec.cadence_s:
            due.add(req.source_id)
    return due


def parse_body(req: LaneRequest, body, *, max_items: int) -> list[dict]:
    spec = sm.get_source(req.source_id)
    if spec.kind in ("google_news_rss", "reddit_rss"):
        return parse_rss_feed(body, source_id=req.source_id, max_items=max_items)
    if spec.kind == "telegram_preview":
        return parse_telegram_preview(body, channel=req.query, source_id=req.source_id,
                                      max_items=max_items)
    if spec.kind == "ats_boards":
        return parse_ats_json(body, kind=req.ats_kind, slug=req.ats_slug,
                              company=req.company, source_id=req.source_id, max_items=max_items)
    if spec.kind == "maharera_listing":
        return parse_maharera_listing(body, source_id=req.source_id, max_items=max_items)
    if spec.kind == "hn_algolia":
        return parse_hn_algolia(body, source_id=req.source_id, max_items=max_items)
    if spec.kind == "youtube_rss":
        return parse_youtube_rss(body, source_id=req.source_id, max_items=max_items)
    return []


def write_jsonl(records, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing/corrupt state just means "due"
        return {}


def save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description="Keyless public lanes (RSS/telegram-preview/ATS JSON). No accounts, no proxies, no cookies.",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--niche", default="all", choices=[*sm.NICHES, "all"])
    p.add_argument("--source", default="all",
                   choices=["all", *[s.id for s in sm.SOURCES if s.id != "searxng_dorks"]])
    p.add_argument("--city", default=None)
    p.add_argument("--budget", type=int, default=27, help="hard cap on HTTP requests this run (retries included)")
    p.add_argument("--limit-per-request", type=int, default=20, help="max kept records per fetched document")
    p.add_argument("--timeout", type=float, default=TIMEOUT_DEFAULT)
    p.add_argument("--max-bytes", type=int, default=MAX_BYTES_DEFAULT)
    p.add_argument("--out", default=str(DEFAULT_OUT_DIR))
    p.add_argument("--force", action="store_true", help="ignore cadence state (sourcemap cadence_s)")
    p.add_argument("--dry-run", action="store_true", help="print planned requests, send nothing")
    p.add_argument("--json", action="store_true", help="machine-readable summary on stdout")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    niches = tuple(sm.NICHES) if args.niche == "all" else (args.niche,)
    if args.source == "all":
        source_ids = [s.id for s in sm.SOURCES if s.id != "searxng_dorks"]
    else:
        source_ids = [args.source]
    try:
        plan = build_plan(niches, source_ids, city_override=args.city)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.budget is not None:
        plan = plan[: max(0, args.budget)]

    out_dir = Path(args.out)
    state_path = out_dir / "lanes-state.json"
    now_epoch = time.time()
    state = load_state(state_path)
    if not args.force and not args.dry_run:
        due = due_sources(plan, state, now_epoch)
        skipped = sorted({r.source_id for r in plan} - due)
        if skipped:
            plan = [r for r in plan if r.source_id in due]
            for sid in skipped:
                print(f"  cadence-skip {sid} (cadence {sm.get_source(sid).cadence_s}s; --force overrides)")

    if args.dry_run:
        print(f"planned {len(plan)} requests (budget {args.budget}):")
        for i, r in enumerate(plan, 1):
            print(f"  [{i:2d}] {r.source_id:18s} {r.niche:10s} {r.url}")
        return 0

    fetcher = KeylessFetcher(timeout=args.timeout, max_bytes=args.max_bytes)
    seen: set[str] = set()
    records: list[dict] = []
    per_request: list[dict] = []
    attempted_sources: set[str] = set()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    files: dict[str, Path] = {}

    for req in plan:
        if fetcher.stats["requests"] >= max(0, args.budget):
            print(f"  stopped: request budget of {args.budget} exhausted")
            break
        spec = sm.get_source(req.source_id)
        attempted_sources.add(req.source_id)
        outcome = fetcher.fetch(req.url, pacing_s=spec.pacing_s)
        kept: list[dict] = []
        if outcome.error != "too_large" and outcome.status is not None and 200 <= outcome.status < 300:
            try:
                raws = parse_body(req, outcome.body, max_items=args.limit_per_request)
            except Exception:  # noqa: BLE001 - one bad body must not kill the lane run
                raws = []
            kept = records_from_raw(
                raws, seen, niche=req.niche, source=req.source_id, city=req.city,
                query=req.query, fetched_at=now_iso(), max_items=args.limit_per_request,
                lane_url=req.url)
            if kept:
                path = files.get(req.source_id)
                if path is None:
                    path = out_dir / f"lanes-{stamp}-{req.source_id}.jsonl"
                    files[req.source_id] = path
                write_jsonl(kept, path)
                records.extend(kept)
        per_request.append({
            "source": req.source_id, "niche": req.niche, "url": req.url,
            "status": outcome.status, "error": outcome.error or None,
            "attempts": outcome.attempts, "records": len(kept),
        })
        print(f"  {req.source_id:18s} {req.niche:10s} status={outcome.status} "
              f"records={len(kept)}{' error=' + outcome.error if outcome.error else ''} {req.url}")

    if attempted_sources:
        last = dict(state.get("last_attempt") or {})
        for sid in attempted_sources:
            last[sid] = now_epoch
        state["last_attempt"] = last
        save_state(state_path, state)

    from collections import Counter
    summary = {
        "planned": len(plan),
        "records": len(records),
        "requests": fetcher.stats["requests"],
        "retries": fetcher.stats["retries"],
        "errors": fetcher.stats["errors"],
        "by_source": dict(Counter(r["source"] for r in records)),
        "per_request": per_request,
        "outputs": {k: str(v) for k, v in files.items()},
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"lanes summary records={len(records)} requests={fetcher.stats['requests']} "
              f"retries={fetcher.stats['retries']} errors={fetcher.stats['errors']} "
              f"by_source={summary['by_source']}")
    return 0  # a lane run that completed (even with 429s) must not break the cron chain


if __name__ == "__main__":
    sys.exit(main())
