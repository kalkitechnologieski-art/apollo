#!/usr/bin/env python3
"""Every path CONTRACT §5 names must be mounted, and nothing may be mounted that §5 does not name.

This is the same discipline as ``verify-schema-drift.py``, aimed at the HTTP surface instead of the
columns. It exists because a route inventory that lives only in prose rots in one direction: the code
gains an endpoint nobody signed off on (and the console, the audit log and the CSP are all written
against §5's list, so an unlisted route is an unaccounted way in), while the doc keeps promising an
endpoint that was never built and nobody notices until a client asks for the screen it feeds.

Both directions are findings. The allowlist below is for the handful of paths that are infrastructure
rather than product — the ones a load balancer, a browser or an operator needs and §5 has no business
listing. Adding to it is a CONTRACT edit, not a fix.

Run with the api's interpreter, because the app is what is being inspected::

    api/.venv/Scripts/python.exe scripts/verify-endpoint-coverage.py
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = ROOT / "CONTRACT.md"
API_DIR = ROOT / "api"

VERBS = ("GET", "POST", "PATCH", "PUT", "DELETE")

#: Infrastructure, not product surface. Keep this list to things §5 deliberately does not govern.
INFRA_ALLOWLIST: frozenset[str] = frozenset({
    "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/favicon.ico",
})

_METHOD_RE = re.compile(r"(?:(?:%s)(?:/(?:%s))*)\s+(/[A-Za-z0-9_{}/.-]+)" % ("|".join(VERBS), "|".join(VERBS)))


def contract_paths() -> set[tuple[str, str]]:
    """(verb, path) pairs from the three code blocks of §5.

    ``GET/PUT /org/settings`` declares both verbs; a placeholder in the doc (``{id}``, ``{capability}``)
    matches any placeholder in the code, because the doc writes the shape and the code names the field.
    """
    text = CONTRACT.read_text(encoding="utf-8")
    section = text.split("## 5. Endpoint inventory", 1)
    if len(section) < 2:
        raise SystemExit("CONTRACT.md has no §5 — the gate has nothing to check against")
    body = section[1].split("\n## 6.", 1)[0]
    wanted: set[tuple[str, str]] = set()
    for block in re.findall(r"```[a-z]*\n(.*?)```", body, re.S):
        for line in block.splitlines():
            for match in _METHOD_RE.finditer(line):
                verbs = match.group(0).split(" ")[0].split("/")
                path = _normalise(match.group(1))
                for verb in verbs:
                    if verb in VERBS:
                        wanted.add((verb, path))
    return wanted


def _normalise(path: str) -> str:
    """Collapse every placeholder to ``{*}`` so the doc's ``{id}`` and the code's ``{entity_id}`` agree."""
    return re.sub(r"\{[^}]+\}", "{*}", path.rstrip("/")) or "/"


def _strip_prefix(path: str) -> str:
    """Mount everything on one footing: §5 writes ``/auth/login``, the app serves ``/api/v1/auth/login``."""
    return re.sub(r"^/api/v\d+", "", path) or "/"


def mounted_paths() -> set[tuple[str, str]]:
    os.environ.setdefault("KALKI_ENV", "test")
    sys.path.insert(0, str(API_DIR))
    from fastapi.routing import APIRoute  # noqa: PLC0415  (needs the path insert above)

    from app.main import create_app  # noqa: PLC0415

    out: set[tuple[str, str]] = set()
    for route in create_app().routes:
        if not isinstance(route, APIRoute):
            continue
        for verb in route.methods & set(VERBS):
            out.add((verb, _strip_prefix(_normalise(route.path))))
    return out


def main() -> int:
    wanted, have = contract_paths(), mounted_paths()
    missing = sorted(wanted - have)
    undeclared = sorted((v, p) for v, p in have - wanted if p not in INFRA_ALLOWLIST)
    for verb, path in missing:
        print("FINDING  CONTRACT 5 promises %s %s -- not mounted" % (verb, path))
    for verb, path in undeclared:
        print("FINDING  %s %s is mounted but CONTRACT 5 does not name it" % (verb, path))
    print("ENDPOINT COVERAGE: %d declared, %d mounted, %d missing, %d undeclared"
          % (len(wanted), len(have), len(missing), len(undeclared)))
    return 1 if missing or undeclared else 0


if __name__ == "__main__":
    raise SystemExit(main())
