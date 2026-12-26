"""World-class zero-waste website & contact-page enricher for KALKI / ASTRADESK.

Maximizes verified email & WhatsApp discovery while spending **~0 MB** of mobile
proxy bandwidth:

1. **Direct VPS fetch first (0 MB proxy)** on the homepage and up to 2 discovered
   contact/about links (``/contact``, ``/contact-us``, ``/about``).
2. **Smart proxy fallback** — only retries via ``KALKI_PROXY_OSINT_URL`` when the
   direct fetch hits ``403`` / ``429`` / ``503`` (via :mod:`collectors.proxy_router`).
3. **Defeats common obfuscation:**
   - Cloudflare ``data-cfemail`` / ``/cdn-cgi/l/email-protection#...`` XOR decoder
   - ``mailto:`` and ``tel:`` anchor links
   - JSON-LD (``application/ld+json``) ``telephone``, ``email``, ``address``
   - ``wa.me/`` & ``api.whatsapp.com/send?phone=`` (Tier-1 native WhatsApp proof)
4. **Strict hygiene & verification:**
   - Drops junk/gaming/wallpaper domains before any fetch
   - Runs :func:`collectors.email_hygiene.verify_email_hygiene` (disposable, junk,
     typo suggestion, optional AfterShip verifier & DNS MX check)
   - Normalizes Indian mobiles strictly to ``91[6-9]\\d{9}`` (rejects landlines & 1800)
   - Extracts social pivots (IG/FB/LinkedIn/YT/Telegram), Indian cities & 6-digit PINs
"""

from __future__ import annotations

import html as html_lib
import json
import re
from dataclasses import dataclass, field
from typing import Final
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from collectors.agentic_pivot import (
    extract_cities,
    extract_indian_mobiles,
    is_junk_url,
)
from collectors.email_hygiene import EmailHygieneResult, verify_email_hygiene
from collectors.proxy_router import ProxyBudgetTracker, resolve_proxy_for_lane

_CF_EMAIL_RE: Final[re.Pattern[str]] = re.compile(
    r'(?:data-cfemail="|/cdn-cgi/l/email-protection#)([0-9a-fA-F]{6,})'
)
_MAILTO_RE: Final[re.Pattern[str]] = re.compile(
    r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24})", re.IGNORECASE
)
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24})\b"
)
_WA_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:wa\.me|api\.whatsapp\.com/send\?phone=)/?\+?(\d{10,15})", re.IGNORECASE
)
_TEL_RE: Final[re.Pattern[str]] = re.compile(r"tel:(\+?[\d\s\-()]{10,18})", re.IGNORECASE)
_JSONLD_RE: Final[re.Pattern[str]] = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_HREF_RE: Final[re.Pattern[str]] = re.compile(r'href=["\']([^"\'#]+)["\']', re.IGNORECASE)
_PIN_RE: Final[re.Pattern[str]] = re.compile(r"\b([1-8]\d{5})\b")
_SOCIAL_PATTERNS: Final[dict[str, re.Pattern[str]]] = {
    "instagram": re.compile(r"https?://(?:www\.)?instagram\.com/[A-Za-z0-9_.]+/?", re.IGNORECASE),
    "facebook": re.compile(r"https?://(?:www\.)?facebook\.com/[A-Za-z0-9_.-]+/?", re.IGNORECASE),
    "linkedin": re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:in|company)/[A-Za-z0-9_.-]+/?", re.IGNORECASE),
    "youtube": re.compile(r"https?://(?:www\.)?youtube\.com/(?:@|channel/|c/)[A-Za-z0-9_.-]+/?", re.IGNORECASE),
    "telegram": re.compile(r"https?://(?:www\.)?t\.me/[A-Za-z0-9_]+/?", re.IGNORECASE),
}
_CONTACT_LINK_WORDS: Final[tuple[str, ...]] = ("contact", "about", "reach", "enquiry", "connect", "book")


@dataclass(frozen=True, slots=True)
class SiteEnrichmentResult:
    url: str
    status_code: int | None
    proxy_used: bool
    pages_fetched: int
    emails: tuple[str, ...] = ()
    best_email: str | None = None
    email_checks: tuple[EmailHygieneResult, ...] = ()
    wa_e164: tuple[str, ...] = ()
    wa_native_links: tuple[str, ...] = ()
    best_wa: str | None = None
    cities: tuple[str, ...] = ()
    pin_codes: tuple[str, ...] = ()
    socials: dict[str, str] = field(default_factory=dict)
    contact_tier: str = "HANDLE_ONLY"
    reason: str = ""


