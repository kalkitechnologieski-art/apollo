// kalki-edge worker: only invoked for /api/edge/* and /go/* (see wrangler.jsonc
// `assets.run_worker_first`). Everything else is served by Workers Static Assets.
import { codeFromPath, validateShortCode } from "../lib/shortlink.mjs";
import {
  MAX_CAPTURE_BYTES,
  buildQueueMessage,
  byteLength,
  parseJsonObject,
  validateCapturePayload,
} from "../lib/capture.mjs";
import {
  AI_DEFAULT_DAILY_CAP,
  AI_DEFAULT_RATE_LIMIT_PER_HOUR,
  AI_MAX_BODY_BYTES,
  budgetCheck,
  constantTimeEqual,
  estimateNeurons,
  parseModelAllowlist,
  parsePositiveNumber,
  requestText,
  sha256HexAsync,
  utcDayKey,
  utcHourKey,
  validateAiChatPayload,
} from "../lib/ai.mjs";
import { handleQueue } from "../queue/consumer";

const SERVICE = "kalki-edge";
const TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify";
const TURNSTILE_TIMEOUT_MS = 5_000;

function json(data: unknown, status = 200, headers: HeadersInit = {}): Response {
  const h = new Headers(headers);
  h.set("content-type", "application/json; charset=utf-8");
  h.set("cache-control", "no-store");
  return new Response(JSON.stringify(data), { status, headers: h });
}

function plain(body: string, status = 200, headers: HeadersInit = {}): Response {
  const h = new Headers(headers);
  h.set("content-type", "text/plain; charset=utf-8");
  h.set("cache-control", "no-store");
  return new Response(body, { status, headers: h });
}

function normalizePath(pathname: string): string {
  return pathname.length > 1 && pathname.endsWith("/") ? pathname.slice(0, -1) : pathname;
}

// --- CORS -------------------------------------------------------------------
// Only browser origins listed in CAPTURE_ALLOWED_ORIGINS get CORS headers.
// Empty allowlist = same-origin only (no CORS headers emitted).
function allowedOrigins(env: Env): string[] {
  return (env.CAPTURE_ALLOWED_ORIGINS ?? "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean);
}

function originAllowed(origin: string | null, env: Env): boolean {
  if (!origin) return true; // non-browser client or same-origin: no CORS surface
  const allowed = allowedOrigins(env);
  return allowed.includes("*") || allowed.includes(origin);
}

function corsHeaders(origin: string | null, env: Env): Record<string, string> {
  if (!origin || !originAllowed(origin, env)) return {};
  return {
    "access-control-allow-origin": origin,
    "access-control-allow-methods": "POST, OPTIONS",
    "access-control-allow-headers": "content-type",
    "access-control-max-age": "86400",
    vary: "origin",
  };
}

// --- /api/edge/health -------------------------------------------------------
function handleHealth(request: Request, env: Env): Response {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return json({ ok: false, error: "method_not_allowed" }, 405, { allow: "GET, HEAD" });
  }
  // Presence only: no secrets, no network calls, near-zero CPU.
  return json({
    ok: true,
    service: SERVICE,
    time: new Date().toISOString(),
    bindings: {
      assets: Boolean(env.ASSETS),
      kv: Boolean(env.MAP_CACHE),
      d1: Boolean(env.EDGE_DB),
      r2: Boolean(env.ARCHIVE),
      queue: Boolean(env.CAPTURE_Q),
      ai: Boolean(env.AI),
    },
  });
}

