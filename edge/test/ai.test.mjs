import { test } from "node:test";
import assert from "node:assert/strict";
import {
  AI_DEFAULT_DAILY_CAP,
  AI_DEFAULT_MODEL,
  AI_MAX_BODY_BYTES,
  AI_MAX_TOKENS_CAP,
  budgetCheck,
  constantTimeEqual,
  estimateNeurons,
  estimateTokens,
  extractAiText,
  parseModelAllowlist,
  parsePositiveNumber,
  requestText,
  sha256HexAsync,
  utcDayKey,
  utcHourKey,
  validateAiChatPayload,
} from "../lib/ai.mjs";

const allowlist = [AI_DEFAULT_MODEL, "@cf/meta/llama-4-scout-17b-16e-instruct"];

test("ai: body cap matches the 8 KiB requirement", () => {
  assert.equal(AI_MAX_BODY_BYTES, 8192);
});

test("ai: allowlist parses env values and falls back to the default model", () => {
  assert.deepEqual(parseModelAllowlist("a, b ,,c"), ["a", "b", "c"]);
  assert.deepEqual(parseModelAllowlist(""), [AI_DEFAULT_MODEL]);
  assert.deepEqual(parseModelAllowlist(undefined), [AI_DEFAULT_MODEL]);
});

test("ai: valid prompt payload uses the default model and max_tokens", () => {
  const result = validateAiChatPayload({ prompt: "hello" }, { allowlist });
  assert.equal(result.ok, true);
  assert.equal(result.value.model, AI_DEFAULT_MODEL);
  assert.equal(result.value.max_tokens, 256);
  assert.equal(result.value.prompt, "hello");
});

test("ai: valid messages payload keeps roles and drops unknown fields", () => {
  const result = validateAiChatPayload(
    {
      model: allowlist[1],
      max_tokens: 64,
      messages: [
        { role: "system", content: "be brief" },
        { role: "user", content: "hi", injected: true },
      ],
      evil: "x",
    },
    { allowlist },
  );
  assert.equal(result.ok, true);
  assert.equal(result.value.model, allowlist[1]);
  assert.deepEqual(result.value.messages, [
    { role: "system", content: "be brief" },
    { role: "user", content: "hi" },
  ]);
  assert.equal(result.value.evil, undefined);
});

test("ai: rejects models outside the allowlist", () => {
  const result = validateAiChatPayload({ prompt: "hi", model: "@cf/evil/model" }, { allowlist });
  assert.equal(result.ok, false);
  assert.ok(result.errors.includes("model_not_allowed"));
});

test("ai: requires exactly one of prompt or messages", () => {
  assert.ok(validateAiChatPayload({}, { allowlist }).errors.includes("prompt_or_messages_required"));
  const both = validateAiChatPayload({ prompt: "a", messages: [{ role: "user", content: "b" }] }, { allowlist });
  assert.ok(both.errors.includes("prompt_or_messages_required"));
});

test("ai: rejects bad max_tokens, prompts and message shapes", () => {
  assert.ok(validateAiChatPayload({ prompt: "hi", max_tokens: 0 }, { allowlist }).errors.includes("max_tokens_invalid"));
  assert.ok(validateAiChatPayload({ prompt: "hi", max_tokens: AI_MAX_TOKENS_CAP + 1 }, { allowlist }).errors.includes("max_tokens_invalid"));
  assert.ok(validateAiChatPayload({ prompt: "hi", max_tokens: 2.5 }, { allowlist }).errors.includes("max_tokens_invalid"));
  assert.ok(validateAiChatPayload({ prompt: "" }, { allowlist }).errors.includes("prompt_invalid"));
  assert.ok(validateAiChatPayload({ prompt: "x".repeat(4001) }, { allowlist }).errors.includes("prompt_too_long"));
  assert.ok(validateAiChatPayload({ messages: [] }, { allowlist }).errors.includes("messages_invalid"));
  assert.ok(validateAiChatPayload({ messages: [{ role: "root", content: "x" }] }, { allowlist }).errors.includes("messages_role_invalid"));
  assert.ok(validateAiChatPayload({ messages: [{ role: "user", content: "" }] }, { allowlist }).errors.includes("messages_content_invalid"));
  assert.deepEqual(validateAiChatPayload([1], { allowlist }), { ok: false, errors: ["payload_not_object"] });
});

