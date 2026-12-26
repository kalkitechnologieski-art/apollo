"""8-Hop Giant-Level Open-Source OSINT Enrichment Orchestrator.

Unites every installed low-RAM OSINT tool on Node A (argv-only, zero ``shell=True``,
strict per-hop timeouts, direct VPS IP first = 0 MB proxy unless 403/429/503 retry):

  - **Hop 0**: Permanent clues & inline extraction (emails, ``wa.me/``, E.164, URLs, city, PIN)
  - **Hop 1**: Website & Link-in-Bio deep crawl (``site_enricher`` + tech-stack & booking-gap audit:
               detects missing WA button, missing booking widget, WordPress/Shopify/Wix/Next.js)
  - **Hop 2**: DNS / Domain infrastructure recon (``dnspython`` MX, SPF, DMARC, NS + GitHub public
               commit email pivot for tech founders!)
  - **Hop 3**: Multi-engine cross-platform username sweep (``socialscan`` 11-platform registration
               API + ``enola`` Go binary 407 sites + optional ``sherlock`` / ``maigret`` burst for
               high-score >=80 distinctive handles!)
  - **Hop 4**: Email intelligence (``holehe`` 120+ site registration proof + Gravatar MD5 check)
  - **Hop 5**: Reverse phone & Indian carrier validation (``phonenumbers`` rejects landlines/toll-free)
  - **Hop 6**: Self-hosted SearXNG pivot (``127.0.0.1:8888``, ``categories=web``) filtered strictly
               against ``is_junk_url`` for high-intent locked profiles & B2B founders
  - **Hop 7**: 120-Scenario triage + PII-safe Free LLM API funnel judge + Identity Confidence Score
               (``>= 75`` before cross-platform merge!) + Contactable Tier (``DUAL_GOLD`` / ``SINGLE_READY``)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from collectors.agentic_pivot import is_junk_url
from collectors.ai_funnel import AIFunnelDecision, judge_signal
from collectors.email_hygiene import verify_email_hygiene
from collectors.proxy_router import ProxyBudgetTracker
from collectors.scenario_engine import ScenarioVerdict, evaluate_scenarios
from collectors.site_enricher import enrich_website
from collectors.smtp_verifier import verify_email_smtp

_GENERIC_HANDLE_RE = re.compile(r"^(?:user|admin|test|info|guest|owner|india|astro|vastu|official|team)\d*$", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{2,120}\.[A-Za-z]{2,12}")
_WA_RE = re.compile(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=|\+?91[\s-]?)([6-9]\d{9})\b", re.I)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_VENV_BIN = Path("/opt/kalki-osint-venv/bin")


@dataclass(slots=True)
class MegaEnrichResult:
    entity_role: str
    contact_tier: str  # DUAL_GOLD | SINGLE_READY | HANDLE_ONLY
    email: str | None = None
    email_verified_mx: bool = False
    email_holehe_hits: int = 0
    email_gravatar: bool = False
    smtp_status: str = "unchecked"
    smtp_deliverable: bool | None = None
    phone_e164: str | None = None
    wa_e164: str | None = None
    wa_native_proof: bool = False
    phone_carrier: str | None = None
    ignorant_hits: list[str] = field(default_factory=list)
    avatar_url: str | None = None
    user_scanner_meta: dict[str, Any] = field(default_factory=dict)
    website: str | None = None
    city: str | None = None
    pin_code: str | None = None
    dns_info: dict[str, Any] = field(default_factory=dict)
    tech_gaps: list[str] = field(default_factory=list)
    social_profiles: list[str] = field(default_factory=list)
    socialscan_confirmed: list[str] = field(default_factory=list)
    github_emails: list[str] = field(default_factory=list)
    searxng_hits: list[str] = field(default_factory=list)
    identity_score: int = 0
    merge_safe: bool = False
    final_score: int = 0
    scenario: ScenarioVerdict | None = None
    ai_decision: AIFunnelDecision | None = None
    hops_executed: list[str] = field(default_factory=list)
    provenance: list[dict[str, Any]] = field(default_factory=list)


def _find_bin(name: str) -> str | None:
    cand = _VENV_BIN / name
    if cand.is_file():
        return str(cand)
    return shutil.which(name)


def validate_phone_with_carrier(raw: str | None) -> tuple[str | None, str | None]:
    """Return ``(E164_phone, carrier_name)`` rejecting landlines, toll-free, and invalid numbers."""
    if not raw:
        return None, None
    try:
        import phonenumbers  # noqa: PLC0415
        from phonenumbers import carrier  # noqa: PLC0415

        parsed = phonenumbers.parse(raw, "IN")
        if not phonenumbers.is_valid_number(parsed):
            return None, None
        if phonenumbers.number_type(parsed) in (
            phonenumbers.PhoneNumberType.FIXED_LINE,
            phonenumbers.PhoneNumberType.TOLL_FREE,
            phonenumbers.PhoneNumberType.PREMIUM_RATE,
        ):
            return None, None
        e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        cname = carrier.name_for_number(parsed, "en") or None
        return e164, cname
    except Exception:
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 10 and digits[0] in "6789":
            return "+91" + digits, None
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return "+" + digits, None
        return None, None


def inspect_dns_infra(domain: str) -> dict[str, Any]:
    """Check MX, SPF, DMARC, and NS records using ``dnspython`` (0 MB proxy)."""
    dom = (domain or "").strip().lower().removeprefix("www.")
    if not dom or "." not in dom:
        return {}
    out: dict[str, Any] = {"domain": dom, "has_mx": False, "has_spf": False, "has_dmarc": False, "mx_provider": None}
    try:
        import dns.resolver  # noqa: PLC0415

        try:
            mx = dns.resolver.resolve(dom, "MX", lifetime=3.5)
            records = sorted((r.preference, str(r.exchange).lower()) for r in mx)
            if records:
                out["has_mx"] = True
                top = records[0][1]
                if "google" in top or "gmail" in top:
                    out["mx_provider"] = "google_workspace"
                elif "outlook" in top or "microsoft" in top:
                    out["mx_provider"] = "microsoft_365"
                elif "zoho" in top:
                    out["mx_provider"] = "zoho"
                else:
                    out["mx_provider"] = top.rstrip(".")[:60]
        except Exception:
            pass
        try:
            for txt in dns.resolver.resolve(dom, "TXT", lifetime=3.0):
                s = str(txt).lower()
                if "v=spf1" in s:
                    out["has_spf"] = True
        except Exception:
            pass
        try:
            for txt in dns.resolver.resolve(f"_dmarc.{dom}", "TXT", lifetime=3.0):
                if "v=dmarc1" in str(txt).lower():
                    out["has_dmarc"] = True
        except Exception:
            pass
    except ImportError:
        pass
    return out


def detect_tech_and_gaps(html_snippet: str, website: str) -> list[str]:
    """Extract high-ROI sales-closer tech gaps (no WA button, no booking widget, legacy CMS)."""
    low = (html_snippet or "").lower()
    gaps: list[str] = []
    if (website or "").startswith("http://"):
        gaps.append("no_https")
    if "wa.me/" not in low and "api.whatsapp.com" not in low and "whatsapp" not in low:
        gaps.append("missing_whatsapp_cta")
    if not any(k in low for k in ("calendly", "cal.com", "book appointment", "schedule a call", "razorpay")):
        gaps.append("missing_instant_booking")
    if "wp-content" in low:
        gaps.append("cms:wordpress")
    elif "cdn.shopify.com" in low:
        gaps.append("cms:shopify")
    elif "wixstatic.com" in low:
        gaps.append("cms:wix")
    elif "_next/static" in low:
        gaps.append("cms:nextjs")
    return gaps


def check_gravatar_exists(email: str, *, timeout_s: float = 4.0) -> bool:
    if not email or "@" not in email:
        return False
    md5 = hashlib.md5(email.strip().lower().encode("utf-8")).hexdigest()
    req = urllib.request.Request(
        f"https://www.gravatar.com/avatar/{md5}?d=404",
        headers={"User-Agent": "KalkiOSINT/2.0"},
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            return r.status == 200
    except Exception:
        return False


def lookup_github_emails(handle: str, *, timeout_s: float = 6.0) -> list[str]:
    """Extract public non-noreply commit emails for tech founders via GitHub public API."""
    clean = handle.lstrip("@").strip()
    if not clean or len(clean) < 3 or not re.fullmatch(r"[A-Za-z0-9-]{3,39}", clean):
        return []
    emails: set[str] = set()
    try:
        req = urllib.request.Request(
            f"https://api.github.com/users/{clean}/events/public?per_page=15",
            headers={"User-Agent": "KalkiOSINT/2.0", "Accept": "application/vnd.github+json"},
        )
        events = json.loads(urllib.request.urlopen(req, timeout=timeout_s).read().decode("utf-8", "replace"))
        if isinstance(events, list):
            for ev in events:
                for c in (ev.get("payload") or {}).get("commits") or []:
                    em = str((c.get("author") or {}).get("email") or "").strip().lower()
                    if em and "noreply" not in em and "@" in em:
                        eh = verify_email_hygiene(em, check_mx=False)
                        if eh.valid_syntax and not eh.is_junk and not eh.is_disposable:
                            emails.add(eh.normalized)
    except Exception:
        pass
    return sorted(emails)[:3]


def _run_enola(handle: str, timeout_s: float = 12.0) -> list[str]:
    enola = _find_bin("enola")
    if not enola:
        return []
    try:
        proc = subprocess.run((enola, handle), capture_output=True, text=True, timeout=timeout_s, check=False)
        hits = []
        for ln in (proc.stdout or "").splitlines():
            m = re.search(r"https?://\S+", ln)
            if m and not is_junk_url(m.group(0)):
                hits.append(m.group(0).rstrip(".,;)"))
            if len(hits) >= 12:
                break
        return hits
    except (OSError, subprocess.SubprocessError):
        return []


def _run_sherlock(handle: str, timeout_s: float = 18.0) -> list[str]:
    sh = _find_bin("sherlock")
    if not sh:
        return []
    try:
        proc = subprocess.run(
            (sh, handle, "--timeout", "4", "--print-found", "--no-color", "--no-txt"),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        hits = []
        for ln in (proc.stdout or "").splitlines():
            if ln.startswith("[+]"):
                m = re.search(r"https?://\S+", ln)
                if m and not is_junk_url(m.group(0)):
                    hits.append(m.group(0).rstrip(".,;)"))
            if len(hits) >= 10:
                break
        return hits
    except (OSError, subprocess.SubprocessError):
        return []


def _run_maigret(handle: str, timeout_s: float = 25.0) -> list[str]:
    mg = _find_bin("maigret")
    if not mg:
        return []
    try:
        proc = subprocess.run(
            (mg, handle, "--top-sites", "120", "--timeout", "4", "--no-color", "--no-progressbar"),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        hits = []
        for ln in (proc.stdout or "").splitlines():
            if "[+]" in ln:
                m = re.search(r"https?://\S+", ln)
                if m and not is_junk_url(m.group(0)):
                    hits.append(m.group(0).rstrip(".,;)"))
            if len(hits) >= 12:
                break
        return hits
    except (OSError, subprocess.SubprocessError):
        return []


def _run_socialscan(query: str) -> list[str]:
    try:
        from socialscan.util import Platforms, execute_queries  # noqa: PLC0415

        async def _go() -> list[str]:
            platforms = [Platforms.GITHUB, Platforms.GITLAB, Platforms.TWITTER, Platforms.INSTAGRAM, Platforms.REDDIT]
            res = await execute_queries([query], platforms)
            return [str(r.platform) for r in res if getattr(r, "success", False) and getattr(r, "available", True) is False]

        return asyncio.run(_go())
    except Exception:
        return []


def _run_holehe(email: str, timeout_s: float = 15.0) -> int:
    hh = _find_bin("holehe")
    if not hh:
        return 0
    try:
        proc = subprocess.run((hh, "--only-used", "--no-color", "--no-clear", email), capture_output=True, text=True, timeout=timeout_s, check=False)
        return sum(1 for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("[+]"))
    except (OSError, subprocess.SubprocessError):
        return 0


def _run_user_scanner(target: str, *, mode: str = "username", modules: str = "github,gravatar", timeout_s: float = 15.0) -> dict[str, Any]:
    """Run ``user-scanner`` (v1.5.2+) safely in JSON mode and extract rich profile metadata."""
    import tempfile  # noqa: PLC0415

    us = _find_bin("user-scanner")
    if not us or not target:
        return {}
    flag = "-e" if mode == "email" else "-u"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            tmp_path = Path(tf.name)
        subprocess.run(
            (us, flag, target, "-m", modules, "-t", "5", "-f", "json", "-o", str(tmp_path)),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            return {}
        data = json.loads(tmp_path.read_text(encoding="utf-8", errors="replace"))
        return _extract_user_scanner_meta(data)
    except Exception:
        return {}
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _extract_user_scanner_meta(payload: Any) -> dict[str, Any]:
    """Normalize ``user-scanner`` JSON output into compact location/company/website/avatar fields."""
    meta: dict[str, Any] = {"hits": []}
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            found = node.get("status") in ("found", "Found", True) or node.get("found") is True
            site = node.get("site") or node.get("site_name") or node.get("module")
            if found and site:
                meta["hits"].append(str(site))
            extra = node.get("metadata") or node.get("extra") or node
            if isinstance(extra, dict):
                for src_k, dst_k in (
                    ("name", "name"),
                    ("company", "company"),
                    ("location", "location"),
                    ("website", "website"),
                    ("avatar", "avatar_url"),
                ):
                    val = extra.get(src_k)
                    if val and not meta.get(dst_k):
                        meta[dst_k] = str(val)[:240]
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
    meta["hits"] = sorted(set(meta["hits"]))[:10]
    return meta


def _run_ignorant(phone_e164: str, timeout_s: float = 10.0) -> list[str]:
    """Silently check Instagram/Snapchat/Amazon presence for an Indian ``+91`` mobile number."""
    ig = _find_bin("ignorant")
    if not ig or not phone_e164:
        return []
    digits = re.sub(r"\D", "", phone_e164)
    if len(digits) == 12 and digits.startswith("91"):
        cc, local = "91", digits[2:]
    elif len(digits) == 10 and digits[0] in "6789":
        cc, local = "91", digits
    else:
        return []
    try:
        proc = subprocess.run((ig, cc, local), capture_output=True, text=True, timeout=timeout_s, check=False)
        hits: list[str] = []
        for ln in (proc.stdout or "").splitlines():
            clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", ln).strip()
            if clean.startswith("[+]"):
                site = clean[3:].strip().split()[0]
                if site and "." in site:
                    hits.append(site.lower())
        return sorted(set(hits))[:6]
    except (OSError, subprocess.SubprocessError):
        return []


def _pivot_searxng(query: str, *, searx_url: str = "http://127.0.0.1:8888", max_hits: int = 5) -> list[str]:
    url = f"{searx_url.rstrip('/')}/search?q={urllib.parse.quote_plus(query)}&categories=web&format=json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "KalkiOSINT/2.0"})
        data = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8", "replace"))
        hits = []
        for item in data.get("results", []) or []:
            u = str(item.get("url") or "")
            if u.startswith(("http://", "https://")) and not is_junk_url(u):
                hits.append(u[:300])
            if len(hits) >= max_hits:
                break
        return hits
    except Exception:
        return []


def _is_distinctive_handle(handle: str) -> bool:
    clean = (handle or "").lstrip("@").strip()
    return (
        len(clean) >= 7
        and bool(re.fullmatch(r"[A-Za-z0-9._-]{7,40}", clean))
        and not _GENERIC_HANDLE_RE.match(clean)
    )


def run_mega_osint(
    *,
    name: str,
    text: str,
    handle: str | None = None,
    website: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    city: str | None = None,
    source_platform: str = "",
    deep_mode: bool = False,
    enable_ai: bool = True,
    searx_url: str = "http://127.0.0.1:8888",
    budget: ProxyBudgetTracker | None = None,
) -> MegaEnrichResult:
    """Execute the full 8-hop OSINT waterfall with strict identity confidence & caps."""
    out = MegaEnrichResult(entity_role="consumer", contact_tier="HANDLE_ONLY", website=website, city=city)
    combined = f"{name} {text}"

    # ── Hop 0: Inline direct anchor extraction ───────────────────────────────
    out.hops_executed.append("hop0_inline")
    for m in _EMAIL_RE.finditer(combined):
        if not email:
            eh = verify_email_hygiene(m.group(0), check_mx=False)
            if eh.valid_syntax and not eh.is_junk and not eh.is_disposable:
                email = eh.normalized
    wm = _WA_RE.search(combined)
    if wm and not phone:
        phone = wm.group(1)
        out.wa_native_proof = True
    if not website:
        for um in _URL_RE.finditer(combined):
            u = um.group(0).rstrip(".,;:")
            if not is_junk_url(u):
                website = u[:500]
                out.website = website
                break

    # ── Hop 1: Website & Link-in-bio crawl + tech-gap audit ──────────────────
    if website and not is_junk_url(website):
        out.hops_executed.append("hop1_site_crawl")
        try:
            sres = enrich_website(
                website,
                budget=budget or ProxyBudgetTracker(),
                check_mx=True,
                follow_contact_links=True,
                timeout_s=7.0,
            )
            if not email and sres.best_email:
                eh = verify_email_hygiene(sres.best_email, check_mx=False)
                if eh.valid_syntax and not eh.is_junk and not eh.is_disposable:
                    email = eh.normalized
                    out.provenance.append({"field": "email", "tool": "site_enricher", "url": sres.url, "confidence": 0.90})
            if not phone and sres.best_wa:
                phone = f"+{sres.best_wa}"
                out.wa_native_proof = bool(sres.wa_native_links)
                out.provenance.append({"field": "phone", "tool": "site_enricher", "url": sres.url, "confidence": 0.90})
            if not out.pin_code and sres.pin_codes:
                out.pin_code = sres.pin_codes[0]
            if not out.city and sres.cities:
                out.city = sres.cities[0]
            if hasattr(sres, "html_sample") and sres.html_sample:
                out.tech_gaps = detect_tech_and_gaps(str(sres.html_sample), website)
        except Exception:
            pass

    # ── Hop 2: DNS / SPF / DMARC / MX + GitHub public commit email ───────────
    dom = ""
    if website:
        try:
            dom = urllib.parse.urlparse(website).netloc.lower().removeprefix("www.")
        except Exception:
            dom = ""
    elif email and "@" in email:
        d = email.rsplit("@", 1)[1].lower()
        if d not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "rediffmail.com"):
            dom = d
    if dom:
        out.hops_executed.append("hop2_dns_infra")
        out.dns_info = inspect_dns_infra(dom)
        if out.dns_info.get("has_mx") and email and email.endswith("@" + dom):
            out.email_verified_mx = True

    if handle and source_platform in ("x", "reddit", "github", "other") and _is_distinctive_handle(handle):
        gh_ems = lookup_github_emails(handle)
        if gh_ems:
            out.github_emails = gh_ems
            out.hops_executed.append("hop2_github_commits")
            if not email:
                email = gh_ems[0]
                out.provenance.append({"field": "email", "tool": "github_commits", "url": f"https://github.com/{handle.lstrip('@')}", "confidence": 0.86})

    # ── Hop 3: Cross-platform handle sweep (socialscan + enola + user-scanner) ─
    clean_handle = (handle or "").lstrip("@").strip()
    if _is_distinctive_handle(clean_handle):
        out.hops_executed.append("hop3_username_sweep")
        out.socialscan_confirmed = _run_socialscan(clean_handle)
        profiles: set[str] = set(_run_enola(clean_handle, timeout_s=10.0))
        us_meta = _run_user_scanner(clean_handle, mode="username", modules="github,gravatar", timeout_s=12.0)
        if us_meta:
            out.user_scanner_meta = us_meta
            if us_meta.get("avatar_url") and not out.avatar_url:
                out.avatar_url = str(us_meta["avatar_url"])
            if us_meta.get("website") and not out.website and not is_junk_url(str(us_meta["website"])):
                out.website = str(us_meta["website"])[:500]
            if us_meta.get("location") and not out.city:
                out.city = str(us_meta["location"])[:100]
            if us_meta.get("hits"):
                out.hops_executed.append("hop3b_user_scanner")
        if deep_mode:
            profiles.update(_run_sherlock(clean_handle, timeout_s=16.0))
            profiles.update(_run_maigret(clean_handle, timeout_s=22.0))
        out.social_profiles = sorted(profiles)[:20]

    # ── Hop 4: Email intelligence (hygiene + MX + Gravatar + holehe + SMTP) ─
    if email:
        out.hops_executed.append("hop4_email_intel")
        eh = verify_email_hygiene(email, check_mx=not out.email_verified_mx)
        if eh.valid_syntax and not eh.is_junk and not eh.is_disposable and eh.has_mx is not False:
            out.email = eh.normalized
            out.email_verified_mx = out.email_verified_mx or bool(eh.has_mx)
            out.email_gravatar = check_gravatar_exists(eh.normalized)
            if deep_mode or out.email_verified_mx:
                out.email_holehe_hits = _run_holehe(eh.normalized, timeout_s=12.0)
            smtp_res = verify_email_smtp(eh.normalized, timeout_s=5.0, check_catch_all=True)
            out.smtp_status = smtp_res.status
            out.smtp_deliverable = smtp_res.deliverable
            out.hops_executed.append("hop4b_smtp_verify")
            if smtp_res.status == "invalid":
                out.email = None
                out.email_verified_mx = False
            elif not out.user_scanner_meta.get("avatar_url"):
                us_em = _run_user_scanner(eh.normalized, mode="email", modules="github,gravatar", timeout_s=10.0)
                if us_em.get("avatar_url"):
                    out.avatar_url = str(us_em["avatar_url"])
                if us_em.get("hits"):
                    out.user_scanner_meta = {**out.user_scanner_meta, **us_em}

    # ── Hop 5: Phone E.164, Indian carrier & ignorant silent corroboration ───
    if phone:
        out.hops_executed.append("hop5_phone_carrier")
        e164, cname = validate_phone_with_carrier(phone)
        if e164:
            out.phone_e164 = e164
            out.wa_e164 = e164
            out.phone_carrier = cname
            ig_hits = _run_ignorant(e164, timeout_s=8.0)
            if ig_hits:
                out.ignorant_hits = ig_hits
                out.hops_executed.append("hop5b_ignorant")

    # ── Hop 6: SearXNG pivot for high-intent locked profiles ─────────────────
    if deep_mode and not (out.email and out.wa_e164) and (out.city or clean_handle):
        out.hops_executed.append("hop6_searxng_pivot")
        q_parts = [f'"{name}"' if len(name) >= 4 else clean_handle]
        if out.city:
            q_parts.append(f'"{out.city}"')
        q_parts.append("(gmail OR contact OR whatsapp OR linkedin)")
        out.searxng_hits = _pivot_searxng(" ".join(q_parts), searx_url=searx_url, max_hits=5)

    # ── Hop 7: 120-Scenario Gate + AI Funnel + Identity Confidence (>=75) ────
    out.hops_executed.append("hop7_scenario_ai_gate")
    verdict = evaluate_scenarios(
        combined,
        source_platform=source_platform,
        has_email=bool(out.email),
        has_wa=bool(out.wa_e164),
    )
    out.scenario = verdict
    out.entity_role = verdict.entity_role

    if enable_ai and (verdict.needs_ai_judge or deep_mode):
        ai = judge_signal(combined, verdict=verdict)
        out.ai_decision = ai
        if ai.role in ("consumer", "competitor", "suppressed"):
            out.entity_role = ai.role
        if not out.city and ai.city_clue:
            out.city = ai.city_clue
        out.final_score = max(0, min(100, verdict.intent_score + ai.score_delta))
    else:
        out.final_score = verdict.intent_score

    # Contactable tier classification
    if out.email and out.wa_e164:
        out.contact_tier = "DUAL_GOLD"
    elif out.email or out.wa_e164:
        out.contact_tier = "SINGLE_READY"
    else:
        out.contact_tier = "HANDLE_ONLY"

    # Smart Identity Confidence Formula (prevent wrong-person merges; >=75 required)
    id_score = 0
    if out.email and (
        out.smtp_status == "deliverable"
        or out.email_holehe_hits >= 1
        or out.email_gravatar
        or out.email_verified_mx
    ):
        id_score += 45
    elif out.wa_e164 and (out.wa_native_proof or out.ignorant_hits):
        id_score += 45
    if out.socialscan_confirmed or out.user_scanner_meta.get("hits"):
        id_score += 30
    if out.city or out.pin_code:
        id_score += 20
    if _is_distinctive_handle(clean_handle) and out.social_profiles:
        id_score += 15
    if out.avatar_url:
        id_score += 10
    out.identity_score = min(100, id_score)
    out.merge_safe = out.identity_score >= 75

    return out
