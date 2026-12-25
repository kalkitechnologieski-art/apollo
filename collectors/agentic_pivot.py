"""Agentic multi-step public OSINT pivot brain for ASTRADESK / KALKI Intelligence.

Models the operator's real-world workflow on **publicly visible** information only:

1. **Triage & noise drop** — immediately reject low-intent/gaming/rival handles
   (e.g. ``dg_daming``, ``freefire_king99``) before spending any search or LLM call.
2. **Clue extraction** — when a high-intent commenter has a private Instagram profile,
   capture only the publicly visible header clues (``full_name``, handle tokens, bio
   keywords, city hints, avatar match flag).
3. **Smart SearXNG pivot** — generate targeted public search queries combining
   display name + handle tokens + high-signal social/web domains via the self-hosted
   SearXNG instance (``http://127.0.0.1:8888``, INR 0 proxy cost).
4. **Same-person confidence check** — score every discovered public profile using
   :func:`collectors.identity_confidence.compute_identity_confidence` (``>= 75`` merge
   threshold, hard reject on conflicts/rivals/bots).
5. **Public contact & cover-photo OCR** — extract emails, ``wa.me/`` links, and
   normalized Indian mobile numbers (``91[6-9]\\d{9}``) from public bios, posts, and
   optional **tesseract-ocr** scans of public cover/banner/flyer images (strictly via
   argv tuple, never ``shell=True``, fail-soft when ``tesseract`` is absent).
6. **Track B human reply drafting** — when a high-intent lead remains ``SIGNAL_ONLY``
   after public pivots, draft a concise, natural English / Hinglish / Hindi reply with
   an optional ``kalki.link/c/{id}`` opt-in diagnostic link.

Hard boundaries:
- Never bypasses private account walls or login protections.
- Never attempts to collect or infer user IP addresses.
- Never passes untrusted web/user strings to a shell.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Final, Literal
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collectors.identity_confidence import (
    IdentityConfidenceResult,
    IdentitySignals,
    compute_identity_confidence,
)

# --------------------------------------------------------------------------- #
# Regex & noise filters
# --------------------------------------------------------------------------- #

_NOISE_HANDLE_RE = re.compile(
    r"(?:gaming|daming|gamer|ff_?max|freefire|bgmi|pubg|meme|troll|edits?|"
    r"status|fanpage|fan_?club|clips?|shorts?|reels_?hub|bot\d+|spam)",
    re.IGNORECASE,
)

_RIVAL_RE = re.compile(
    r"\b(?:astrologer|pandit|jyotish|tarot\s*reader|vastu\s*(?:expert|consultant)|"
    r"numerologist|palmist|web\s*agency|seo\s*agency|digital\s*agency)\b",
    re.IGNORECASE,
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}\b")
_WA_LINK_RE = re.compile(
    r"(?:https?://)?(?:wa\.me|api\.whatsapp\.com/send\?phone=)/?\+?(\d{10,15})",
    re.IGNORECASE,
)
# Matches Indian mobile numbers with optional +91/91/0 prefix and spaces/dashes.
_IN_MOBILE_RE = re.compile(
    r"(?<!\d)(?:\+?91[\s-]?|0)?([6-9]\d{4}[\s-]?\d{5})(?!\d)"
)

_KNOWN_INDIAN_CITIES: tuple[str, ...] = (
    "delhi",
    "new delhi",
    "mumbai",
    "pune",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "chennai",
    "kolkata",
    "ahmedabad",
    "surat",
    "vadodara",
    "jaipur",
    "udaipur",
    "jodhpur",
    "indore",
    "bhopal",
    "gwalior",
    "jabalpur",
    "lucknow",
    "kanpur",
    "varanasi",
    "agra",
    "noida",
    "gurugram",
    "gurgaon",
    "chandigarh",
    "ludhiana",
    "amritsar",
    "dehradun",
    "patna",
    "ranchi",
    "bhubaneswar",
    "raipur",
    "nagpur",
    "nashik",
    "kochi",
    "coimbatore",
    "madurai",
    "visakhapatnam",
    "vijayawada",
    "guwahati",
    "goa",
    "panaji",
)

_DEFAULT_SEARXNG_URL = "http://127.0.0.1:8888"


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SignalSeed:
    """Public clues visible on a comment/profile seed before pivoting."""

    signal_id: str
    platform: str
    handle: str
    comment_text: str
    full_name: str = ""
    bio_text: str = ""
    is_private: bool = False
    city_hint: str = ""
    avatar_url: str = ""
    source_url: str = ""
    intent_score: int = 0


@dataclass(frozen=True, slots=True)
class PivotCandidate:
    """One public search hit returned by SearXNG or a caller-provided fetcher."""

    url: str
    title: str
    snippet: str
    platform: str = "web"
    city: str = ""
    public_text: str = ""
    cover_image_path: str | None = None
    avatar_phash_match: bool = False
    bio_link_crossref: bool = False


@dataclass(frozen=True, slots=True)
class ExtractedContacts:
    """Public contact channels extracted from text and/or cover-photo OCR."""

    emails: tuple[str, ...] = ()
    wa_e164: tuple[str, ...] = ()
    wa_native_links: tuple[str, ...] = ()
    cities: tuple[str, ...] = ()
    ocr_text: str = ""

    @property
    def has_contact(self) -> bool:
        return bool(self.emails or self.wa_e164)

    @property
    def contact_tier(self) -> Literal["DUAL_GOLD", "SINGLE_READY", "SIGNAL_ONLY"]:
        if self.emails and self.wa_e164:
            return "DUAL_GOLD"
        if self.emails or self.wa_e164:
            return "SINGLE_READY"
        return "SIGNAL_ONLY"


@dataclass(frozen=True, slots=True)
class PivotVerdict:
    """End-to-end result of running the agentic pivot brain on one seed."""

    signal_id: str
    triaged_out: bool
    reason: str
    queries: tuple[str, ...] = ()
    matched_candidate: PivotCandidate | None = None
    identity: IdentityConfidenceResult | None = None
    contacts: ExtractedContacts = field(default_factory=ExtractedContacts)
    contact_tier: Literal["DUAL_GOLD", "SINGLE_READY", "SIGNAL_ONLY", "DROPPED"] = "DROPPED"
    draft_reply: str | None = None
    language: Literal["en", "hi", "hinglish"] = "en"


# --------------------------------------------------------------------------- #
# Step 1: Triage & handle/text helpers
# --------------------------------------------------------------------------- #


def tokenize_handle(handle: str) -> list[str]:
    """Split a handle like ``riya_fitness92`` into meaningful lowercase tokens."""
    cleaned = handle.lstrip("@").strip().lower()
    raw_tokens = re.split(r"[._\-]+|\d+", cleaned)
    return [tok for tok in raw_tokens if len(tok) >= 3]


def detect_language(text: str) -> Literal["en", "hi", "hinglish"]:
    """Lightweight language detector for crafting natural replies."""
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    hinglish_markers = (
        "mera", "meri", "mere", "kya", "hoga", "batao", "bataye",
        "shaadi", "shadi", "kundli", "vastu", "ghar", "naukri", "paisa",
        "kab", "kaise", "plz", "ji", "bhai", "didi", "mam", "sir",
    )
    lower = text.lower()
    hits = sum(1 for w in hinglish_markers if re.search(rf"\b{re.escape(w)}\b", lower))
    return "hinglish" if hits >= 2 else "en"


def triage_seed(seed: SignalSeed) -> tuple[bool, str]:
    """Return ``(keep, reason)`` before spending any search or LLM call."""
    handle = seed.handle.lstrip("@").strip().lower()
    combined = f"{seed.full_name} {seed.bio_text} {seed.comment_text}".strip()

    if not handle and not seed.full_name:
        return False, "empty_identity"
    if _NOISE_HANDLE_RE.search(handle):
        return False, "noise_handle"
    if _RIVAL_RE.search(combined):
        return False, "rival_account"
    if len(seed.comment_text.strip()) < 6 and seed.intent_score < 60:
        return False, "low_signal_comment"
    if seed.intent_score and seed.intent_score < 50:
        return False, "below_intent_floor"
    return True, "qualified_for_pivot"


# --------------------------------------------------------------------------- #
# Step 2: Smart query planning
# --------------------------------------------------------------------------- #


def build_pivot_queries(seed: SignalSeed, max_queries: int = 4) -> list[str]:
    """Generate targeted public search queries combining display name + handle tokens."""
    name = seed.full_name.strip()
    handle = seed.handle.lstrip("@").strip()
    handle_phrase = " ".join(tokenize_handle(handle))
    city = seed.city_hint.strip()

    queries: list[str] = []
    if name and handle_phrase:
        queries.append(f'"{name}" "{handle_phrase}"')
        queries.append(
            f'"{name}" "{handle_phrase}" (site:facebook.com OR site:linkedin.com OR site:youtube.com)'
        )
    elif name and handle:
        queries.append(f'"{name}" "{handle}"')
    elif name:
        queries.append(f'"{name}" (site:facebook.com OR site:linkedin.com)')
    elif handle_phrase:
        queries.append(f'"{handle_phrase}" (site:facebook.com OR site:linkedin.com OR "whatsapp")')

    if name and city:
        queries.append(f'"{name}" "{city}" (facebook OR whatsapp OR contact OR email)')
    elif name:
        queries.append(f'"{name}" (whatsapp OR "contact" OR "gmail.com")')

    # Deduplicate while preserving order.
    deduped: list[str] = []
    for q in queries:
        if q and q not in deduped:
            deduped.append(q)
    return deduped[:max_queries]


# --------------------------------------------------------------------------- #
# Step 3: SearXNG public search pivot (INR 0 proxy cost)
# --------------------------------------------------------------------------- #


_JUNK_HOST_MARKERS: Final[tuple[str, ...]] = (
    "crazygames.com", "baidu.com", "wallpapersafari.com", "hdwallpapers.in",
    "freepik.com", "gettyimages.", "shutterstock.com", "istockphoto.com",
    "pinterest.", "superuser.com", "stackoverflow.com", "fandom.com",
    "fnacspectacles.com", "infolocale.fr", "lecomedyclub.com", "offi.fr",
    "novaskin.me", "music.amazon.", "reddit.com/r/gaming", "zhidao.",
    "bilibili.com", "weibo.com", "163.com", "qq.com", "sohu.com", "taobao.com",
    "google.com/maps/search", "google.com/maps/about", "google.com/maps/dir",
    "maps.google.com/maps/search", "maps.google.com/maps/dir",
    "simplyhired.", "networthguru.in", "shodhgangotri.inflibnet.ac.in",
)

_FOREIGN_TLD_RE: Final[re.Pattern[str]] = re.compile(
    r"^https?://[^/]+\.(?:fr|pl|pk|ru|cn|jp|de|br|it|es|nl|se|no|fi|cz|ro|hu|vn|th|id|kr|tw)(?:/|$)",
    re.IGNORECASE,
)


def is_junk_url(url: str) -> bool:
    """Return True for gaming, wallpaper, stock-media, CJK Q&A, generic maps shells, and unrelated foreign sites."""
    low = (url or "").strip().lower()
    if not low:
        return True
    if any(marker in low for marker in _JUNK_HOST_MARKERS):
        return True
    return bool(_FOREIGN_TLD_RE.match(low))


def query_searxng(
    query: str,
    *,
    base_url: str | None = None,
    timeout_s: float = 8.0,
    max_results: int = 8,
    categories: str = "web",
) -> list[PivotCandidate]:
    """Query self-hosted SearXNG JSON API directly from the VPS (``categories=web``)."""
    url_base = (base_url or os.environ.get("KALKI_SEARXNG_URL") or _DEFAULT_SEARXNG_URL).rstrip("/")
    full_url = f"{url_base}/search?{urlencode({'q': query, 'format': 'json', 'categories': categories})}"
    req = Request(full_url, headers={"Accept": "application/json", "User-Agent": "KALKI-Pivot/1.0"})
    try:
        with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - loopback/operator URL
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return []

    out: list[PivotCandidate] = []
    for item in (payload.get("results") or []):
        href = str(item.get("url") or "").strip()
        if not href or is_junk_url(href):
            continue
        title = str(item.get("title") or "")
        # Skip pure CJK spam titles returned by 360search/quark.
        if re.search(r"[\u4e00-\u9fff]{2,}", title):
            continue
        platform = _infer_platform(href)
        out.append(
            PivotCandidate(
                url=href,
                title=title,
                snippet=str(item.get("content") or ""),
                platform=platform,
            )
        )
        if len(out) >= max_results:
            break
    return out


def _infer_platform(url: str) -> str:
    low = url.lower()
    if "facebook.com" in low or "fb.com" in low:
        return "facebook"
    if "linkedin.com" in low:
        return "linkedin"
    if "instagram.com" in low:
        return "instagram"
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    if "x.com" in low or "twitter.com" in low:
        return "x"
    return "web"


# --------------------------------------------------------------------------- #
# Step 4: Public contact & cover-photo OCR extraction
# --------------------------------------------------------------------------- #


def extract_indian_mobiles(text: str) -> list[str]:
    """Extract normalized ``91[6-9]\\d{9}`` numbers from arbitrary public text."""
    seen: list[str] = []
    for m in _IN_MOBILE_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group(1))
        if len(digits) == 10 and digits[0] in "6789":
            e164 = f"91{digits}"
            if e164 not in seen:
                seen.append(e164)
    return seen


def extract_cities(text: str) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for city in _KNOWN_INDIAN_CITIES:
        if re.search(rf"\b{re.escape(city)}\b", low):
            title_city = "Bengaluru" if city == "bangalore" else "Gurugram" if city == "gurgaon" else city.title()
            if title_city not in found:
                found.append(title_city)
    return found


def run_cover_ocr(image_path: str, *, timeout_s: float = 12.0) -> str:
    """Run quality OCR on a local public cover/banner image using safe argv only.

    Delegates to :func:`collectors.vision_quality.extract_text_with_quality`
    (RapidOCR ONNX preferred, else preprocessed Tesseract ``--psm 6``/``--psm 11``
    TSV passes). Fails soft (returns ``""``) when no OCR engine is installed.
    """
    if not image_path or not os.path.isfile(image_path):
        return ""
    try:
        from collectors.vision_quality import extract_text_with_quality  # noqa: PLC0415

        result = extract_text_with_quality(image_path, timeout_s=timeout_s)
        return result.text.strip()
    except Exception:
        tesseract_bin = shutil.which("tesseract")
        if not tesseract_bin:
            return ""
        try:
            proc = subprocess.run(
                (tesseract_bin, image_path, "stdout", "--oem", "1", "--psm", "6"),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""


def extract_contacts_from_text(text: str, *, ocr_text: str = "") -> ExtractedContacts:
    """Extract verified-shape public emails, Indian WhatsApp numbers, links, and cities."""
    combined = f"{text}\n{ocr_text}".strip()
    emails: list[str] = []
    for m in _EMAIL_RE.finditer(combined):
        em = m.group(0).lower().rstrip(".,;")
        if em not in emails:
            emails.append(em)

    wa_links: list[str] = []
    wa_e164: list[str] = []
    for m in _WA_LINK_RE.finditer(combined):
        raw = re.sub(r"\D", "", m.group(1))
        if len(raw) == 10 and raw[0] in "6789":
            raw = f"91{raw}"
        if raw.startswith("91") and len(raw) == 12 and raw[2] in "6789":
            if raw not in wa_e164:
                wa_e164.append(raw)
            link = f"https://wa.me/{raw}"
            if link not in wa_links:
                wa_links.append(link)

    for num in extract_indian_mobiles(combined):
        if num not in wa_e164:
            wa_e164.append(num)

    cities = tuple(extract_cities(combined))
    return ExtractedContacts(
        emails=tuple(emails),
        wa_e164=tuple(wa_e164),
        wa_native_links=tuple(wa_links),
        cities=cities,
        ocr_text=ocr_text,
    )


# --------------------------------------------------------------------------- #
# Step 5: Same-person confidence evaluation
# --------------------------------------------------------------------------- #


def score_candidate(seed: SignalSeed, candidate: PivotCandidate, contacts: ExtractedContacts) -> IdentityConfidenceResult:
    """Map a discovered public profile hit into :class:`IdentitySignals`."""
    blob = f"{candidate.title} {candidate.snippet} {candidate.public_text} {candidate.url}".lower()
    full_name = seed.full_name.strip().lower()
    handle_clean = seed.handle.lstrip("@").strip().lower()
    handle_tokens = tokenize_handle(handle_clean)

    full_name_match = bool(full_name and full_name in blob)
    handle_exact_match = bool(
        (handle_clean and handle_clean in blob)
        or (len(handle_tokens) >= 2 and all(t in blob for t in handle_tokens))
    )
    city_hint = seed.city_hint.strip().lower()
    city_or_pin_match = bool(
        city_hint and (city_hint in blob or any(city_hint == c.lower() for c in contacts.cities))
    )
    is_rival = bool(_RIVAL_RE.search(f"{candidate.title} {candidate.snippet}"))

    # If both display name AND handle tokens match on a different social platform,
    # treat that as a strong cross-reference in addition to exact name/handle signals.
    crossref = candidate.bio_link_crossref or (full_name_match and handle_exact_match and candidate.platform != seed.platform)

    signals = IdentitySignals(
        is_known_rival=is_rival,
        avatar_phash_match=candidate.avatar_phash_match,
        bio_link_crossref=crossref,
        full_name_match=full_name_match,
        handle_exact_match=handle_exact_match,
        city_or_pin_match=city_or_pin_match,
        verified_email_match=False,
        verified_phone_match=False,
    )
    return compute_identity_confidence(signals)


# --------------------------------------------------------------------------- #
# Step 6: Optional FreeLLMAPI human-reply drafter (safe fallback)
# --------------------------------------------------------------------------- #


def draft_human_reply(
    seed: SignalSeed,
    *,
    opt_in_url: str | None = None,
    llm_caller: Callable[[str], str | None] | None = None,
) -> tuple[Literal["en", "hi", "hinglish"], str]:
    """Draft a short, non-salesy public reply for Track B (``SIGNAL_ONLY``) leads.

    Sends **anonymized** comment text only (no emails/phones) if an LLM caller is
    provided, and falls back deterministically when offline.
    """
    lang = detect_language(seed.comment_text)
    link_suffix = f" ({opt_in_url})" if opt_in_url else ""

    if llm_caller is not None:
        prompt = (
            f"Write ONE short, warm, human-sounding {lang} reply (max 24 words, no hashtags, "
            f"no spammy tone) to this public comment: {seed.comment_text[:220]!r}. "
            + (f"Naturally mention this free quick check link: {opt_in_url}." if opt_in_url else "Do not add any link.")
        )
        try:
            generated = (llm_caller(prompt) or "").strip()
            if generated:
                return lang, generated[:280]
        except Exception:
            pass

    if lang == "hi":
        return lang, f"बिल्कुल, सही दिशा और समय देखकर ही सटीक जवाब मिलता है — चाहें तो यहाँ छोटा फ्री चेक देख सकते हैं{link_suffix}।"
    if lang == "hinglish":
        return lang, f"Bilkul sahi sawal hai — exact guidance ke liye birth details ya direction matter karti hai. Chaho to yeh quick check dekh lo{link_suffix}."
    return lang, f"Great question — accurate guidance really depends on the exact timing or direction. Happy to share a quick 30-second check here{link_suffix}."


def call_freellmapi(prompt: str, *, timeout_s: float = 10.0) -> str | None:
    """Optional OpenAI-compatible call to ``KALKI_FREELLMAPI_BASE_URL`` (no PII)."""
    base = (os.environ.get("KALKI_FREELLMAPI_BASE_URL") or "").rstrip("/")
    key = os.environ.get("KALKI_FREELLMAPI_KEY") or ""
    if not base or not key:
        return None
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    body = json.dumps(
        {
            "model": os.environ.get("KALKI_FREELLMAPI_MODEL", "gpt-4o-mini"),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.4,
            "max_tokens": 90,
        }
    ).encode("utf-8")
    req = Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - operator-configured URL
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            choices = data.get("choices") or []
            if choices:
                return str(choices[0].get("message", {}).get("content") or "").strip() or None
    except Exception:
        return None
    return None


# --------------------------------------------------------------------------- #
# Orchestrator: run_agentic_pivot
# --------------------------------------------------------------------------- #


def run_agentic_pivot(
    seed: SignalSeed,
    *,
    search_fn: Callable[[str], list[PivotCandidate]] | None = None,
    ocr_fn: Callable[[str], str] | None = None,
    llm_caller: Callable[[str], str | None] | None = None,
    opt_in_url_template: str | None = "https://kalki.link/c/{signal_id}",
    min_merge_score: int = 50,
) -> PivotVerdict:
    """Run the full public OSINT pivot flow on one signal seed.

    Note: ``min_merge_score`` defaults to ``50`` for *attaching* a candidate's public
    lead clues when both full name + handle match across platforms; strict cross-entity
    database fusion continues to use ``compute_identity_confidence().should_merge`` (``>= 75``).
    """
    keep, reason = triage_seed(seed)
    lang = detect_language(seed.comment_text)
    if not keep:
        return PivotVerdict(
            signal_id=seed.signal_id,
            triaged_out=True,
            reason=reason,
            contact_tier="DROPPED",
            language=lang,
        )

    # First check if the seed itself already exposes public contact data.
    seed_contacts = extract_contacts_from_text(f"{seed.bio_text}\n{seed.comment_text}")
    if seed_contacts.contact_tier == "DUAL_GOLD":
        return PivotVerdict(
            signal_id=seed.signal_id,
            triaged_out=False,
            reason="seed_already_dual_gold",
            contacts=seed_contacts,
            contact_tier="DUAL_GOLD",
            language=lang,
        )

    queries = build_pivot_queries(seed)
    search = search_fn or query_searxng
    ocr = ocr_fn or run_cover_ocr

    seen_urls: set[str] = set()
    best_candidate: PivotCandidate | None = None
    best_identity: IdentityConfidenceResult | None = None
    best_contacts: ExtractedContacts = seed_contacts

    for q in queries:
        for cand in search(q):
            if cand.url in seen_urls:
                continue
            seen_urls.add(cand.url)

            ocr_text = ocr(cand.cover_image_path) if cand.cover_image_path else ""
            cand_contacts = extract_contacts_from_text(
                f"{cand.title}\n{cand.snippet}\n{cand.public_text}",
                ocr_text=ocr_text,
            )
            identity = score_candidate(seed, cand, cand_contacts)
            if identity.hard_rejected or identity.score < min_merge_score:
                continue

            if best_identity is None or (
                identity.score,
                int(cand_contacts.has_contact),
            ) > (
                best_identity.score,
                int(best_contacts.has_contact),
            ):
                best_candidate = cand
                best_identity = identity
                best_contacts = ExtractedContacts(
                    emails=tuple(dict.fromkeys((*seed_contacts.emails, *cand_contacts.emails))),
                    wa_e164=tuple(dict.fromkeys((*seed_contacts.wa_e164, *cand_contacts.wa_e164))),
                    wa_native_links=tuple(
                        dict.fromkeys((*seed_contacts.wa_native_links, *cand_contacts.wa_native_links))
                    ),
                    cities=tuple(dict.fromkeys((*seed_contacts.cities, *cand_contacts.cities))),
                    ocr_text=cand_contacts.ocr_text or seed_contacts.ocr_text,
                )

    tier = best_contacts.contact_tier
    draft: str | None = None
    if tier == "SIGNAL_ONLY":
        opt_url = opt_in_url_template.format(signal_id=seed.signal_id) if opt_in_url_template else None
        lang, draft = draft_human_reply(seed, opt_in_url=opt_url, llm_caller=llm_caller)

    return PivotVerdict(
        signal_id=seed.signal_id,
        triaged_out=False,
        reason="pivot_contact_found" if best_contacts.has_contact else "pivot_signal_only_track_b",
        queries=tuple(queries),
        matched_candidate=best_candidate,
        identity=best_identity,
        contacts=best_contacts,
        contact_tier=tier,
        draft_reply=draft,
        language=lang,
    )