def decode_cf_email(hex_str: str) -> str | None:
    """Decode Cloudflare's XOR email-protection hex string."""
    try:
        raw = bytes.fromhex(hex_str)
        if len(raw) < 4:
            return None
        key = raw[0]
        decoded = bytes(b ^ key for b in raw[1:]).decode("utf-8", errors="ignore").strip().lower()
        return decoded if "@" in decoded else None
    except ValueError:
        return None


def _fetch_html(
    url: str,
    *,
    proxy_url: str | None = None,
    timeout_s: float = 8.0,
    max_bytes: int = 220_000,
) -> tuple[int | None, str, int]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
    }
    req = Request(url, headers=headers)
    try:
        if proxy_url:
            opener = build_opener(ProxyHandler({"http": proxy_url, "https": proxy_url}))
            resp_ctx = opener.open(req, timeout=timeout_s)
        else:
            resp_ctx = urlopen(req, timeout=timeout_s)  # noqa: S310 - public http/https URL
        with resp_ctx as resp:
            status = getattr(resp, "status", 200)
            ct = str(resp.headers.get("Content-Type") or "").lower()
            if ct and "html" not in ct and "xml" not in ct and "text" not in ct:
                return status, "", 0
            data = resp.read(max_bytes)
            return status, data.decode("utf-8", errors="replace"), len(data)
    except HTTPError as exc:
        return int(exc.code), "", 0
    except (URLError, OSError, TimeoutError, ValueError):
        return None, "", 0


def _extract_jsonld_contacts(raw_html: str) -> tuple[list[str], list[str]]:
    emails: list[str] = []
    phones: list[str] = []
    for m in _JSONLD_RE.finditer(raw_html):
        blob = m.group(1).strip()
        try:
            obj = json.loads(blob)
        except json.JSONDecodeError:
            continue
        stack = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, list):
                stack.extend(cur)
            elif isinstance(cur, dict):
                em = cur.get("email")
                if isinstance(em, str) and "@" in em:
                    emails.append(em.strip().lower().removeprefix("mailto:"))
                ph = cur.get("telephone")
                if isinstance(ph, str):
                    phones.append(ph)
                stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
    return emails, phones


def _find_contact_links(base_url: str, raw_html: str, *, limit: int = 2) -> list[str]:
    base_host = urlparse(base_url).netloc.lower().removeprefix("www.")
    seen: set[str] = {base_url.rstrip("/")}
    out: list[str] = []
    for m in _HREF_RE.finditer(raw_html):
        href = m.group(1).strip()
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower().removeprefix("www.") != base_host:
            continue
        low_path = parsed.path.lower()
        if any(word in low_path for word in _CONTACT_LINK_WORDS):
            norm = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
                if len(out) >= limit:
                    break
    return out


def extract_contacts_from_html(raw_html: str) -> dict[str, object]:
    """Extract raw emails (incl. CF-protected & JSON-LD), WA links, phones, cities, PINs, socials."""
    emails: list[str] = []
    wa_links: list[str] = []
    wa_e164: list[str] = []
    socials: dict[str, str] = {}

    for m in _CF_EMAIL_RE.finditer(raw_html):
        dec = decode_cf_email(m.group(1))
        if dec and dec not in emails:
            emails.append(dec)

    ld_emails, ld_phones = _extract_jsonld_contacts(raw_html)
    for em in ld_emails:
        if em not in emails:
            emails.append(em)

    for m in _MAILTO_RE.finditer(raw_html):
        em = m.group(1).lower()
        if em not in emails:
            emails.append(em)

    for m in _WA_RE.finditer(raw_html):
        raw = re.sub(r"\D", "", m.group(1))
        if len(raw) == 10 and raw[0] in "6789":
            raw = f"91{raw}"
        if raw.startswith("91") and len(raw) == 12 and raw[2] in "6789":
            if raw not in wa_e164:
                wa_e164.append(raw)
            link = f"https://wa.me/{raw}"
            if link not in wa_links:
                wa_links.append(link)

    for name, pat in _SOCIAL_PATTERNS.items():
        m = pat.search(raw_html)
        if m:
            socials[name] = m.group(0)

    # Strip tags for visible text email/phone/city/PIN scan.
    no_scripts = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", no_scripts))

    for m in _EMAIL_RE.finditer(text):
        em = m.group(1).lower().rstrip(".,;")
        if em not in emails:
            emails.append(em)

    tel_blob = " ".join([*(m.group(1) for m in _TEL_RE.finditer(raw_html)), *ld_phones, text])
    for num in extract_indian_mobiles(tel_blob):
        if num not in wa_e164:
            wa_e164.append(num)

    cities = extract_cities(text)
    pins = list(dict.fromkeys(_PIN_RE.findall(text)))[:5]
    return {
        "emails": emails[:8],
        "wa_e164": wa_e164[:6],
        "wa_native_links": wa_links[:4],
        "cities": cities[:4],
        "pin_codes": pins,
        "socials": socials,
    }


