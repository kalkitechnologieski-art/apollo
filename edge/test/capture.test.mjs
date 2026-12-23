import { test } from "node:test";
import assert from "node:assert/strict";
import {
  MAX_CAPTURE_BYTES,
  buildQueueMessage,
  byteLength,
  parseJsonObject,
  validateCapturePayload,
} from "../lib/capture.mjs";

const base = {
  form_id: "contact-main",
  email: "Asha@Example.co",
  name: "Asha",
  message: "Please call me",
  consent: true,
  turnstile_token: "tok-123",
  source_url: "https://kalki.example/contact",
};

function validate(input, options) {
  return validateCapturePayload(input, options);
}

test("capture: valid payload normalizes email and keeps known fields", () => {
  const result = validate({ ...base, evil: "<script>alert(1)</script>" });
  assert.equal(result.ok, true);
  assert.equal(result.value.email, "asha@example.co");
  assert.equal(result.value.form_id, "contact-main");
  assert.equal(result.value.consent, true);
  assert.equal(result.value.evil, undefined);
  assert.equal(result.turnstileToken, "tok-123");
});

test("capture: phone-only payload is accepted", () => {
  const result = validate({ form_id: "wa-widget", phone: "+91 98765 43210", consent: false, turnstile_token: "tok-456" });
  assert.equal(result.ok, true);
  assert.equal(result.value.phone, "+91 98765 43210");
  assert.equal(result.value.consent, false);
});

test("capture: requires an email or a phone", () => {
  const result = validate({ form_id: "contact-main", name: "No Contact" });
  assert.equal(result.ok, false);
  assert.ok(result.errors.includes("email_or_phone_required"));
});

test("capture: rejects a bad form_id", () => {
  for (const form_id of ["", "UPPER", "has space", "-leading", "x".repeat(65), 7]) {
    const result = validate({ ...base, form_id });
    assert.equal(result.ok, false);
    assert.ok(result.errors.includes("form_id_invalid"), String(form_id));
  }
});

test("capture: rejects malformed email and phone", () => {
  assert.ok(validate({ ...base, email: "not-an-email" }).errors.includes("email_invalid"));
  assert.ok(validate({ ...base, email: undefined, phone: "abc" }).errors.includes("phone_invalid"));
});

test("capture: rejects oversized fields instead of truncating them", () => {
  const result = validate({ ...base, message: "x".repeat(2001) });
  assert.equal(result.ok, false);
  assert.ok(result.errors.includes("message_too_long"));
});

test("capture: turnstile token is required unless bypassed", () => {
  const withoutToken = { ...base, turnstile_token: undefined };
  assert.ok(validate(withoutToken).errors.includes("turnstile_token_required"));

  const bypassed = validate(withoutToken, { turnstileBypass: true });
  assert.equal(bypassed.ok, true);
  assert.equal(bypassed.turnstileToken, undefined);
});

test("capture: source_url must be http(s)", () => {
  assert.ok(validate({ ...base, source_url: "javascript:alert(1)" }).errors.includes("source_url_invalid"));
});

test("capture: parseJsonObject rejects bad bodies", () => {
  assert.deepEqual(parseJsonObject(""), { ok: false, reason: "empty_body" });
  assert.deepEqual(parseJsonObject("{nope"), { ok: false, reason: "invalid_json" });
  assert.deepEqual(parseJsonObject("[1,2]"), { ok: false, reason: "expected_json_object" });
  assert.deepEqual(parseJsonObject("null"), { ok: false, reason: "expected_json_object" });
  assert.deepEqual(parseJsonObject('{"a":1}'), { ok: true, value: { a: 1 } });
});

test("capture: byteLength enforces the size limit", () => {
  const big = "x".repeat(MAX_CAPTURE_BYTES + 1);
  assert.ok(byteLength(big) > MAX_CAPTURE_BYTES);
  assert.ok(byteLength("ok") <= MAX_CAPTURE_BYTES);
});

test("capture: queue message carries no token, IP or unknown fields", () => {
  const result = validate({ ...base, ip: "1.2.3.4", user_agent: "evil" });
  assert.equal(result.ok, true);
  const message = buildQueueMessage(result.value, { id: "uuid-1", receivedAt: "2026-01-01T00:00:00.000Z" });
  assert.deepEqual(message, {
    v: 1,
    id: "uuid-1",
    form_id: "contact-main",
    received_at: "2026-01-01T00:00:00.000Z",
    fields: {
      email: "asha@example.co",
      name: "Asha",
      message: "Please call me",
      consent: true,
      source_url: "https://kalki.example/contact",
    },
  });
  assert.equal(JSON.stringify(message).includes("turnstile"), false);
  assert.equal(JSON.stringify(message).includes("1.2.3.4"), false);
});

