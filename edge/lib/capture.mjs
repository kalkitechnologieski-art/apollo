/**
 * Pure capture-intake validation shared by the Worker and the Node test suite.
 * These helpers classify and shape data only; nothing here logs or stores PII.
 */

/** Hard cap for a capture POST body (bytes of raw JSON). */
export const MAX_CAPTURE_BYTES = 16 * 1024;

const LIMITS = {
  email: 254,
  phone: 32,
  name: 120,
  company: 160,
  message: 2000,
  source_url: 2048,
  turnstile_token: 2048,
};

const FORM_ID_RE = /^[a-z0-9][a-z0-9_-]{1,63}$/;
// Pragmatic, not RFC-complete: one @, no whitespace/angle brackets, dotted domain.
const EMAIL_RE = /^[^\s@<>"]{1,64}@[^\s@<>"]{1,189}\.[^\s@<>"]{2,24}$/;
const PHONE_RE = /^\+?[0-9][0-9 ().-]{5,30}$/;
const SOURCE_URL_RE = /^https?:\/\/[^\s]{1,2040}$/i;

/**
 * UTF-8 byte length of a string.
 * @param {string} value
 * @returns {number}
 */
export function byteLength(value) {
  return new TextEncoder().encode(String(value)).length;
}

/**
 * Parse a raw request body into a JSON object.
 * @param {string} raw
 * @returns {{ ok: true, value: Record<string, unknown> } | { ok: false, reason: string }}
 */
export function parseJsonObject(raw) {
  if (typeof raw !== "string" || raw.length === 0) return { ok: false, reason: "empty_body" };
  let value;
  try {
    value = JSON.parse(raw);
  } catch {
    return { ok: false, reason: "invalid_json" };
  }
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    return { ok: false, reason: "expected_json_object" };
  }
  return { ok: true, value };
}

/**
 * @param {unknown} value
 * @param {string} field
 * @param {number} max
 * @param {string[]} errors
 * @returns {string | undefined}
 */
function optionalString(value, field, max, errors) {
  if (value === undefined || value === null || value === "") return undefined;
  if (typeof value !== "string") {
    errors.push(`${field}_invalid`);
    return undefined;
  }
  const trimmed = value.trim();
  if (!trimmed) return undefined;
  if (trimmed.length > max) {
    errors.push(`${field}_too_long`);
    return undefined;
  }
  return trimmed;
}

/**
 * Validate a capture form payload. Unknown fields are dropped, never forwarded.
 * @param {unknown} input
 * @param {{ turnstileBypass?: boolean }} [options]
 * @returns {{ ok: true, value: Record<string, unknown>, turnstileToken?: string } | { ok: false, errors: string[] }}
 */
export function validateCapturePayload(input, options = {}) {
  const turnstileBypass = options.turnstileBypass === true;
  if (!input || typeof input !== "object" || Array.isArray(input)) {
    return { ok: false, errors: ["payload_not_object"] };
  }
  const source = /** @type {Record<string, unknown>} */ (input);
  const errors = [];
  const value = {};

  const formId = typeof source.form_id === "string" ? source.form_id.trim() : "";
  if (!FORM_ID_RE.test(formId)) errors.push("form_id_invalid");
  else value.form_id = formId;

  const email = optionalString(source.email, "email", LIMITS.email, errors);
  if (email !== undefined) {
    if (!EMAIL_RE.test(email)) errors.push("email_invalid");
    else value.email = email.toLowerCase();
  }

  const phone = optionalString(source.phone, "phone", LIMITS.phone, errors);
  if (phone !== undefined) {
    if (!PHONE_RE.test(phone)) errors.push("phone_invalid");
    else value.phone = phone;
  }
  if (!value.email && !value.phone) errors.push("email_or_phone_required");

  const name = optionalString(source.name, "name", LIMITS.name, errors);
  if (name !== undefined) value.name = name;

  const company = optionalString(source.company, "company", LIMITS.company, errors);
  if (company !== undefined) value.company = company;

  const message = optionalString(source.message, "message", LIMITS.message, errors);
  if (message !== undefined) value.message = message;

  value.consent = source.consent === true;

  const sourceUrl = optionalString(source.source_url, "source_url", LIMITS.source_url, errors);
  if (sourceUrl !== undefined) {
    if (!SOURCE_URL_RE.test(sourceUrl)) errors.push("source_url_invalid");
    else value.source_url = sourceUrl;
  }

  const token = optionalString(source.turnstile_token, "turnstile_token", LIMITS.turnstile_token, errors);
  if (!turnstileBypass && token === undefined) errors.push("turnstile_token_required");

  if (errors.length) return { ok: false, errors };
  return { ok: true, value, turnstileToken: token };
}

/**
 * Shape the single Queue message for a validated capture. Deliberately carries
 * no IP, no user-agent and no Turnstile token.
 * @param {Record<string, unknown>} value validated payload
 * @param {{ id: string, receivedAt: string }} meta
 * @returns {{ v: 1, id: string, form_id: string, received_at: string, fields: Record<string, unknown> }}
 */
export function buildQueueMessage(value, meta) {
  const fields = {};
  for (const key of ["email", "phone", "name", "company", "message"]) {
    if (typeof value[key] === "string") fields[key] = value[key];
  }
  fields.consent = value.consent === true;
  if (typeof value.source_url === "string") fields.source_url = value.source_url;

  return {
    v: 1,
    id: meta.id,
    form_id: value.form_id,
    received_at: meta.receivedAt,
    fields,
  };
}

