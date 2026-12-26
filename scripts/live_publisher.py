#!/usr/bin/env python3
"""Tiny Redis Pub/Sub publisher for ASTRADESK live console & Signal Map SSE.

Publishes strictly to org-scoped channels ``k:<org8>:ev:<event>`` matching
``api/app/services/redis_store.py`` and enforces the Contactable-Only Map Gate
(``DUAL_GOLD`` / ``SINGLE_READY`` only — ``HANDLE_ONLY`` never blinks on ``/map``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_IN_MOBILE_RE = re.compile(r"^\+91[6-9]\d{9}$")


def micro_offset(entity_id: str, spread_deg: float = 0.008) -> tuple[float, float]:
    digest = hashlib.sha256(entity_id.encode("utf-8")).digest()
    unit_y = ((int.from_bytes(digest[0:2], "big") % 1601) - 800) / 800.0
    unit_x = ((int.from_bytes(digest[2:4], "big") % 1601) - 800) / 800.0
    return unit_y * spread_deg, unit_x * spread_deg


def classify_contact(email: str | None, phone: str | None) -> tuple[str, bool, bool, str | None]:
    em = (email or "").strip().lower()
    email_ready = bool(em and _EMAIL_RE.match(em))
    ph = re.sub(r"[^\d+]", "", (phone or "").strip())
    if ph and not ph.startswith("+"):
        if len(ph) == 10 and ph[0] in "6789":
            ph = "+91" + ph
        elif len(ph) == 12 and ph.startswith("91") and ph[2] in "6789":
            ph = "+" + ph
    wa_ready = bool(ph and (_IN_MOBILE_RE.match(ph) or (ph.startswith("+") and 9 <= len(ph) <= 16 and not ph.startswith("+91"))))
    if email_ready and wa_ready:
        return "DUAL_GOLD", True, True, "[DUAL GOLD]"
    if wa_ready:
        return "SINGLE_READY", False, True, "[WA OK]"
    if email_ready:
        return "SINGLE_READY", True, False, "[EMAIL OK]"
    return "HANDLE_ONLY", False, False, None


class LivePublisher:
    """Best-effort Redis publisher: never crashes ingestion if Redis is temporarily unreachable."""

    def __init__(self, redis_url: str | None = None, org8: str = "m30ke1f5") -> None:
        self.org8 = (org8 or "m30ke1f5")[:8]
        self.redis_url = redis_url or os.environ.get("KALKI_REDIS_URL") or "redis://redis:6379/0"
        self._client: Any = None
        self.published = {"signal_dot": 0, "new_consumer": 0, "job_update": 0}

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import redis  # noqa: PLC0415

            self._client = redis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            return self._client
        except Exception:
            return None

    def _publish(self, event: str, payload: dict[str, Any]) -> bool:
        cli = self._get_client()
        if cli is None:
            return False
        chan = f"k:{self.org8}:ev:{event}"
        try:
            cli.publish(chan, json.dumps(payload, separators=(",", ":"), default=str))
            if event in self.published:
                self.published[event] += 1
            return True
        except Exception:
            self._client = None
            return False

    def publish_new_consumer(
        self,
        *,
        entity_id: str,
        name: str,
        platform: str,
        pin_code: str | None,
        score: int,
    ) -> bool:
        return self._publish(
            "new_consumer",
            {
                "entity_id": str(entity_id),
                "name": str(name)[:160],
                "platform": str(platform)[:32],
                "pin_code": str(pin_code)[:6] if pin_code else None,
                "score": int(max(0, min(100, score))),
            },
        )

    def publish_job_update(
        self,
        *,
        job_id: str,
        kind: str,
        status: str,
        done: int,
        total: int,
    ) -> bool:
        return self._publish(
            "job_update",
            {
                "job_id": str(job_id)[:64],
                "kind": str(kind)[:48],
                "status": str(status)[:24],
                "done": int(done),
                "total": int(total),
            },
        )

    def publish_signal_dot(
        self,
        *,
        signal_id: str,
        entity_id: str,
        signal_type: str,
        platform: str,
        signal_kind: str,
        name: str,
        email: str | None,
        phone: str | None,
        pin_code: str | None,
        lat: float | None,
        lng: float | None,
        score: int,
        signal_text: str,
        source_url: str,
        captured_at: int | None = None,
        company: str | None = None,
    ) -> bool:
        if lat is None or lng is None:
            return False
        tier, email_ready, wa_ready, badge = classify_contact(email, phone)
        if tier == "HANDLE_ONLY":
            return False
        dy, dx = micro_offset(str(entity_id))
        kind = signal_type if signal_type in ("comment", "review", "hiring") else "comment"
        return self._publish(
            "signal_dot",
            {
                "signal_id": str(signal_id),
                "entity_id": str(entity_id),
                "signal_type": kind,
                "platform": str(platform or "other")[:32],
                "signal_kind": str(signal_kind or kind)[:48],
                "name": str(name or "")[:180],
                "company": str(company)[:160] if company else None,
                "phone": str(phone)[:32] if wa_ready and phone else None,
                "email": str(email)[:160] if email_ready and email else None,
                "pin_code": str(pin_code)[:6] if pin_code else None,
                "lat": round(float(lat) + dy, 5),
                "lng": round(float(lng) + dx, 5),
                "score": int(max(0, min(100, score))),
                "entity_role": "consumer",
                "signal_text": str(signal_text or "")[:360],
                "extracted_summary": str(signal_text or "")[:240],
                "source_url": str(source_url or "")[:500],
                "captured_at": int(captured_at or time.time()),
                "contact_tier": tier,
                "email_ready": email_ready,
                "wa_ready": wa_ready,
                "contact_badge": badge,
            },
        )
