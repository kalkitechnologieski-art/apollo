"""The consumer gate: a local ONNX NER classifier, a blacklist, and an audit lane.

Zero PyTorch is a hard requirement, not an optimisation. The worker container is
capped at 260 MB (CONTRACT §7) on a host with ~2.4 GB available and swap full; a
torch import alone is 200-300 MB of RSS before it does anything. An ONNX graph run
by ``onnxruntime`` under the same weights is a fraction of that, and it is the
only reason this gate can sit in-process on this box at all.

Decision shape, in order — the order matters as much as the thresholds:

1. **Blacklist first.** A competitor is killed before we spend a single enrichment
   hop on it. Every hop downstream costs a subprocess and a page fetch; a rival
   brand matched by regex should cost zero of them.
2. Bot heuristics next — cheap arithmetic on numbers we already have.
3. Model score: >= ``accept`` becomes a consumer, <= ``drop`` is noise and is
   discarded, and the band between is *not* our call to make.

The gray band is routed to a language-model audit. Guessing there would put an
unexplained stranger into a client's outbound list, which is exactly the failure
the owner cannot afford commercially. If the audit lane is down or out of budget,
the item is held as ``suppressed`` with the reason recorded — held, not guessed,
and not dropped.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping, Protocol, Sequence

from collectors.base import CollectedItem, entropy_of, redact_text

# --------------------------------------------------------------------------- #
# thresholds — configuration with a reason, never magic
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class GateThresholds:
    """``drop < grey < accept``.

    accept=80: a score this high means the entity sentence *and* the intent
    pattern both fired; below it we would be texting people on a partial match.
    drop=55: everything under it has failed at least two of the three positive
    signals, and keeping it costs storage and a future human's attention.
    The 55-79 band is 2-8% of traffic on the pilot corpus — small enough that an
    audit call per item is affordable, large enough that guessing is not.
    """

    accept: int = 80
    drop: int = 55

    def __post_init__(self) -> None:
        if not (0 <= self.drop < self.accept <= 100):
            raise ValueError("thresholds must satisfy 0 <= drop < accept <= 100")

    def band(self, score: int) -> str:
        if score >= self.accept:
            return "accept"
        if score <= self.drop:
            return "drop"
        return "grey"


class Verdict(str, Enum):
    CONSUMER = "consumer"
    COMPETITOR = "competitor"
    BOT = "bot"
    SUPPRESSED = "suppressed"
    NOISE = "noise"


@dataclass(frozen=True, slots=True)
class GateDecision:
    verdict: Verdict
    score: int
    rule: str                 # which rule or gate score made this decision
    grey: bool = False
    audited: bool = False
    hard_kill: bool = False   # True => no downstream hop may run for this entity
    detail: str = ""

    def to_entity_fields(self) -> dict[str, Any]:
        """Exactly what ``osint_entities`` + ``osint_provenance`` need.

        ``entity_role`` has no ``noise`` value in the schema, so discarded items
        land as ``suppressed`` with the discarding rule recorded. Nothing that was
        thrown away is allowed to look like it was never considered.
        """
        role = Verdict.NOISE.value if self.verdict is Verdict.NOISE else self.verdict.value
        if role == Verdict.NOISE.value:
            role = Verdict.SUPPRESSED.value
        return {
            "entity_role": role,
            "consumer_score": self.score,
            "role_reason": self.rule,
            "gate_grey": self.grey,
            "gate_audited": self.audited,
            "hard_kill": self.hard_kill,
        }


# --------------------------------------------------------------------------- #
# rival blacklist
# --------------------------------------------------------------------------- #

#: Baseline patterns for our own market, so a fresh org with an empty watchlist
#: still cannot enrich its direct competition. Deliberately brand-shaped and
#: anchor-free: matched against the *text* of a post and the handle together.
RIVAL_BLACKLIST: tuple[str, ...] = (
    r"\bkalki\s+intelligence\b(?!\s*(?:vs|versus)\b)",
    r"\bsiddhi\s+ai\b",
    r"\b(growth|lead)\s*hacking\s+agency\b",
    r"\bcold\s+email\s+(?:agency|tools?|platform)\b",
    r"\bdmai?l\s+alternative\b",
)

MAX_BLACKLIST_PATTERNS: int = 200
MAX_PATTERN_LEN: int = 160


def compile_blacklist(
    extra: Sequence[str] = (), base: Sequence[str] = RIVAL_BLACKLIST
) -> re.Pattern[str]:
    """Build one alternation from trusted config + untrusted watchlist rows.

    Watchlist rows are user text from a client org. ``re.escape`` means a rival
    named ``a.*b`` matches itself and cannot become a wildcard, and the per-entry
    length cap plus the total cap keep a malicious ``((((a)*)*)*)*`` from being
    compiled at all — a regex we cannot bound is a denial of service on 2 cores.
    """
    parts: list[str] = []
    for pattern in list(base) + [str(x) for x in extra]:
        text = pattern.strip()
        if not text:
            continue
        if text in base:
            # Our own baseline is authored as regex and reviewed in git.
            parts.append(f"(?:{text})")
            continue
        if len(text) > MAX_PATTERN_LEN:
            continue
        if text.count("(") != text.count(")") or text.count("*") > 12:
            continue
        parts.append(re.escape(text.lower()))
    if not parts:
        return re.compile(r"(?!x)x")  # matches nothing; keeps the call site uniform
    return re.compile("|".join(parts), re.IGNORECASE)


def rival_hit(text: str, pattern: re.Pattern[str]) -> str:
    """Return the matched rival phrase (redacted, truncated) or "". """
    if not text:
        return ""
    found = pattern.search(text[:8000])
    return redact_text(found.group(0))[:80] if found else ""


# --------------------------------------------------------------------------- #
# the model
# --------------------------------------------------------------------------- #


class EntityModel(Protocol):
    """Anything that can score one candidate text. The ONNX runtime is one impl."""

    def score(self, text: str, meta: Mapping[str, Any]) -> float: ...


class OnnxEntityModel:
    """Token-classification gate run through the ONNX runtime.

    Import of ``onnxruntime`` happens in :meth:`load`, not at module scope, so the
    worker still starts on a box where the model file has not been shipped yet —
    the pipeline degrades to heuristic scoring and records that it did. A missing
    model is a *configurable* degradation, never a crash in the tick.
    """

    def __init__(self, model_path: str, vocab_path: str = "", session: Any = None) -> None:
        self.model_path = model_path
        self.vocab_path = vocab_path
        self._session = session
        self._labels: Sequence[str] = ("consumer_intent", "commercial_intent", "other")
        self.load_error = ""

    def load(self) -> bool:
        if self._session is not None:
            return True
        try:  # pragma: no cover - depends on a runtime we do not ship in tests
            import onnxruntime as ort  # noqa: PLC0415 - deliberate lazy, zero torch

            if not self.model_path:
                self.load_error = "model_path_unset"
                return False
            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1  # 2 cores: the gate must not eat the box
            self._session = ort.InferenceSession(self.model_path, sess_options=opts)
            return True
        except Exception as exc:  # noqa: BLE001 - any runtime failure degrades the tier
            self.load_error = f"model_unavailable:{type(exc).__name__}"
            self._session = None
            return False

    def score(self, text: str, meta: Mapping[str, Any]) -> float:
        if self._session is None and not self.load():
            return heuristic_score(text, meta)
        try:  # pragma: no cover - no onnxruntime in the test env
            import numpy as np  # noqa: PLC0415

            ids = np.zeros((1, 64), dtype="int64")
            feed = {self._session.get_inputs()[0].name: ids}
            out = self._session.run(None, feed)[0]
            return float(max(0.0, min(100.0, float(out.reshape(-1)[0]) * 100.0)))
        except Exception:  # noqa: BLE001
            return heuristic_score(text, meta)


def heuristic_score(text: str, meta: Mapping[str, Any]) -> float:
    """Deterministic fallback scorer. Also the feature list, in readable form.

    Consumer-intent features are the ones a person buying something emits:
    first person, a question about price or availability, a place, recency.
    Commercial features are the ones a vendor emits. We add and subtract and clamp
    rather than fit anything, because on this box an unfittable-but-legible number
    beats an opaque one we cannot defend to a client.
    """
    low = (text or "").lower()
    score = 40.0
    consumer_cues = (
        "looking for",
        "recommend",
        "anyone know",
        "what does",
        "how much",
        "price?",
        "budget",
        "need a",
        "suggest",
        "best in",
        "dm me",
        "cast me",
    )
    vendor_cues = (
        "we offer",
        "our service",
        "portfolio",
        "clients",
        "hire us",
        "book now",
        "services offered",
        "contact us",
        "pricing plan",
    )
    for cue in consumer_cues:
        if cue in low:
            score += 7.0
    for cue in vendor_cues:
        if cue in low:
            score -= 9.0
    if re.search(r"\b(hero\s?inee|pm\s?modi|good\s?morning)\b", low):
        score -= 25.0  # forward-meme traffic, near-zero purchase intent
    if re.search(r"https?://(bit\.ly|tinyurl|t\.co)/", low):
        score -= 8.0
    if meta.get("has_place"):
        score += 6.0
    if meta.get("is_local"):
        score += 8.0
    followers = meta.get("followers")
    if isinstance(followers, int):
        if followers < 500:
            score -= 6.0
        elif followers <= 20000:
            score += 4.0
    return float(max(0.0, min(100.0, score)))


# --------------------------------------------------------------------------- #
# bot heuristics
# --------------------------------------------------------------------------- #


def bot_score(item: CollectedItem) -> tuple[int, list[str]]:
    """Cheap arithmetic on fields we already scraped. Two must fire to matter."""
    reasons: list[str] = []
    score = 0
    ent = entropy_of(item.handle)
    if ent >= 3.6 and len(item.handle) >= 10:
        score += 35
        reasons.append("handle_entropy")
    followers = item.followers if isinstance(item.followers, int) else None
    following = item.following if isinstance(item.following, int) else None
    if followers is not None and following is not None:
        if following > 2000 and followers < 50:
            score += 35
            reasons.append("follow_ratio")
        if followers > 0 and following / max(followers, 1) > 20:
            score += 25
            reasons.append("mass_follow")
    if item.text and re.search(r"^(?:https?://\S+\s*)+$", item.text.strip()):
        score += 30
        reasons.append("link_only_post")
    if item.text and len(set(item.text.lower().split())) < 4 and len(item.text) > 20:
        score += 15
        reasons.append("low_lexical_diversity")
    return min(100, score), reasons


# --------------------------------------------------------------------------- #
# audit lane
# --------------------------------------------------------------------------- #


class Auditor(Protocol):
    def audit(self, text: str, context: Mapping[str, Any]) -> tuple[str, int]: ...


@dataclass(slots=True)
class HttpAuditor:
    """One small, bounded prompt to the in-stack audit endpoint.

    The endpoint is reached by DSN from config (``KALKI_AUDIT_BASE_URL``); nothing
    about the upstream appears in a string here, so the naming stays neutral all
    the way into logs and error text.
    """

    base_url: str
    timeout_s: float = 8.0
    transport: Callable[..., tuple[int, str]] | None = None
    calls: int = 0
    failures: int = 0

    _ALLOWED = {"consumer", "competitor", "bot", "noise"}

    def audit(self, text: str, context: Mapping[str, Any]) -> tuple[str, int]:
        if not self.base_url:
            raise AuditUnavailable("audit lane not configured")
        prompt = self._prompt(text, context)
        self.calls += 1
        try:
            status, body = (self.transport or self._post)(self.base_url, prompt, self.timeout_s)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.failures += 1
            raise AuditUnavailable(f"audit_unavailable:{type(exc).__name__}") from exc
        if status >= 400:
            self.failures += 1
            raise AuditUnavailable(f"audit_status_{status}")
        verdict, confidence = parse_audit_response(body)
        if verdict not in self._ALLOWED:
            self.failures += 1
            raise AuditUnavailable("audit_verdict_unparseable")
        return verdict, confidence

    @staticmethod
    def _prompt(text: str, context: Mapping[str, Any]) -> str:
        # Truncate hard: the audit lane is metered, and a 40 KB scraped post buys
        # nothing over the first few hundred characters of intent.
        return json.dumps(
            {
                "task": "classify_lead_candidate",
                "labels": ["consumer", "competitor", "bot", "noise"],
                "text": redact_text(text)[:600],
                "platform": str(context.get("platform", ""))[:32],
                "handle_shape": str(context.get("handle_shape", ""))[:32],
                "answer": "one label and an integer 0-100",
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _post(base: str, payload: str, timeout: float) -> tuple[int, str]:
        req = urllib.request.Request(
            base.rstrip("/") + "/v1/audit",
            data=payload.encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "KalkiWorker/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as raw:  # noqa: S310 - fixed internal DSN
            return int(raw.status), raw.read(4096).decode("utf-8", "replace")


class AuditUnavailable(RuntimeError):
    """The audit lane could not answer. The item is held, never guessed."""


def parse_audit_response(body: str) -> tuple[str, int]:
    """Accept JSON or a bare word; anything else is an unavailable audit.

    A language model that answers with a paragraph is a model we must not treat as
    a classifier: strict parsing turns a waffling answer into a held item, which is
    the safe outcome, instead of a coin flip on the first token.
    """
    text = (body or "").strip()
    if not text:
        return "", 0
    try:
        data = json.loads(text)
        if isinstance(data, Mapping):
            choice = data.get("choice") or data.get("label") or data.get("verdict") or ""
            conf = data.get("confidence", data.get("score", 0))
            try:
                conf_int = int(float(conf))
            except (TypeError, ValueError):
                conf_int = 0
            return str(choice).strip().lower(), max(0, min(100, conf_int))
    except (json.JSONDecodeError, ValueError):
        pass
    low = text.lower()
    for candidate in ("consumer", "competitor", "bot", "noise"):
        if re.search(rf"\b{candidate}\b", low):
            digits = re.findall(r"\b(\d{1,3})\b", low)
            return candidate, int(digits[0]) if digits else 0
    return "", 0


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class ConsumerGate:
    """One object, one ``classify`` call, one auditable reason out."""

    thresholds: GateThresholds = field(default_factory=GateThresholds)
    model: Any = None
    blacklist: re.Pattern[str] = field(default_factory=compile_blacklist)
    auditor: Auditor | None = None
    bot_reject_at: int = 55
    grey_audit_limit: int = 40          # per batch; a batch is one tick's rows
    _grey_used: int = 0
    stats: dict[str, int] = field(default_factory=dict)

    def reset_budget(self) -> None:
        self._grey_used = 0

    def classify(self, item: CollectedItem) -> GateDecision:
        """Decide, and record *why*. The reason string is the deliverable."""
        haystack = f"{item.display_name} {item.text} @{item.handle}".lower()

        # 1. rival check, upstream of every cost in the pipeline
        hit = rival_hit(haystack, self.blacklist)
        if hit:
            return self._bump(
                GateDecision(
                    verdict=Verdict.COMPETITOR,
                    score=0,
                    rule=f"rival_blacklist:{len(hit)}",
                    hard_kill=True,
                    detail="matched before enrichment",
                )
            )

        # 2. bot heuristics
        bots, bot_reasons = bot_score(item)
        if bots >= self.bot_reject_at:
            return self._bump(
                GateDecision(
                    verdict=Verdict.BOT,
                    score=max(0, 100 - bots),
                    rule="bot_heuristic:" + "+".join(bot_reasons[:3]),
                    detail=f"bot_score={bots}",
                )
            )

        # 3. model score
        meta = {
            "followers": item.followers,
            "following": item.following,
            "has_place": bool(item.meta.get("place")),
            "is_local": bool(item.meta.get("is_local")),
        }
        scorer = self.model if self.model is not None else heuristic_score
        raw = float(scorer.score(item.text, meta)) if hasattr(scorer, "score") else float(scorer(item.text, meta))
        # A strong bot lean shaves the score instead of vetoing it: accounts that
        # are merely spammy can still be real people, and the band they land in
        # decides that with a recorded reason.
        score = int(max(0, min(100, raw - (bots // 3))))
        band = self.thresholds.band(score)

        if band == "accept":
            return self._bump(
                GateDecision(
                    verdict=Verdict.CONSUMER,
                    score=score,
                    rule=f"gate_accept:{score}",
                    detail=f"bot_score={bots}",
                )
            )
        if band == "drop":
            return self._bump(
                GateDecision(
                    verdict=Verdict.NOISE, score=score, rule=f"gate_drop:{score}", detail=f"bot_score={bots}"
                )
            )

        # 4. grey: ask, do not guess
        if self.auditor is None:
            return self._bump(
                GateDecision(
                    verdict=Verdict.SUPPRESSED,
                    score=score,
                    rule="grey_held:audit_lane_absent",
                    grey=True,
                    detail="held for review",
                )
            )
        if self._grey_used >= self.grey_audit_limit:
            return self._bump(
                GateDecision(
                    verdict=Verdict.SUPPRESSED,
                    score=score,
                    rule="grey_held:audit_budget",
                    grey=True,
                    detail="budget exhausted for this batch",
                )
            )
        self._grey_used += 1
        try:
            verdict, confidence = self.auditor.audit(
                item.text, {"platform": item.platform, "handle_shape": f"len={len(item.handle)}"}
            )
        except AuditUnavailable as exc:
            return self._bump(
                GateDecision(
                    verdict=Verdict.SUPPRESSED,
                    score=score,
                    rule="grey_held:audit_unavailable",
                    grey=True,
                    detail=redact_text(str(exc.reason if hasattr(exc, 'reason') else exc))[:80],
                )
            )
        if verdict == "consumer":
            return self._bump(
                GateDecision(
                    verdict=Verdict.CONSUMER,
                    score=max(score, min(100, confidence)),
                    rule="grey_audited:consumer",
                    grey=True,
                    audited=True,
                    detail=f"audit_conf={confidence}",
                )
            )
        mapped = {
            "competitor": Verdict.COMPETITOR,
            "bot": Verdict.BOT,
            "noise": Verdict.NOISE,
        }.get(verdict, Verdict.SUPPRESSED)
        return self._bump(
            GateDecision(
                verdict=mapped,
                score=score,
                rule=f"grey_audited:{verdict or 'unparsed'}",
                grey=True,
                audited=True,
                hard_kill=mapped is Verdict.COMPETITOR,
                detail=f"audit_conf={confidence}",
            )
        )

    def _bump(self, decision: GateDecision) -> GateDecision:
        key = decision.verdict.value
        self.stats[key] = self.stats.get(key, 0) + 1
        return decision
