#!/usr/bin/env python3
"""KALKI OS · scripts/verify-env-contract.py — the container↔code env gate.

Static gate, sibling of verify-schema-drift.py. That file exists because two builders wrote the same
contract twice and reached different COLUMN names. This one exists because they also reached different
VARIABLE names, and the failure mode is worse: an env key the process never reads is invisible, and an
env key the process reads but nothing sets falls back to a default that looks plausible until it is
wrong in a way nobody sees.

What this actually caught, on the first run (20 Dec 2026):

  * kalki-worker was handed KALKI_CONTROL_DSN, KALKI_MASTER_KEY, KALKI_REDIS_HOST/PORT/DB. The worker
    reads KALKI_MARIADB_HOST, KALKI_REDIS_URL, KALKI_TENANT_DB_SECRET. Not one name matched. With
    nothing set, db_host falls back to 127.0.0.1 — inside a container that is the container itself, so
    every job would have died on connect, and `KALKI_REDIS_URL is required` would have refused the
    boot instead. Both are correct behaviour and neither is diagnosable from outside.
  * KALKI_MASTER_KEY was granted to the worker because the comment above it says the worker decrypts
    tenant credentials. It does not: CredentialResolver takes an injected `decrypt` and the api owns
    the key schedule (worker/tenancy.py). A container holding the single most valuable secret on the
    box for a job it never performs.
  * the compose healthcheck probed the redis key `k:ops:worker:tick`, which no code writes. A
    permanently unhealthy container that is actually fine — the worst kind of red, because the next
    person "fixes" it by deleting the probe.
  * compose passed KALKI_ESPOCRM_URL / KALKI_SEARXNG_URL / KALKI_FREELLMAPI_KEY to the api, and
    api/app/core/config.py has no such field: those lanes are unimplemented, so the api boots
    happily with what reads like a configured CRM.

Rule this gate enforces: **a name appears in compose only if a consumer in that container reads it,
and a consumer reads only names compose sets or the code defaults on purpose.** "Required" and
"unset" are different facts, so they are reported separately — an unset name with a safe default is
informational, one with a default that points at 127.0.0.1 is a defect.

Deliberately NOT checked: that the VALUES are any good. A 12-char KALKI_JWT_SECRET passes this gate;
config.py::Settings.load is the one that refuses it, at boot, with the name and not the value.

Exit 0 = contract holds · 1 = findings · 2 = the inputs themselves are unreadable.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = re.compile(r"\bKALKI_[A-Z0-9_]+\b")

#: service -> the trees whose code runs inside it. A name is "read" only if it appears there.
SERVICE_SOURCES = {
    "kalki-api": ["api"],
    "kalki-worker": ["worker", "collectors"],
}
#: names whose in-container default is a lie. The comment in each source file says why the default
#: exists (tests, local dev); compose is what makes it true in production.
#: Third-party provider env names (no KALKI_ prefix) that collectors legitimately
#: read via os.environ: the free-LLM waterfall and the SearXNG hop. A compose key
#: with one of these names is consumed when collector code reads it literally.
PROVIDER_ENV_NAMES = {
    "GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY",
    "MISTRAL_API_KEY", "SEARXNG_BASE_URL", "SEARXNG_URL",
}
ENV_GET = re.compile(r'environ(?:\.get)?\(\s*["\']([A-Z][A-Z0-9_]*)["\']')
DANGEROUS_DEFAULTS = {
    "KALKI_MARIADB_HOST": "defaults to 127.0.0.1, which inside a container is the container itself",
    "KALKI_TENANT_DB_SECRET": "empty derives a password for a schema that has another one",
    "KALKI_JWT_SECRET": "empty must never boot; if it does, sessions are signed with nothing",
}


def read_tree(dirs):
    """Every KALKI_* name in the given source trees, with the files that mention them."""
    found: dict[str, set[str]] = {}
    for d in dirs:
        base = ROOT / d
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            text = py.read_text(encoding="utf-8", errors="replace")
            for m in NAME.finditer(text):
                found.setdefault(m.group(0), set()).add(py.relative_to(ROOT).as_posix())
            for m in ENV_GET.finditer(text):
                if m.group(1) in PROVIDER_ENV_NAMES:
                    found.setdefault(m.group(1), set()).add(py.relative_to(ROOT).as_posix())
    return found


def compose_services(path):
    try:
        import yaml
    except ImportError:
        print("pyyaml is required (it ships with the api image; on the host: pip install pyyaml)", file=sys.stderr)
        raise SystemExit(2)
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or "services" not in doc:
        print(f"{path}: no services block", file=sys.stderr)
        raise SystemExit(2)
    return doc["services"]


def env_keys(svc):
    """(keys set inside the container, names its own healthcheck reads).

    The healthcheck is a consumer: a probe that needs KALKI_REDIS_HOST keeps that key alive even though
    no python reads it. What does NOT excuse a key is its own right-hand side -- `KALKI_DB_HOST:
    ${KALKI_X}` sets KALKI_DB_HOST, so if nothing reads KALKI_DB_HOST the key is dead regardless of
    where its value comes from. Conflating the two is what makes env drift survive review.
    """
    env = svc.get("environment") or {}
    if not isinstance(env, dict):
        return set(), set()
    hc = svc.get("healthcheck") or {}
    return set(env), set(NAME.findall(str(hc.get("test", ""))))


def declared_keys(tree="worker"):
    """worker/settings.py::ENV_KEYS -- the module's own claim about what it reads."""
    f = ROOT / tree / "settings.py"
    if not f.is_dir() and not f.exists():
        return set()
    src = f.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"ENV_KEYS[^=]*=\s*\((.*?)\)", src, re.S)
    return set(NAME.findall(m.group(1))) if m else set()