test("ai: token and neuron estimates are conservative and monotonic", () => {
  assert.equal(estimateTokens("abcd"), 1);
  assert.equal(estimateTokens("x".repeat(9)), 3);
  assert.equal(estimateTokens(""), 1);
  const small = estimateNeurons({ inputText: "hi", maxTokens: 32 });
  const big = estimateNeurons({ inputText: "hi".repeat(500), maxTokens: 256 });
  assert.ok(small >= 1);
  assert.ok(big > small);
  // lower per-token factor -> lower estimate
  assert.ok(estimateNeurons({ inputText: "hello world", maxTokens: 64, neuronsPerToken: 0.01 }) < estimateNeurons({ inputText: "hello world", maxTokens: 64, neuronsPerToken: 1 }));
});

test("ai: UTC day/hour keys are stable and lexicographically sortable", () => {
  const date = new Date("2026-12-23T16:05:09.123Z");
  assert.equal(utcDayKey(date), "20261223");
  assert.equal(utcHourKey(date), "2026122316");
  assert.ok(utcDayKey(new Date("2026-12-24T00:00:00Z")) > utcDayKey(date));
});

test("ai: budget check allows under the cap and blocks at/over it", () => {
  const cap = AI_DEFAULT_DAILY_CAP;
  assert.deepEqual(budgetCheck({ used: 0, estimate: 25, cap }), { allowed: true, used: 0, cap, remaining: cap - 25 });
  assert.equal(budgetCheck({ used: cap - 25, estimate: 25, cap }).allowed, true);
  assert.deepEqual(budgetCheck({ used: cap - 24, estimate: 25, cap }), { allowed: false, used: cap - 24, cap, remaining: 24 });
  assert.equal(budgetCheck({ used: cap, estimate: 1, cap }).allowed, false);
  // invalid inputs fall back safely
  assert.equal(budgetCheck({ used: Number.NaN, estimate: Number.NaN, cap: Number.NaN }).cap, AI_DEFAULT_DAILY_CAP);
  assert.equal(budgetCheck({ used: -5, estimate: 0, cap: 100 }).allowed, true);
});

test("ai: parsePositiveNumber keeps valid values and falls back otherwise", () => {
  assert.equal(parsePositiveNumber("42", 7), 42);
  assert.equal(parsePositiveNumber(0, 7), 7);
  assert.equal(parsePositiveNumber("abc", 7), 7);
  assert.equal(parsePositiveNumber(undefined, 7), 7);
});

test("ai: requestText flattens prompt and messages for estimation only", () => {
  assert.equal(requestText({ prompt: "hello" }), "hello");
  assert.equal(
    requestText({ messages: [{ role: "user", content: "a" }, { role: "assistant", content: "b" }] }),
    "user: a\nassistant: b",
  );
});

test("ai: constant-time comparison is correct for equal and unequal secrets", () => {
  assert.equal(constantTimeEqual("secret", "secret"), true);
  assert.equal(constantTimeEqual("secret", "secreT"), false);
  assert.equal(constantTimeEqual("secret", "secret-longer"), false);
  assert.equal(constantTimeEqual("", ""), true);
  assert.equal(constantTimeEqual(undefined, "x"), false);
});

test("ai: extractAiText normalizes the three Workers AI output shapes", () => {
  assert.equal(extractAiText({ response: "plain" }), "plain");
  assert.equal(extractAiText({ choices: [{ message: { content: "chat" } }] }), "chat");
  assert.equal(extractAiText({ choices: [{ text: " completion" }] }), " completion");
  assert.equal(extractAiText({ choices: [{ message: { content: "chat" }, text: "ignored" }] }), "chat");
  assert.equal(extractAiText({ usage: {} }), null);
  assert.equal(extractAiText(null), null);
  assert.equal(extractAiText("string"), null);
});

test("ai: sha256 of IPs matches the known vector", async () => {
  assert.equal(
    await sha256HexAsync("abc"),
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
  );
  assert.notEqual(await sha256HexAsync("1.2.3.4"), await sha256HexAsync("1.2.3.5"));
});

