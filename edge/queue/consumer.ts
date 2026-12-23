// Queue consumer for kalki-capture: batches up to 100 capture messages,
// stages them in D1, then forwards the batch to the VPS ingest API once.
// Retry/backoff on 408/425/429/5xx/network; permanent 4xx goes to `dead` and is acked.
// Dry-run (stage + ack) when VPS_INGEST_URL is not configured.
import type {} from "../worker/bindings";

const FORWARD_TIMEOUT_MS = 10_000;
const BASE_BACKOFF_SECONDS = 30;
const MAX_BACKOFF_SECONDS = 1_800;

type ForwardOutcome =
  | { kind: "ok" }
  | { kind: "permanent"; status: number }
  | { kind: "retry"; reason: string };

function logEvent(event: Record<string, unknown>): void {
  // Structured, PII-free logs only: ids/statuses/counts, never field values.
  console.log(JSON.stringify({ event: "capture_queue", ...event }));
}

function isForwardable(body: unknown): body is CaptureQueueMessage {
  if (!body || typeof body !== "object") return false;
  const message = body as CaptureQueueMessage;
  return (
    message.v === 1 &&
    typeof message.id === "string" &&
    message.id.length > 0 &&
    typeof message.form_id === "string" &&
    message.form_id.length > 0 &&
    typeof message.received_at === "string" &&
    Boolean(message.fields) &&
    typeof message.fields === "object"
  );
}

function backoffSeconds(attempts: number): number {
  const n = Math.max(1, Math.min(Number.isFinite(attempts) ? attempts : 1, 16));
  return Math.min(BASE_BACKOFF_SECONDS * 2 ** (n - 1), MAX_BACKOFF_SECONDS);
}

async function stageMessage(env: Env, message: CaptureQueueMessage): Promise<void> {
  if (!env.EDGE_DB) return;
  try {
    await env.EDGE_DB.prepare(
      `INSERT INTO capture_staging (id, form_id, received_at, payload_json, status)
       VALUES (?1, ?2, ?3, ?4, 'pending')
       ON CONFLICT(id) DO NOTHING`,
    )
      .bind(message.id, message.form_id, message.received_at, JSON.stringify(message))
      .run();
  } catch {
    // Staging is best-effort: a failure must not drop the capture itself.
    logEvent({ op: "stage", result: "error", id: message.id });
  }
}

async function markStatus(env: Env, ids: string[], status: string, lastError?: string): Promise<void> {
  if (!env.EDGE_DB) return;
  for (const id of ids) {
    try {
      if (status === "forwarded") {
        await env.EDGE_DB.prepare(
          "UPDATE capture_staging SET status = 'forwarded', attempts = attempts + 1, forwarded_at = datetime('now') WHERE id = ?1",
        ).bind(id).run();
      } else {
        await env.EDGE_DB.prepare(
          "UPDATE capture_staging SET status = ?2, attempts = attempts + 1, last_error = ?3 WHERE id = ?1",
        ).bind(id, status, lastError ?? null).run();
      }
    } catch {
      logEvent({ op: "mark", result: "error", id, status });
    }
  }
}

async function forwardBatch(env: Env, messages: CaptureQueueMessage[]): Promise<ForwardOutcome> {
  const headers = new Headers({ "content-type": "application/json", "user-agent": "kalki-edge-queue/1" });
  if (env.VPS_INGEST_TOKEN) headers.set("authorization", `Bearer ${env.VPS_INGEST_TOKEN}`);
  try {
    const res = await fetch(env.VPS_INGEST_URL, {
      method: "POST",
      headers,
      body: JSON.stringify({ v: 1, messages }),
      signal: AbortSignal.timeout(FORWARD_TIMEOUT_MS),
    });
    if (res.ok) return { kind: "ok" };
    if (res.status === 408 || res.status === 425 || res.status === 429 || res.status >= 500) {
      return { kind: "retry", reason: `http_${res.status}` };
    }
    return { kind: "permanent", status: res.status };
  } catch {
    return { kind: "retry", reason: "network_error" };
  }
}

export async function handleQueue(
  batch: MessageBatch<CaptureQueueMessage>,
  env: Env,
  _ctx: ExecutionContext,
): Promise<void> {
  const valid = batch.messages.filter((message) => isForwardable(message.body));

  // Malformed messages can never be forwarded: ack them so they do not loop.
  for (const message of batch.messages) {
    if (!isForwardable(message.body)) message.ack();
  }
  if (valid.length === 0) return;

  for (const message of valid) await stageMessage(env, message.body);

  if (!env.VPS_INGEST_URL) {
    await markStatus(env, valid.map((message) => message.body.id), "dry_run");
    for (const message of valid) message.ack();
    logEvent({ op: "forward", result: "dry_run", messages: valid.length });
    return;
  }

  const outcome = await forwardBatch(env, valid.map((message) => message.body));

  if (outcome.kind === "ok") {
    await markStatus(env, valid.map((message) => message.body.id), "forwarded");
    for (const message of valid) message.ack();
    logEvent({ op: "forward", result: "ok", messages: valid.length });
    return;
  }

  if (outcome.kind === "permanent") {
    await markStatus(env, valid.map((message) => message.body.id), "dead", `http_${outcome.status}`);
    for (const message of valid) message.ack();
    logEvent({ op: "forward", result: "dead", messages: valid.length, status: outcome.status });
    return;
  }

  const maxAttempts = Math.max(...valid.map((message) => message.attempts || 1));
  const delaySeconds = backoffSeconds(maxAttempts);
  await markStatus(env, valid.map((message) => message.body.id), "failed", outcome.reason);
  for (const message of valid) message.retry({ delaySeconds });
  logEvent({ op: "forward", result: "retry", messages: valid.length, reason: outcome.reason, delaySeconds });
}

