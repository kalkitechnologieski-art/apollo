#!/usr/bin/env node
/**
 * Push the contactable-dot map snapshot from the VPS FastAPI into Workers KV.
 *
 * Zero dependencies: Node >= 20 (fetch, FormData, Blob) + node:zlib.
 * Single KV key (default map:snapshot:v1), gzip-compressed JSON by default.
 * Idempotent: the sha256 of the canonical JSON is stored in KV metadata and a
 * run with an unchanged hash skips the write entirely.
 *
 * Dry-run is the DEFAULT (prints instead of writing). Use --write to push.
 *
 * Env:
 *   MAP_SNAPSHOT_URL    default http://127.0.0.1:8000/api/v1/map/signals
 *   MAP_SNAPSHOT_TOKEN  optional bearer token for the FastAPI identity dep
 *   MAP_SNAPSHOT_LIMIT  default 200 (dots kept, newest first)
 *   MAP_SNAPSHOT_GZIP   "0" disables gzip
 *   KV_SNAPSHOT_KEY     default map:snapshot:v1
 *   CF_ACCOUNT_ID, CF_API_TOKEN, KV_NAMESPACE_ID   required only with --write
 */
import { gzipSync } from "node:zlib";
import {
  DEFAULT_SIGNAL_LIMIT,
  KV_VALUE_LIMIT_BYTES,
  buildSnapshotPayload,
  capSignals,
  extractSignals,
  payloadBytes,
  sha256Hex,
  snapshotDecision,
  withinKvLimit,
} from "../lib/snapshot.mjs";

const CF_API = "https://api.cloudflare.com/client/v4";
const DEFAULT_URL = "http://127.0.0.1:8000/api/v1/map/signals";
const DEFAULT_KEY = "map:snapshot:v1";
const FETCH_TIMEOUT_MS = 15_000;

class ConfigError extends Error {}

function parseArgs(argv) {
  const args = {
    write: process.env.MAP_SNAPSHOT_WRITE === "1",
    gzip: process.env.MAP_SNAPSHOT_GZIP !== "0",
    url: process.env.MAP_SNAPSHOT_URL || DEFAULT_URL,
    key: process.env.KV_SNAPSHOT_KEY || DEFAULT_KEY,
    limit: Number(process.env.MAP_SNAPSHOT_LIMIT || DEFAULT_SIGNAL_LIMIT),
    help: false,
  };
  for (const arg of argv) {
    if (arg === "--write") args.write = true;
    else if (arg === "--dry-run") args.write = false;
    else if (arg === "--gzip") args.gzip = true;
    else if (arg === "--no-gzip") args.gzip = false;
    else if (arg === "--help" || arg === "-h") args.help = true;
    else if (arg.startsWith("--url=")) args.url = arg.slice("--url=".length);
    else if (arg.startsWith("--key=")) args.key = arg.slice("--key=".length);
    else if (arg.startsWith("--limit=")) args.limit = Number(arg.slice("--limit=".length));
    else throw new ConfigError(`unknown argument: ${arg}`);
  }
  if (!Number.isInteger(args.limit) || args.limit < 1) throw new ConfigError("--limit must be a positive integer");
  return args;
}

function usage() {
  return [
    "usage: node scripts/map-snapshot-push.mjs [--write] [--gzip|--no-gzip] [--url=URL] [--key=KEY] [--limit=N]",
    "",
    "  (default)   dry-run: fetch, build the payload, print a summary, write nothing",
    "  --write     push to Workers KV (needs CF_ACCOUNT_ID, CF_API_TOKEN, KV_NAMESPACE_ID)",
  ].join("\n");
}