def enrich_website(
    url: str,
    *,
    budget: ProxyBudgetTracker | None = None,
    check_mx: bool = True,
    aftership_url: str | None = None,
    follow_contact_links: bool = True,
    timeout_s: float = 8.0,
) -> SiteEnrichmentResult:
    """Crawl a public business website direct-first (0 MB proxy), retrying 403/429 via mobile IP."""
    if not url or not url.startswith(("http://", "https://")) or is_junk_url(url):
        return SiteEnrichmentResult(url=url, status_code=None, proxy_used=False, pages_fetched=0, reason="skipped_junk_or_invalid")

    status, body, _ = _fetch_html(url, proxy_url=None, timeout_s=timeout_s)
    proxy_used = False
    if status in (403, 429, 503):
        proxy_url, _ = resolve_proxy_for_lane("website_403_retry", budget=budget, direct_status_code=status)
        if proxy_url:
            p_status, p_body, nbytes = _fetch_html(url, proxy_url=proxy_url, timeout_s=timeout_s)
            if budget is not None:
                budget.record("website_403_retry", nbytes)
            proxy_used = True
            if p_body:
                status, body = p_status, p_body

    if not body:
        return SiteEnrichmentResult(url=url, status_code=status, proxy_used=proxy_used, pages_fetched=0, reason="fetch_empty")

    pages = [body]
    if follow_contact_links:
        for sub in _find_contact_links(url, body, limit=2):
            _, sub_body, _ = _fetch_html(sub, proxy_url=None, timeout_s=timeout_s)
            if sub_body:
                pages.append(sub_body)

    emails: list[str] = []
    wa_e164: list[str] = []
    wa_links: list[str] = []
    cities: list[str] = []
    pins: list[str] = []
    socials: dict[str, str] = {}

    for page in pages:
        info = extract_contacts_from_html(page)
        for em in info["emails"]:  # type: ignore[union-attr]
            if em not in emails:
                emails.append(em)
        for num in info["wa_e164"]:  # type: ignore[union-attr]
            if num not in wa_e164:
                wa_e164.append(num)
        for lnk in info["wa_native_links"]:  # type: ignore[union-attr]
            if lnk not in wa_links:
                wa_links.append(lnk)
        for c in info["cities"]:  # type: ignore[union-attr]
            if c not in cities:
                cities.append(c)
        for p in info["pin_codes"]:  # type: ignore[union-attr]
            if p not in pins:
                pins.append(p)
        for k, v in info["socials"].items():  # type: ignore[union-attr]
            socials.setdefault(k, v)

    # Verify emails and pick the highest-quality non-disposable address first.
    checks: list[EmailHygieneResult] = []
    valid_emails: list[str] = []
    for em in emails:
        chk = verify_email_hygiene(em, check_mx=check_mx, aftership_url=aftership_url)
        checks.append(chk)
        if chk.status in ("verified_smtp", "mx_valid", "syntax_ok"):
            valid_emails.append(chk.normalized)

    # Prefer personal/direct emails over role inboxes when both are valid.
    best_email: str | None = None
    for chk in sorted(checks, key=lambda c: c.score_bonus, reverse=True):
        if chk.status in ("verified_smtp", "mx_valid", "syntax_ok"):
            best_email = chk.normalized
            break

    best_wa = wa_e164[0] if wa_e164 else None
    if best_email and best_wa:
        tier = "DUAL_GOLD"
    elif best_email or best_wa:
        tier = "SINGLE_READY"
    else:
        tier = "HANDLE_ONLY"

    return SiteEnrichmentResult(
        url=url,
        status_code=status,
        proxy_used=proxy_used,
        pages_fetched=len(pages),
        emails=tuple(valid_emails),
        best_email=best_email,
        email_checks=tuple(checks),
        wa_e164=tuple(wa_e164),
        wa_native_links=tuple(wa_links),
        best_wa=best_wa,
        cities=tuple(cities),
        pin_codes=tuple(pins),
        socials=socials,
        contact_tier=tier,
        reason="ok" if tier != "HANDLE_ONLY" else "no_contact_found",
    )
