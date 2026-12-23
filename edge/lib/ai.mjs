/**
 * Pure AI-chat helpers shared by the Worker and the Node test suite.
 * Validation, token/neuron estimation, budget math, UTC window keys.
 * Nothing here logs or stores prompt content.
 */

/** Hard cap for an AI chat request body (bytes of raw JSON). */
export const AI_MAX_BODY_BYTES = 8 * 1024;

/** Verified available on the kalki account (2026-12-23) and cheap per neuron. */
export const AI_DEFAULT_MODEL = "@cf/ibm-granite/granite-4.0-h-micro";

/** Owner playbook mandates 8k/day even though the plan grants 10k. */
export const AI_DEFAULT_DAILY_CAP = 8000;

export const AI_DEFAULT_MAX_TOKENS = 256;
export const AI_MAX_TOKENS_CAP = 512;
export const AI_MAX_PROMPT_CHARS = 4000;
export const AI_MAX_MESSAGES = 20;
export const AI_DEFAULT_RATE_LIMIT_PER_HOUR = 20;

/**
 * Conservative neurons-per-token factor used to reserve budget before a call.
 * The live API reports real `usage.neurons`; the reservation is corrected
 * upwards after the call when the real cost is higher.
 */
export const AI_DEFAULT_NEURONS_PER_TOKEN = 0.1;

const ROLES = new Set(["system", "user", "assistant"]);

/**
 * Comma-separated env value -> allowlist. Falls back to the verified default.
 * @param {string | undefined} value
 * @returns {string[]}
 */
