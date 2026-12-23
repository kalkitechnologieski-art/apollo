/**
 * Pure snapshot helpers shared by scripts/map-snapshot-push.mjs and the tests.
 * The KV value is canonical JSON (stable key order) so the sha256 only changes
 * when the data changes - that is what makes the push idempotent.
 */
import { createHash } from "node:crypto";

/** Workers KV hard limit per value: 25 MiB. */
export const KV_VALUE_LIMIT_BYTES = 25 * 1024 * 1024;

/** The playbook only needs the latest 200 contactable dots on the map. */
export const DEFAULT_SIGNAL_LIMIT = 200;

/**
 * Deterministic JSON: object keys sorted, array order preserved, undefined skipped.
 * @param {unknown} value
 * @returns {string}
 */
export function canonicalJson(value) {
  if (value === undefined) return "null";
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  const keys = Object.keys(value).sort();
  const parts = [];
  for (const key of keys) {
    if (value[key] === undefined) continue;
    parts.push(`${JSON.stringify(key)}:${canonicalJson(value[key])}`);
  }
  return `{${parts.join(",")}}`;
}

/**
 * @param {string} value
 * @returns {string} lowercase hex sha256
 */
export function sha256Hex(value) {
  return createHash("sha256").update(value).digest("hex");
}

/**
 * UTF-8 byte size of a string or of its canonical JSON form.
 * @param {unknown} value
 * @returns {number}
 */
export function payloadBytes(value) {
  const text = typeof value === "string" ? value : canonicalJson(value);
  return new TextEncoder().encode(text).byteLength;
}

/**
 * @param {unknown} value
 * @param {number} [limit]
 * @returns {boolean}
 */
export function withinKvLimit(value, limit = KV_VALUE_LIMIT_BYTES) {
  return payloadBytes(value) <= limit;
}

/**
 * Idempotency decision for the KV push.
 * @param {string | null | undefined} previousSha256 hash stored in KV metadata
 * @param {string} nextSha256
 * @returns {{ changed: boolean, reason: "no_previous" | "unchanged" | "changed" }}
 */
export function snapshotDecision(previousSha256, nextSha256) {
  if (!previousSha256) return { changed: true, reason: "no_previous" };
  if (previousSha256 === nextSha256) return { changed: false, reason: "unchanged" };
  return { changed: true, reason: "changed" };
}

/**
 * Pull the signal array out of the FastAPI map response. /api/v1/map/signals
 * returns { items, total, hours, generated_at, note }; tolerate the others.
 * @param {unknown} data
 * @returns {unknown[]}
 */
export function extractSignals(data) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") {
    for (const key of ["items", "signals", "data"]) {
      if (Array.isArray(data[key])) return data[key];
    }
  }
  throw new TypeError("map snapshot response has no signal array (expected items[])");
}

/**
 * Keep only the newest `limit` signals (the API returns newest first).
 * @param {unknown[]} signals
 * @param {number} [limit]
 * @returns {unknown[]}
 */
export function capSignals(signals, limit = DEFAULT_SIGNAL_LIMIT) {
  const count = Number.isInteger(limit) && limit > 0 ? limit : DEFAULT_SIGNAL_LIMIT;
  return signals.slice(0, count);
}

/**
 * Canonical KV payload for the map bootstrap.
 * @param {unknown[]} signals
 * @returns {string}
 */
export function buildSnapshotPayload(signals) {
  return canonicalJson({ v: 1, signals });
}