async function fetchSnapshot(url) {
  const headers = { accept: "application/json" };
  if (process.env.MAP_SNAPSHOT_TOKEN) headers.authorization = `Bearer ${process.env.MAP_SNAPSHOT_TOKEN}`;
  const res = await fetch(url, { headers, signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
  if (!res.ok) throw new Error(`snapshot fetch failed: HTTP ${res.status} from ${url}`);
  return res.json();
}

function kvConfigFromEnv() {
  const values = {
    CF_ACCOUNT_ID: process.env.CF_ACCOUNT_ID?.trim(),
    CF_API_TOKEN: process.env.CF_API_TOKEN?.trim(),
    KV_NAMESPACE_ID: process.env.KV_NAMESPACE_ID?.trim(),
  };
  const missing = Object.entries(values).filter(([, value]) => !value).map(([name]) => name);
  if (missing.length) throw new ConfigError(`missing env for --write: ${missing.join(", ")}`);
  return { accountId: values.CF_ACCOUNT_ID, apiToken: values.CF_API_TOKEN, namespaceId: values.KV_NAMESPACE_ID };
}

function kvErrorMessage(body) {
  const first = body?.errors?.[0];
  return first ? `${first.code ?? "?"} ${first.message ?? ""}`.trim() : "unknown error";
}

async function kvGetMetadataSha(kv, key) {
  const url = `${CF_API}/accounts/${kv.accountId}/storage/kv/namespaces/${kv.namespaceId}/keys?prefix=${encodeURIComponent(key)}&limit=10`;
  const res = await fetch(url, { headers: { authorization: `Bearer ${kv.apiToken}` } });
  const body = await res.json().catch(() => ({}));
  if (!res.ok || body.success === false) {
    throw new Error(`KV list failed: HTTP ${res.status} ${kvErrorMessage(body)}`);
  }
  const match = (body.result ?? []).find((entry) => entry.name === key);
  return match?.metadata?.sha256 ?? null;
}

async function kvPut(kv, key, bytes, metadata) {
  const form = new FormData();
  form.append("value", new Blob([bytes], { type: "application/octet-stream" }), "map-snapshot.bin");
  form.append("metadata", JSON.stringify(metadata));
  const url = `${CF_API}/accounts/${kv.accountId}/storage/kv/namespaces/${kv.namespaceId}/values/${encodeURIComponent(key)}`;
  const res = await fetch(url, { method: "PUT", headers: { authorization: `Bearer ${kv.apiToken}` }, body: form });
  const body = await res.json().catch(() => ({}));
  if (!res.ok || body.success === false) {
    throw new Error(`KV put failed: HTTP ${res.status} ${kvErrorMessage(body)}`);
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) {
    console.log(usage());
    return 0;
  }

  const raw = await fetchSnapshot(args.url);
  const signals = capSignals(extractSignals(raw), args.limit);
  const payload = buildSnapshotPayload(signals);

  if (!withinKvLimit(payload)) {
    throw new Error(`snapshot is ${payloadBytes(payload)} bytes, over the KV limit of ${KV_VALUE_LIMIT_BYTES}`);
  }

  const sha256 = sha256Hex(payload);
  const stored = args.gzip ? gzipSync(new TextEncoder().encode(payload)) : new TextEncoder().encode(payload);
  const summary = {
    event: "map_snapshot",
    mode: args.write ? "write" : "dry-run",
    url: args.url,
    key: args.key,
    signals: signals.length,
    json_bytes: payloadBytes(payload),
    stored_bytes: stored.byteLength,
    gzip: args.gzip,
    sha256,
  };

  if (!args.write) {
    console.log(JSON.stringify({ ...summary, decision: "would_compare_then_write" }));
    return 0;
  }

  const kv = kvConfigFromEnv();
  const previous = await kvGetMetadataSha(kv, args.key);
  const decision = snapshotDecision(previous, sha256);
  if (!decision.changed) {
    console.log(JSON.stringify({ ...summary, decision: "skip_unchanged" }));
    return 0;
  }

  await kvPut(kv, args.key, stored, {
    sha256,
    signals: signals.length,
    bytes: stored.byteLength,
    content_encoding: args.gzip ? "gzip" : "identity",
    updated_at: new Date().toISOString(),
  });
  console.log(JSON.stringify({ ...summary, decision: "written", previous_sha256: previous }));
  return 0;
}

main()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((error) => {
    console.error(JSON.stringify({ event: "map_snapshot", error: String(error?.message ?? error) }));
    process.exitCode = error instanceof ConfigError ? 2 : 1;
  });