// --- /go/:code ---------------------------------------------------------------
async function handleGo(request: Request, env: Env, url: URL, ctx: ExecutionContext): Promise<Response> {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return plain("Method not allowed", 405, { allow: "GET, HEAD" });
  }
  const rawCode = codeFromPath(url.pathname);
  const checked = rawCode === null ? { ok: false as const, reason: "missing" } : validateShortCode(rawCode);
  if (!checked.ok) return plain("Not found", 404);

  if (!env.EDGE_DB) return plain("Shortlinks are not configured", 503);

  const row = await env.EDGE_DB.prepare(
    "SELECT target_url FROM shortlinks WHERE code = ?1 AND (expires_at IS NULL OR expires_at > datetime('now'))",
  )
    .bind(checked.code)
    .first<{ target_url: string }>();

  // Only http(s) targets are redirectable; rows are admin-managed but defensive.
  if (!row || typeof row.target_url !== "string" || !/^https?:\/\//i.test(row.target_url)) {
    return plain("Not found", 404);
  }

  // Click counting is best-effort and never blocks the redirect.
  ctx.waitUntil(
    env.EDGE_DB.prepare("UPDATE shortlinks SET clicks = clicks + 1, last_click_at = datetime('now') WHERE code = ?1")
      .bind(checked.code)
      .run()
      .catch(() => undefined),
  );

  // 301 per spec; no-store keeps targets correctable (browsers may still cache 301s).
  return new Response(null, {
    status: 301,
    headers: { location: row.target_url, "cache-control": "no-store" },
  });
}

// --- Turnstile ---------------------------------------------------------------
function turnstileBypassEnabled(env: Env): boolean {
  const value = (env.TURNSTILE_BYPASS ?? "").toLowerCase();
  // Offline/dev escape hatch only; wrangler.jsonc ships "false".
  return value === "true" || value === "1";
}

async function verifyTurnstile(env: Env, token: string | undefined, remoteIp: string | null): Promise<boolean> {
  if (turnstileBypassEnabled(env)) return true;
  if (!env.TURNSTILE_SECRET_KEY || !token) return false;

  const form = new URLSearchParams();
  form.set("secret", env.TURNSTILE_SECRET_KEY);
  form.set("response", token);
  if (remoteIp) form.set("remoteip", remoteIp);

  try {
    const res = await fetch(TURNSTILE_VERIFY_URL, {
      method: "POST",
      body: form,
      signal: AbortSignal.timeout(TURNSTILE_TIMEOUT_MS),
    });
    if (!res.ok) return false;
    const data = (await res.json()) as { success?: boolean };
    return data.success === true;
  } catch {
    return false; // fail closed; never echo the token or the error detail
  }
}

// --- /api/edge/capture -------------------------------------------------------
async function handleCapture(request: Request, env: Env): Promise<Response> {
  const origin = request.headers.get("Origin");
  const cors = corsHeaders(origin, env);

  if (request.method === "OPTIONS") {
    return new Response(null, { status: 204, headers: cors });
  }
  if (request.method !== "POST") {
    return json({ ok: false, error: "method_not_allowed" }, 405, { ...cors, allow: "POST, OPTIONS" });
  }
  if (!originAllowed(origin, env)) {
    return json({ ok: false, error: "origin_not_allowed" }, 403, cors);
  }

  const contentType = (request.headers.get("content-type") ?? "").toLowerCase();
  if (!contentType.includes("application/json")) {
    return json({ ok: false, error: "expected_json" }, 415, cors);
  }

  const declaredLength = Number(request.headers.get("content-length") ?? "0");
  if (Number.isFinite(declaredLength) && declaredLength > MAX_CAPTURE_BYTES) {
    return json({ ok: false, error: "payload_too_large" }, 413, cors);
  }

  const raw = await request.text();
  if (byteLength(raw) > MAX_CAPTURE_BYTES) {
    return json({ ok: false, error: "payload_too_large" }, 413, cors);
  }

  const parsed = parseJsonObject(raw);
  if (!parsed.ok) {
    return json({ ok: false, error: parsed.reason }, 400, cors);
  }

  const validated = validateCapturePayload(parsed.value, { turnstileBypass: turnstileBypassEnabled(env) });
  if (!validated.ok) {
    return json({ ok: false, error: "invalid_payload", fields: validated.errors }, 400, cors);
  }

  const turnstileOk = await verifyTurnstile(
    env,
    validated.turnstileToken,
    request.headers.get("CF-Connecting-IP"),
  );
  if (!turnstileOk) {
    return json({ ok: false, error: "turnstile_failed" }, 403, cors);
  }

  if (!env.CAPTURE_Q) {
    return json({ ok: false, error: "queue_not_configured" }, 503, cors);
  }

  const message = buildQueueMessage(validated.value, {
    id: crypto.randomUUID(),
    receivedAt: new Date().toISOString(),
  });
  await env.CAPTURE_Q.send(message);

  // Never log the payload: it carries PII. The id is enough to trace a submission.
  return json({ ok: true, id: message.id }, 202, cors);
}