def main() -> int:
    ap = argparse.ArgumentParser(description="compose <-> code env contract")
    ap.add_argument("--compose", default="compose/docker-compose.yml")
    ap.add_argument("--env-example", default="compose/.env.example")
    args = ap.parse_args()

    services = compose_services(ROOT / args.compose)
    example = ROOT / args.env_example
    # A knob is an assignment line, not a mention. Grepping the whole file for KALKI_* makes every
    # name the header comments warn about ("KALKI_MASTER_KEY is retired") look like something the
    # operator is being asked to fill, and the gate then reports the documentation of a deletion as
    # a defect. `^\s*KALKI_X=` is what `.env` actually parses.
    documented = set(re.findall(r"(?m)^\s*(KALKI_[A-Z0-9_]+)\s*=",
                                example.read_text(encoding="utf-8", errors="replace"))) if example.exists() else set()
    if not documented:
        print(f"{args.env_example}: unreadable or empty", file=sys.stderr)
        return 2

    findings: list[str] = []
    notes: list[str] = []
    host_refs: dict[str, set[str]] = {}

    # Every service counts as a consumer of a host variable, not just the two with python in
    # them. `${KALKI_ESPO_DB_PASSWORD:?}` in the espocrm service is read by espocrm's own
    # entrypoint; if only kalki-api/kalki-worker were scanned, the template would be told to
    # delete the credentials that boot four containers. The python services are checked for
    # dead keys below; this loop only establishes what compose actually interpolates.
    for svc_name, cfg in services.items():
        blob = " ".join(str(cfg.get(k, "")) for k in
                        ("environment", "volumes", "ports", "image", "command",
                         "entrypoint", "healthcheck", "build", "labels"))
        for v in re.findall(r"\$\{(KALKI_[A-Z0-9_]+)", blob):
            host_refs.setdefault(v, set()).add(svc_name)

    for svc_name, dirs in SERVICE_SOURCES.items():
        svc = services.get(svc_name)
        if svc is None:
            findings.append(f"{svc_name}: service absent from {args.compose}")
            continue
        reads = read_tree(dirs)
        keys, hc = env_keys(svc)

        dead = sorted(k for k in keys if k not in reads and k not in hc)
        for k in dead:
            findings.append(f"{svc_name}: sets {k}, nothing in {'/'.join(dirs)}/ reads it and its "
                            "healthcheck does not either -- a key nothing consumes is configuration nobody has")

        unset = sorted(k for k in reads if k not in keys and k not in hc)
        for k in unset:
            where = ", ".join(sorted(reads[k])[:2])
            if k in DANGEROUS_DEFAULTS:
                findings.append(f"{svc_name}: reads {k} ({where}) but compose never sets it -- {DANGEROUS_DEFAULTS[k]}")
            else:
                notes.append(f"{svc_name}: reads {k} from {where} at its default (fine if intentional)")

    # the .env file is the operator's only interface; a ${VAR:?required} that the template omits means
    # `docker compose up` fails on a line the operator has never seen
    for k in sorted(host_refs):
        if k in documented:
            continue
        hard = bool(re.search(r"\$\{" + k + r":\?", (ROOT / args.compose).read_text(encoding="utf-8")))
        findings.append(f"{args.env_example}: no {k} -- interpolated by {','.join(sorted(host_refs[k]))}, "
                        f"{'required outright' if hard else 'interpolated with a default'}")
    for k in sorted(documented - set(host_refs)):
        findings.append(f"{args.env_example}: {k} is documented but no service interpolates it -- the "
                        "operator fills a line that goes nowhere, which is how a retired secret stays in .env for a year")

    wk = declared_keys()
    if wk:
        src = read_tree(SERVICE_SOURCES["kalki-worker"])
        for k in sorted(wk - set(src)):
            findings.append(f"worker/settings.py: ENV_KEYS declares {k} which no worker/collectors module reads")

    for f in findings:
        print(f"  FINDING  {f}")
    for n in notes:
        print(f"  note     {n}")
    print(f"{'OK' if not findings else 'ENV DRIFT'}: {len(findings)} finding(s), {len(notes)} note(s)")
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main())
