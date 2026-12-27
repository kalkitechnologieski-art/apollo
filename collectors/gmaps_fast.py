"""Google Maps fast-mode: rendered-text business extraction via Steel CDP.

Plain HTTP to google.com/maps returns a consent/JS shell with no business
payload (verified live). The rendered DOM ? via the Steel browser's CDP
endpoint on the app network ? contains names, ratings, categories,
addresses, hours and phone numbers in plain text. This module:

  * ``parse_maps_results_text`` ? pure parser over rendered innerText
    (fixture-tested against live captures);
  * ``fetch_maps_text`` ? one guarded CDP round-trip: open target, dismiss
    the Google consent wall ("Reject all"), read innerText, close target;
  * ``search_businesses`` ? fetch + parse, ``[]`` on any failure.

Kill switch: ``KALKI_GMAPS_FAST_ENABLED=false``. CDP base is
``KALKI_STEEL_CDP_URL`` (default ``http://kalki-browser:9223``, reachable
from the worker/cron containers on kalki-net). ``websockets`` is a guarded
import ? without it every entry point degrades to ``[]``/``None``.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request
from typing import Any

_RATING_RE = re.compile(r"^([0-5]\.\d)\(([\d,]+)\)$")
_ICON_ONLY_RE = re.compile(r"^[\ue000-\uf8ff\s]+$")


def _clean_lines(text: str) -> list[str]:
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or _ICON_ONLY_RE.match(line):
            continue
        out.append(line)
    return out


def parse_maps_results_text(text: str) -> list[dict[str, Any]]:
    """Parse rendered Maps results innerText into business dicts.

    Block shape (live capture 2026-12-27)::

        <name>            (rendered twice, consecutive)
        4.9(110)          rating(reviews)
        Vastu consultant ? Vikram Tower, 413-B, Sapna Sangeeta Rd
        Open ? Closes 9 PM ? 097550 45523

    Icon-glyph lines and action labels (Website/Directions) are skipped.
    Phones are kept only when they validate as Indian mobiles.
    """
    try:
        from collectors.agentic_pivot import extract_indian_mobiles
    except Exception:  # noqa: BLE001 - parser must stay usable standalone in tests
        extract_indian_mobiles = None  # type: ignore[assignment]

    lines = _clean_lines(text)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, line in enumerate(lines):
        m = _RATING_RE.match(line)
        if not m or i == 0:
            continue
        name = lines[i - 1]
        if _RATING_RE.match(name) or name.lower() in ("results", "share", "saved"):
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        category = ""
        address = ""
        if i + 1 < len(lines):
            seg = [s.strip() for s in lines[i + 1].split("?")]
            category = seg[0] if seg else ""
            address = " ? ".join(seg[1:]) if len(seg) > 1 else ""
        status_line = lines[i + 2] if i + 2 < len(lines) else ""
        phones: list[str] = []
        if extract_indian_mobiles is not None:
            for raw_phone in extract_indian_mobiles(f"{status_line} {address}"):
                digits = re.sub(r"\D", "", str(raw_phone))
                phones.append(digits if digits.startswith("+") else "+" + digits)
        hours = ""
        if "open" in status_line.lower() or "closed" in status_line.lower():
            hours = re.sub(r"[6-9]\d{4}[\s-]?\d{5}", "", status_line).strip(" ?")
            for ph in phones:
                hours = hours.replace(ph, "").strip(" ?")
        out.append({
            "name": name,
            "rating": float(m.group(1)),
            "reviews": int(m.group(2).replace(",", "")),
            "category": category,
            "address": address,
            "opening_hours": hours,
            "phone_e164": phones[0] if phones else "",
        })
    return out


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) > 2}


def pick_best(results: list[dict[str, Any]], wanted_name: str) -> dict[str, Any] | None:
    """Highest token-overlap result for ``wanted_name`` (None when no overlap)."""
    want = _tokens(wanted_name)
    if not want or not results:
        return None
    best: dict[str, Any] | None = None
    best_score = 0
    for r in results:
        score = len(want & _tokens(str(r.get("name") or "")))
        if score > best_score:
            best, best_score = r, score
    return best if best_score > 0 else None


def _cdp_base() -> str:
    return (os.environ.get("KALKI_STEEL_CDP_URL") or "http://kalki-browser:9223").rstrip("/")


def fetch_maps_text(query: str, *, timeout_s: float = 35.0) -> str | None:
    """One rendered Maps search via Steel CDP. None on any failure."""
    if (os.environ.get("KALKI_GMAPS_FAST_ENABLED") or "true").strip().lower() == "false":
        return None
    try:
        from websockets.sync.client import connect
    except Exception:  # noqa: BLE001 - guarded dependency
        return None
    base = _cdp_base()
    parsed = urllib.parse.urlparse(base)
    host_name = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9223
    try:
        ip = socket.gethostbyname(host_name)
    except Exception:  # noqa: BLE001
        ip = host_name
    http_base = f"http://{ip}:{port}"
    host_hdr = {"Host": f"127.0.0.1:{port}"}
    maps_url = ("https://www.google.com/maps/search/"
                + urllib.parse.quote_plus(query) + "?hl=en&gl=in")
    target_id = ""
    ws = None
    try:
        req = urllib.request.Request(
            http_base + "/json/new?" + urllib.parse.quote(maps_url, safe=""), method="PUT",
            headers=host_hdr)
        with urllib.request.urlopen(req, timeout=20) as r:
            target = json.loads(r.read())
        target_id = str(target["id"])
        ws_url = str(target["webSocketDebuggerUrl"])
        # Re-point the advertised loopback ws at the resolved CDP ip:port
        # (Chrome's returned URL omits the port when Host lacks it).
        ws_url = re.sub(r"^ws://[^/]+", f"ws://{ip}:{port}", ws_url)
        ws = connect(ws_url, max_size=20_000_000, open_timeout=15)
        counter = [0]

        def send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            counter[0] += 1
            ws.send(json.dumps({"id": counter[0], "method": method, "params": params or {}}))
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                msg = json.loads(ws.recv(timeout=timeout_s))
                if msg.get("id") == counter[0]:
                    return msg
            return {}

        def evaluate(expr: str) -> Any:
            resp = send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
            try:
                return resp["result"]["result"].get("value")
            except Exception:  # noqa: BLE001
                return None

        send("Page.enable")
        time.sleep(5)
        evaluate(
            "(() => { const b=[...document.querySelectorAll('button')]"
            ".find(x => /reject all/i.test(x.innerText||''));"
            " if (b) { b.click(); return 'rejected'; } return 'none'; })()")
        time.sleep(6)
        text = evaluate("document.body ? document.body.innerText.slice(0,20000) : ''")
        return text if isinstance(text, str) and text.strip() else None
    except Exception:  # noqa: BLE001 - browser path must never break enrichment
        return None
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:  # noqa: BLE001
            pass
        if target_id:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(http_base + "/json/close/" + target_id, headers=host_hdr),
                    timeout=10).read()
            except Exception:  # noqa: BLE001
                pass


def search_businesses(query: str, *, timeout_s: float = 35.0) -> list[dict[str, Any]]:
    """Rendered Maps businesses for a free-text query (``[]`` when unavailable)."""
    text = fetch_maps_text(query, timeout_s=timeout_s)
    if not text:
        return []
    return parse_maps_results_text(text)