export function parseModelAllowlist(value) {
  const list = (value ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  return list.length ? list : [AI_DEFAULT_MODEL];
}

/**
 * @param {unknown} raw
 * @param {number} fallback
 * @returns {number}
 */
export function parsePositiveNumber(raw, fallback) {
  const value = Number(raw);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

/**
 * Rough token estimate: ~4 characters per token.
 * @param {string} text
 * @returns {number}
 */
export function estimateTokens(text) {
  return Math.max(1, Math.ceil(String(text ?? "").length / 4));
}

/**
 * Concatenated text of a validated payload, used only for estimation.
 * @param {{ prompt?: string, messages?: Array<{ role: string, content: string }> }} value
 * @returns {string}
 */
export function requestText(value) {
  if (typeof value.prompt === "string") return value.prompt;
  return (value.messages ?? []).map((message) => `${message.role}: ${message.content}`).join("\n");
}

/**
 * Estimated neuron cost for one request (input + reserved output tokens).
 * @param {{ inputText: string, maxTokens: number, neuronsPerToken?: number }} input
 * @returns {number}
 */
export function estimateNeurons({ inputText, maxTokens, neuronsPerToken = AI_DEFAULT_NEURONS_PER_TOKEN }) {
  const perToken = Number.isFinite(neuronsPerToken) && neuronsPerToken > 0 ? neuronsPerToken : AI_DEFAULT_NEURONS_PER_TOKEN;
  const output = Number.isInteger(maxTokens) && maxTokens > 0 ? maxTokens : AI_DEFAULT_MAX_TOKENS;
  return Math.max(1, Math.ceil((estimateTokens(inputText) + output) * perToken));
}

/**
 * UTC day key, e.g. "20261223" - the KV budget key suffix.
 * @param {Date} date
 * @returns {string}
 */
export function utcDayKey(date) {
  return date.toISOString().slice(0, 10).replace(/-/g, "");
}

/**
 * UTC hour key, e.g. "2026122316" - the KV rate-limit key suffix.
 * @param {Date} date
 * @returns {string}
 */
export function utcHourKey(date) {
  return date.toISOString().slice(0, 13).replace(/[-T]/g, "");
}

/**
 * Daily budget decision. Exhausted when the reservation would exceed the cap.
 * @param {{ used: number, estimate: number, cap: number }} input
 * @returns {{ allowed: boolean, used: number, cap: number, remaining: number }}
 */
export function budgetCheck({ used, estimate, cap }) {
  const spent = Number.isFinite(used) && used > 0 ? used : 0;
  const limit = Number.isFinite(cap) && cap > 0 ? cap : AI_DEFAULT_DAILY_CAP;
  const requested = Math.max(1, Math.ceil(Number.isFinite(estimate) ? estimate : 1));
  if (spent + requested > limit) {
    return { allowed: false, used: spent, cap: limit, remaining: Math.max(0, limit - spent) };
  }
  return { allowed: true, used: spent, cap: limit, remaining: limit - spent - requested };
}

/**
 * Length-independent string comparison for the optional shared secret.
 * @param {string} a
 * @param {string} b
 * @returns {boolean}
 */
export function constantTimeEqual(a, b) {
  const left = String(a ?? "");
  const right = String(b ?? "");
  let diff = left.length ^ right.length;
  const length = Math.max(left.length, right.length);
  for (let i = 0; i < length; i++) {
    diff |= (left.charCodeAt(i) || 0) ^ (right.charCodeAt(i) || 0);
  }
  return diff === 0;
}

/**
 * SHA-256 hex digest via WebCrypto (Workers and Node >= 20 both expose it).
 * Used to hash client IPs before they touch KV - raw IPs are never stored.
 * @param {string} value
 * @returns {Promise<string>}
 */
export async function sha256HexAsync(value) {
  const bytes = new TextEncoder().encode(String(value));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/**
 * Normalize the text out of the different Workers AI output shapes:
 * `{ response }`, chat completions (`choices[0].message.content`) and
 * text completions (`choices[0].text`).
 * @param {unknown} output
 * @returns {string | null}
 */
export function extractAiText(output) {
  if (!output || typeof output !== "object") return null;
  const record = /** @type {{ response?: unknown, choices?: Array<{ text?: unknown, message?: { content?: unknown } }> }} */ (output);
  if (typeof record.response === "string") return record.response;
  const choice = Array.isArray(record.choices) ? record.choices[0] : undefined;
  if (choice) {
    if (typeof choice.message?.content === "string") return choice.message.content;
    if (typeof choice.text === "string") return choice.text;
  }
  return null;
}

/**
 * @param {unknown} messages
 * @param {string[]} errors
 * @returns {Array<{ role: string, content: string }> | undefined}
 */
function validateMessages(messages, errors) {
  if (!Array.isArray(messages) || messages.length < 1 || messages.length > AI_MAX_MESSAGES) {
    errors.push("messages_invalid");
    return undefined;
  }
  const clean = [];
  for (const message of messages) {
    if (!message || typeof message !== "object") {
      errors.push("messages_invalid");
      return undefined;
    }
    const role = message.role;
    const content = message.content;
    if (!ROLES.has(role)) {
      errors.push("messages_role_invalid");
      return undefined;
    }
    if (typeof content !== "string" || !content.trim() || content.length > AI_MAX_PROMPT_CHARS) {
      errors.push("messages_content_invalid");
      return undefined;
    }
    clean.push({ role, content: content.trim() });
  }
  return clean;
}

/**
 * Strict validation of the /api/edge/ai/chat body. Unknown fields are dropped.
 * @param {unknown} input
 * @param {{ allowlist?: string[] }} [options]
 * @returns {{ ok: true, value: { model: string, max_tokens: number, prompt?: string, messages?: Array<{ role: string, content: string }> } } | { ok: false, errors: string[] }}
 */
export function validateAiChatPayload(input, options = {}) {
  const allowlist = Array.isArray(options.allowlist) && options.allowlist.length ? options.allowlist : [AI_DEFAULT_MODEL];
  if (!input || typeof input !== "object" || Array.isArray(input)) {
    return { ok: false, errors: ["payload_not_object"] };
  }
  const source = /** @type {Record<string, unknown>} */ (input);
  const errors = [];
  const value = {};

  const model = source.model === undefined ? allowlist[0] : source.model;
  if (typeof model !== "string" || !allowlist.includes(model)) errors.push("model_not_allowed");
  else value.model = model;

  const maxTokens = source.max_tokens === undefined ? AI_DEFAULT_MAX_TOKENS : source.max_tokens;
  if (!Number.isInteger(maxTokens) || maxTokens < 1 || maxTokens > AI_MAX_TOKENS_CAP) {
    errors.push("max_tokens_invalid");
  } else {
    value.max_tokens = maxTokens;
  }

  const hasPrompt = source.prompt !== undefined;
  const hasMessages = source.messages !== undefined;
  if (hasPrompt === hasMessages) errors.push("prompt_or_messages_required");

  if (hasPrompt) {
    if (typeof source.prompt !== "string" || !source.prompt.trim()) errors.push("prompt_invalid");
    else if (source.prompt.length > AI_MAX_PROMPT_CHARS) errors.push("prompt_too_long");
    else value.prompt = source.prompt.trim();
  }
  if (hasMessages) {
    const messages = validateMessages(source.messages, errors);
    if (messages) value.messages = messages;
  }

  if (errors.length) return { ok: false, errors };
  return { ok: true, value };
}

