import { test } from "node:test";
import assert from "node:assert/strict";
import { codeFromPath, validateShortCode } from "../lib/shortlink.mjs";

test("shortlink: accepts codes within the documented charset and length", () => {
  for (const code of ["abcd", "A1_b-9", "x".repeat(32)]) {
    assert.deepEqual(validateShortCode(code), { ok: true, code });
  }
});

test("shortlink: rejects empty, too short, too long and out-of-charset codes", () => {
  const cases = [
    ["", "code_length"],
    ["abc", "code_length"],
    ["x".repeat(33), "code_length"],
    ["bad code", "code_charset"],
    ["semi;colon", "code_charset"],
    ["../etc/passwd", "code_charset"],
    ["emoji-😀", "code_charset"],
  ];
  for (const [code, reason] of cases) {
    assert.deepEqual(validateShortCode(code), { ok: false, reason });
  }
});

test("shortlink: rejects non-string input", () => {
  for (const value of [undefined, null, 42, {}, ["abcd"]]) {
    assert.deepEqual(validateShortCode(value), { ok: false, reason: "code_must_be_string" });
  }
});

test("shortlink: extracts the code from /go paths only", () => {
  assert.equal(codeFromPath("/go/ab12"), "ab12");
  assert.equal(codeFromPath("/go/ab12/"), "ab12");
  assert.equal(codeFromPath("/go/ab12/extra"), null);
  assert.equal(codeFromPath("/go/"), null);
  assert.equal(codeFromPath("/go"), null);
  assert.equal(codeFromPath("/api/edge/health"), null);
});

