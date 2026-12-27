#!/usr/bin/env python3
"""Hourly prime-notification digest writer (LLM-composed, deterministic fallback).

Reads live tenant facts (leads/enriched/verified today, pending approvals,
failed jobs), hashes them, and ? only when the state changed ? asks the free
LLM waterfall (collectors.llm_router) for ONE short Hinglish notification.
Invalid LLM output falls back to a deterministic template built from the same
facts, so the bell always has a truthful prime item and never spam: identical
state produces no new row and no LLM call (dedupe_key unique per org).

Run hourly by cron (flock-guarded, see crontab). Env is loaded from the
compose .env file (same pattern as run_smart_enrich.py).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_env_file(path: str) -> None:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def _connect(schema: str) -> Any:
    import pymysql  # noqa: PLC0415

    conn = pymysql.connect(
        host=os.environ.get("KALKI_MARIADB_HOST", "127.0.0.1"),
        port=int(os.environ.get("KALKI_MARIADB_PORT", "3306")),
        user=os.environ.get("KALKI_DB_USER", "root"),
        password=os.environ["KALKI_DB_ROOT_PASSWORD"],
        database=schema,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )
    with conn.cursor() as cur:
        cur.execute("SET SESSION innodb_lock_wait_timeout = 3")
    return conn


def gather_facts(cur: Any, org_id: str) -> dict[str, Any]:
    """Live counters the digest may mention. Nothing invented downstream."""
    def _n(sql: str, params: tuple = ()) -> int:
        cur.execute(sql, params)
        row = cur.fetchone() or {}
        return int(next(iter(row.values())) or 0)

    return {
        "new_leads_today": _n(
            "SELECT COUNT(*) FROM osint_entities WHERE org_id=%s "
            "AND DATE(first_seen_at + INTERVAL 330 MINUTE) = DATE(NOW() + INTERVAL 330 MINUTE)", (org_id,)),
        "enriched_today": _n(
            "SELECT COUNT(*) FROM osint_entities WHERE org_id=%s "
            "AND last_enriched_at IS NOT NULL "
            "AND DATE(last_enriched_at + INTERVAL 330 MINUTE) = DATE(NOW() + INTERVAL 330 MINUTE)", (org_id,)),
        "verified_contacts": _n(
            "SELECT COUNT(DISTINCT entity_id) FROM osint_identifiers WHERE org_id=%s AND verified=1", (org_id,)),
        "pending_approvals": _n(
            "SELECT COUNT(*) FROM taps WHERE org_id=%s AND status='staged'", (org_id,)),
        "failed_jobs_24h": _n(
            "SELECT COUNT(*) FROM enrichment_jobs WHERE org_id=%s AND status='failed' "
            "AND created_at >= NOW() - INTERVAL 24 HOUR", (org_id,)),
        "hot_leads": _n(
            "SELECT COUNT(*) FROM osint_entities WHERE org_id=%s AND consumer_score >= 70", (org_id,)),
    }


def fallback_digest(facts: dict[str, Any]) -> tuple[str, str]:
    """Deterministic Hinglish digest from facts (used when the LLM is unusable)."""
    parts: list[str] = []
    if facts["pending_approvals"]:
        parts.append(f"{facts['pending_approvals']} approval ruki hai")
    if facts["new_leads_today"]:
        parts.append(f"{facts['new_leads_today']} naye leads aaye")
    if facts["enriched_today"]:
        parts.append(f"{facts['enriched_today']} enrich hue")
    if facts["verified_contacts"]:
        parts.append(f"{facts['verified_contacts']} contact verified")
    if facts["failed_jobs_24h"]:
        parts.append(f"{facts['failed_jobs_24h']} kaam atke hain")
    if not parts:
        return "Sab set hai", "Aaj koi naya kaam nahi aaya. Hum nazar rakh rahe hain."
    return "Aaj ka hisaab", " ? ".join(parts) + "."


_SYSTEM = (
    "Tum KALKI platform ke notification writer ho. Sirf JSON do: "
    '{"title_hi": "...", "body_hi": "..."}. Hinglish me likho (Hindi Roman script me), '
    "bahut short: title zyada se zyada 8 shabd, body zyada se zyada 18 shabd. "
    "Simple shabdon me, koi English jargon nahi, koi emoji nahi, koi link nahi. "
    "Sirf diye gaye facts use karo, kuch invent mat karo."
)


def compose_digest(
    facts: dict[str, Any],
    *,
    llm_complete: Callable[..., Any] | None = None,
) -> tuple[str, str, str]:
    """Returns (title_hi, body_hi, source) ? source is provider name or 'template'."""
    if llm_complete is None:
        from collectors.llm_router import llm_complete as _default_complete

        llm_complete = _default_complete
    prompt = "Facts (JSON): " + json.dumps(facts, ensure_ascii=False, sort_keys=True)
    try:
        result = llm_complete(prompt, max_tokens=160, temperature=0.3, system=_SYSTEM, require_json=True)
    except Exception:  # noqa: BLE001 - LLM is an enhancement, never a dependency
        result = None
    if result is not None and getattr(result, "ok", False):
        from collectors.llm_router import extract_json_object

        obj = extract_json_object(result.text or "")
        if obj:
            title = str(obj.get("title_hi") or "").strip()
            body = str(obj.get("body_hi") or "").strip()
            if title and body and len(title) <= 120 and len(body) <= 280 and "http" not in (title + body).lower():
                return title, body, str(result.provider)
    title, body = fallback_digest(facts)
    return title, body, "template"


def run(schema: str, *, env_file: str, llm_complete: Callable[..., Any] | None = None) -> dict[str, Any]:
    _load_env_file(env_file)
    conn = _connect(schema)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT org_id FROM osint_entities LIMIT 1")
            row = cur.fetchone()
            if not row:
                return {"schema": schema, "skipped": "no_entities"}
            org_id = str(row["org_id"])
            facts = gather_facts(cur, org_id)
            dedupe_key = hashlib.sha256(
                json.dumps(facts, sort_keys=True).encode("utf-8")).hexdigest()[:40]
            cur.execute(
                "SELECT COUNT(*) AS n FROM notifications WHERE org_id=%s AND dedupe_key=%s",
                (org_id, dedupe_key))
            exists = int((cur.fetchone() or {}).get("n") or 0)
            if exists:
                return {"schema": schema, "skipped": "unchanged_state", "facts": facts}
            title, body, source = compose_digest(facts, llm_complete=llm_complete)
            prime = 1 if (facts["pending_approvals"] or facts["failed_jobs_24h"]) else 0
            cur.execute(
                "INSERT INTO notifications (id, org_id, kind, title_hi, body_hi, prime, dedupe_key) "
                "VALUES (%s, %s, 'digest', %s, %s, %s, %s)",
                (str(uuid.uuid4()), org_id, title, body, prime, dedupe_key),
            )
            return {"schema": schema, "inserted": True, "source": source,
                    "prime": bool(prime), "title_hi": title, "facts": facts}
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Hourly prime notification digest writer")
    parser.add_argument("--schema", action="append", default=[],
                        help="tenant schema (repeatable); default: both live tenants")
    parser.add_argument("--env-file", default="/opt/kalki/compose/.env")
    args = parser.parse_args()
    schemas = args.schema or ["kalki_t_m30ke1f5"]
    out = [run(s, env_file=args.env_file) for s in schemas]
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

