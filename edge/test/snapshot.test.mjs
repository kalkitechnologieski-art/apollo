import { test } from "node:test";
import assert from "node:assert/strict";
import {
  buildSnapshotPayload,
  canonicalJson,
  capSignals,
  extractSignals,
  payloadBytes,
  sha256Hex,
  snapshotDecision,
  withinKvLimit,
} from "../lib/snapshot.mjs";

test("snapshot: canonicalJson sorts keys but preserves array order", () => {
  assert.equal(canonicalJson({ b: 1, a: { d: 2, c: 3 } }), '{"a":{"c":3,"d":2},"b":1}');
  assert.equal(canonicalJson([3, 1, 2]), "[3,1,2]");
  assert.equal(canonicalJson({ z: undefined, a: null }), '{"a":null}');
});

test("snapshot: hash is stable across key order and changes with data", () => {
  const a = canonicalJson({ x: 1, y: [1, 2, { b: 2, a: 1 }] });
  const b = canonicalJson({ y: [1, 2, { a: 1, b: 2 }], x: 1 });
  assert.equal(sha256Hex(a), sha256Hex(b));
  assert.notEqual(sha256Hex(a), sha256Hex(canonicalJson({ x: 1, y: [1, 2, { a: 1, b: 3 }] })));
  // Known vector.
  assert.equal(sha256Hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});

test("snapshot: change detection is idempotent", () => {
  assert.deepEqual(snapshotDecision(null, "h1"), { changed: true, reason: "no_previous" });
  assert.deepEqual(snapshotDecision(undefined, "h1"), { changed: true, reason: "no_previous" });
  assert.deepEqual(snapshotDecision("h1", "h1"), { changed: false, reason: "unchanged" });
  assert.deepEqual(snapshotDecision("h1", "h2"), { changed: true, reason: "changed" });
});

test("snapshot: extractSignals understands the FastAPI map shape and variants", () => {
  assert.deepEqual(extractSignals({ items: [{ id: 1 }], total: 1 }), [{ id: 1 }]);
  assert.deepEqual(extractSignals({ signals: [1, 2] }), [1, 2]);
  assert.deepEqual(extractSignals({ data: ["x"] }), ["x"]);
  assert.deepEqual(extractSignals([1, 2, 3]), [1, 2, 3]);
  assert.throws(() => extractSignals({ total: 0 }), TypeError);
  assert.throws(() => extractSignals(null), TypeError);
});

test("snapshot: caps to the latest N signals", () => {
  const list = Array.from({ length: 250 }, (_, i) => i);
  assert.equal(capSignals(list).length, 200);
  assert.deepEqual(capSignals(list, 3), [0, 1, 2]);
  assert.equal(capSignals(list, 0).length, 200); // invalid limit falls back
  assert.equal(capSignals(list, -5).length, 200);
});

test("snapshot: payload is deterministic and sized against the KV limit", () => {
  const signals = [{ b: 2, a: 1 }];
  assert.equal(buildSnapshotPayload(signals), buildSnapshotPayload([{ a: 1, b: 2 }]));
  assert.equal(payloadBytes("abc"), 3);
  assert.equal(payloadBytes("é"), 2); // UTF-8
  assert.equal(withinKvLimit("abcd", 4), true);
  assert.equal(withinKvLimit("abcde", 4), false);
});

