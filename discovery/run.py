#!/usr/bin/env python3
"""CLI entry point for the Kalki discovery lane.

Examples
--------
    python3 run.py --niche vastu --source linkedin --limit 20 --dry-run
    python3 run.py --niche vastu --source instagram --budget 12
    python3 run.py --niche all --source all --max-queries 20 --budget 40

Writes JSONL to ``out/`` (gitignored) and prints a summary table.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from client import BudgetExhausted, SearxClient, SearxError, DEFAULT_BASE_URL
from normalize import DEFAULT_NOISE, normalize_results
from queries import (
    NICHES,
    SOURCE_ALIASES,
    collect_queries,
    resolve_niches,
    resolve_sources,
)

DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "out"
KEEP_FILES = 50


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Zero-browser OSINT discovery lane over self-hosted SearXNG.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--niche", default="vastu", choices=[*NICHES, "all"])
    p.add_argument("--source", default="linkedin", choices=sorted(SOURCE_ALIASES))
    p.add_argument("--city", default=None, help="override the niche's default city")
    p.add_argument("--limit", type=int, default=20, help="max kept records per query")
    p.add_argument("--per-source", type=int, default=2, help="queries per niche/source pair")
    p.add_argument("--max-queries", type=int, default=24, help="hard cap on planned queries")
    p.add_argument("--budget", type=int, default=40, help="hard cap on HTTP requests this run")
    p.add_argument("--min-interval", type=float, default=2.0, help="seconds between request starts")
    p.add_argument("--timeout", type=float, default=30.0, help="per-request timeout (seconds)")
    p.add_argument("--max-retries", type=int, default=2)
    p.add_argument("--base-url", default=os.environ.get("SEARXNG_URL", DEFAULT_BASE_URL))
    p.add_argument("--categories", default="web",
                   help="SearXNG category set (this instance's 'general' is broken, 'web' works)")
    p.add_argument("--engines", default=None, help="comma separated engine names to restrict to")
    p.add_argument("--out", default=str(DEFAULT_OUT_DIR), help="output directory for JSONL")
    p.add_argument("--sample", type=int, default=3, help="sample records printed at the end")
    p.add_argument("--keep-files", type=int, default=KEEP_FILES, help="JSONL files kept in out/")
    p.add_argument("--dry-run", action="store_true", help="print planned queries, send nothing")
    p.add_argument("--json", action="store_true", help="machine-readable summary on stdout")
    return p


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_jsonl(records: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def prune_out_dir(out_dir: Path, keep: int = KEEP_FILES) -> list[Path]:
    """Keep only the newest ``keep`` JSONL files; returns removed paths."""
    files = sorted(out_dir.glob("discovery-*.jsonl"))
    removed: list[Path] = []
    for old in files[:-keep] if keep > 0 else []:
        try:
            old.unlink()
            removed.append(old)
        except OSError:
            pass
    return removed


def platform_table(records: list[dict]) -> str:
    counts = Counter(r["platform"] for r in records)
    if not counts:
        return "  (no records)"
    width = max(len(p) for p in counts)
    lines = [f"  {'platform':{width}s}  records"]
    for platform, n in counts.most_common():
        lines.append(f"  {platform:{width}s}  {n}")
    return "\n".join(lines)


def unresponsive_table(client: SearxClient, top: int = 5) -> str:
    if not client.unresponsive:
        return "  (none)"
    rows = client.unresponsive.most_common(top)
    width = max(len(name) for (name, _), _n in rows)
    return "\n".join(f"  {name:{width}s}  {n}x {reason}" for (name, reason), n in rows)


def format_sample(record: dict) -> str:
    snippet = record.get("snippet") or ""
    if len(snippet) > 140:
        snippet = snippet[:137] + "..."
    lines = [
        f"- [{record['platform']}] {record.get('title') or '(untitled)'}",
        f"  {record['canonical_url']}",
    ]
    if snippet:
        lines.append(f"  {snippet}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        niches = resolve_niches(args.niche)
        sources = resolve_sources(args.source)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    specs = collect_queries(
        niches,
        sources,
        city=args.city,
        per_source=args.per_source,
        total_cap=args.max_queries,
    )
    if not specs:
        print("error: no queries planned", file=sys.stderr)
        return 2

    # ---- dry run -----------------------------------------------------
    if args.dry_run:
        print(f"planned {len(specs)} queries (budget {args.budget} requests, "
              f"pacing {args.min_interval:.1f}s):")
        for i, spec in enumerate(specs, 1):
            print(f"  [{i:2d}] {spec.source:17s} {spec.niche:10s} {spec.q}")
        print("\nworst-case wall time: "
              f"{len(specs) * (args.min_interval + args.timeout):.0f}s "
              "(pacing + full timeout per request)")
        return 0

    # ---- live run ----------------------------------------------------
    client = SearxClient(
        args.base_url,
        timeout=args.timeout,
        min_interval=args.min_interval,
        max_retries=args.max_retries,
        budget=args.budget,
    )
    seen: set[str] = set()
    records: list[dict] = []
    errors: list[dict] = []
    ran = 0
    stopped: str | None = None

    for i, spec in enumerate(specs, 1):
        try:
            data = client.search(spec.q, categories=args.categories, engines=args.engines)
        except BudgetExhausted as exc:
            stopped = str(exc)
            print(f"  [{i:2d}/{len(specs)}] stopped: {stopped}")
            break
        except SearxError as exc:
            ran += 1
            errors.append({"query": spec.q, "error": str(exc)})
            print(f"  [{i:2d}/{len(specs)}] {spec.source:17s} ERROR {exc}")
            continue
        ran += 1
        kept = normalize_results(
            data.get("results") or [], seen, max_per_query=args.limit
        )
        stamp = now_iso()
        for rec in kept:
            rec.update(
                {
                    "niche": spec.niche,
                    "source": spec.source,
                    "city": spec.city,
                    "query": spec.q,
                    "fetched_at": stamp,
                }
            )
        records.extend(kept)
        print(
            f"  [{i:2d}/{len(specs)}] {spec.source:17s} +{len(kept):2d} "
            f"(total {len(records):3d})  requests {client.stats['requests']}/{args.budget}"
        )

    # ---- output ------------------------------------------------------
    out_path: Path | None = None
    if records:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = Path(args.out) / f"discovery-{stamp}-{args.niche}-{args.source}.jsonl"
        write_jsonl(records, out_path)
        prune_out_dir(Path(args.out), keep=args.keep_files)

    summary = {
        "planned": len(specs),
        "ran": ran,
        "records": len(records),
        "requests": client.stats["requests"],
        "budget": args.budget,
        "retries": client.stats["retries"],
        "errors": len(errors),
        "stopped": stopped,
        "output": str(out_path) if out_path else None,
        "platforms": dict(Counter(r["platform"] for r in records).most_common()),
        "unresponsive": {
            f"{name}: {reason}": n for (name, reason), n in client.unresponsive.most_common(10)
        },
        "error_details": errors[:10],
        "samples": records[: args.sample],
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if records or not errors else 3

    print()
    print("=== Discovery run summary " + "=" * 40)
    print(f"  queries planned/run:  {len(specs)}/{ran}")
    print(f"  requests used:        {client.stats['requests']}/{args.budget} "
          f"(retries {client.stats['retries']})")
    print(f"  records kept:         {len(records)}")
    print(f"  errors:               {len(errors)}")
    if stopped:
        print(f"  stopped early:        {stopped}")
    print("  platforms:")
    print(platform_table(records))
    print("  unresponsive engines:")
    print(unresponsive_table(client))
    if errors:
        print("  errors:")
        for err in errors[:5]:
            print(f"    ! {err['error']}  ({err['query'][:60]})")
    if out_path:
        print(f"  output: {out_path}")
    if records and args.sample:
        print("  samples:")
        for rec in records[: args.sample]:
            print(format_sample(rec))
    if not records:
        print()
        print("  No leads matched this run.")
        print(f"  Check SearXNG at {args.base_url} (see ENGINE_STATUS.md) or try "
              "another --source/--niche; unresponsive engines above explain empty runs.")
    return 0 if records or not errors else 3


if __name__ == "__main__":
    sys.exit(main())