// --- /api/edge/ai/chat -------------------------------------------------------
// GET: budget/models status (no model call, no cost).
// POST: one chat completion under a hard daily neuron budget.
const AI_BUDGET_TTL_SECONDS = 172_800; // 2 days; yesterday's key expires by itself
const AI_RATE_TTL_SECONDS = 3_600;

function aiConfig(env: Env) {
  const allowlist = parseModelAllowlist(env.AI_MODEL_ALLOWLIST);
  return {
    allowlist,
    dailyCap: parsePositiveNumber(env.AI_DAILY_NEURON_CAP, AI_DEFAULT_DAILY_CAP),
    rateLimitPerHour: parsePositiveNumber(env.AI_RATE_LIMIT_PER_HOUR, AI_DEFAULT_RATE_LIMIT_PER_HOUR),
  };
}

async function readBudgetUsed(env: Env, day: string): Promise<number> {
  const raw = await env.MAP_CACHE.get(`ai:neurons:${day}`);
  const value = Number(raw ?? 0);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

async function handleAiStatus(request: Request, env: Env): Promise<Response> {
  const config = aiConfig(env);
  const day = utcDayKey(new Date());
  const used = await readBudgetUsed(env, day);
  return json({
    ok: true,
    endpoint: "/api/edge/ai/chat",
    models: config.allowlist,
    default_model: config.allowlist[0],
    budget: { day, used, cap: config.dailyCap, remaining: Math.max(0, config.dailyCap - used) },
    rate_limit: { per_hour: config.rateLimitPerHour, mode: env.AI_SHARED_SECRET ? "shared_secret" : "ip" },
    max_body_bytes: AI_MAX_BODY_BYTES,
    method: request.method,
  });
}

async function handleAiChat(request: Request, env: Env): Promise<Response> {
  if (!env.AI) return json({ ok: false, error: "ai_not_configured" }, 503);
  const config = aiConfig(env);

  // Optional shared secret. When set, it replaces the per-IP rate limit.
  if (env.AI_SHARED_SECRET) {
    const provided = request.headers.get("x-ai-secret") ?? "";
    if (!constantTimeEqual(provided, env.AI_SHARED_SECRET)) {
      return json({ ok: false, error: "unauthorized" }, 401);
    }
  }

  const contentType = (request.headers.get("content-type") ?? "").toLowerCase();
  if (!contentType.includes("application/json")) return json({ ok: false, error: "expected_json" }, 415);
  const declaredLength = Number(request.headers.get("content-length") ?? "0");
  if (Number.isFinite(declaredLength) && declaredLength > AI_MAX_BODY_BYTES) {
    return json({ ok: false, error: "payload_too_large" }, 413);
  }
  const raw = await request.text();
  if (byteLength(raw) > AI_MAX_BODY_BYTES) return json({ ok: false, error: "payload_too_large" }, 413);
  const parsed = parseJsonObject(raw);
  if (!parsed.ok) return json({ ok: false, error: parsed.reason }, 400);

  const validated = validateAiChatPayload(parsed.value, { allowlist: config.allowlist });
  if (!validated.ok) return json({ ok: false, error: "invalid_payload", fields: validated.errors }, 400);

  const now = new Date();
  const day = utcDayKey(now);

  // IP rate limit (KV counter, hashed IP - the raw address never reaches KV).
  if (!env.AI_SHARED_SECRET) {
    const ipHash = await sha256HexAsync(request.headers.get("CF-Connecting-IP") ?? "unknown");
    const window = utcHourKey(now);
    const rateKey = `ai:rl:${ipHash}:${window}`;
    const countRaw = await env.MAP_CACHE.get(rateKey);
    const count = Number(countRaw ?? 0) || 0;
    if (count >= config.rateLimitPerHour) {
      return json({ ok: false, error: "rate_limited", limit: config.rateLimitPerHour, window }, 429);
    }
    await env.MAP_CACHE.put(rateKey, String(count + 1), { expirationTtl: AI_RATE_TTL_SECONDS });
  }

  // Daily neuron budget: reserve the estimate BEFORE the call so the cap holds.
  const estimate = estimateNeurons({
    inputText: requestText(validated.value),
    maxTokens: validated.value.max_tokens,
    neuronsPerToken: Number(env.AI_NEURONS_PER_TOKEN),
  });
  const budgetKey = `ai:neurons:${day}`;
  const used = await readBudgetUsed(env, day);
  const check = budgetCheck({ used, estimate, cap: config.dailyCap });
  if (!check.allowed) {
    return json({ ok: false, error: "ai_budget_exhausted", day, used: check.used, cap: check.cap, remaining: check.remaining }, 429);
  }
  const reserved = check.used + estimate;
  await env.MAP_CACHE.put(budgetKey, String(reserved), { expirationTtl: AI_BUDGET_TTL_SECONDS });

  const inputs = validated.value.messages
    ? { messages: validated.value.messages, max_tokens: validated.value.max_tokens }
    : { prompt: validated.value.prompt, max_tokens: validated.value.max_tokens };

  let output: unknown;
  try {
    output = await env.AI.run(validated.value.model, inputs);
  } catch {
    // Refund the reservation on failure (best effort; KV is eventually consistent).
    await env.MAP_CACHE.put(budgetKey, String(check.used), { expirationTtl: AI_BUDGET_TTL_SECONDS }).catch(() => undefined);
    return json({ ok: false, error: "ai_upstream_error" }, 502);
  }

  const usage = (output as { usage?: { neurons?: number; prompt_tokens?: number; completion_tokens?: number } })?.usage;
  const actualNeurons = typeof usage?.neurons === "number" && Number.isFinite(usage.neurons) ? usage.neurons : null;
  // Correct upward only: the reservation is a floor, so the cap is never overspent.
  if (actualNeurons !== null && actualNeurons > estimate) {
    await env.MAP_CACHE
      .put(budgetKey, String(check.used + actualNeurons), { expirationTtl: AI_BUDGET_TTL_SECONDS })
      .catch(() => undefined);
  }

  const responseText = (output as { response?: unknown })?.response;
  const text = typeof responseText === "string" ? responseText : null;
  return json({
    ok: true,
    model: validated.value.model,
    response: text,
    ...(text === null ? { result: output } : {}),
    usage: usage
      ? { neurons: actualNeurons, prompt_tokens: usage.prompt_tokens ?? null, completion_tokens: usage.completion_tokens ?? null }
      : null,
    budget: {
      day,
      used: Math.round((check.used + Math.max(estimate, actualNeurons ?? 0)) * 1000) / 1000,
      cap: check.cap,
    },
  });
}

// --- entrypoint -------------------------------------------------------------
export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    const path = normalizePath(url.pathname);

    if (path === "/api/edge/health") return handleHealth(request, env);
    if (path === "/api/edge/capture") return handleCapture(request, env);
    if (path === "/api/edge/ai/chat") {
      if (request.method === "GET" || request.method === "HEAD") return handleAiStatus(request, env);
      if (request.method === "POST") return handleAiChat(request, env);
      return json({ ok: false, error: "method_not_allowed" }, 405, { allow: "GET, POST" });
    }
    if (path === "/go" || path.startsWith("/go/")) return handleGo(request, env, url, ctx);

    return json({ ok: false, error: "not_found" }, 404);
  },
  queue: handleQueue,
};

