// Minimal structural types for the Workers bindings this edge layer uses.
// Deliberately dependency-free: no @cloudflare/workers-types install needed,
// and `wrangler types` can replace this file later if desired.

interface KVNamespace {
  get(key: string): Promise<string | null>;
  put(key: string, value: string | ArrayBuffer | ReadableStream, options?: { metadata?: unknown; expirationTtl?: number }): Promise<void>;
}

interface D1Result<T = unknown> {
  success: boolean;
  results?: T[];
  meta?: Record<string, unknown>;
}

interface D1PreparedStatement {
  bind(...values: unknown[]): D1PreparedStatement;
  first<T = unknown>(column?: string): Promise<T | null>;
  run(): Promise<D1Result>;
  all<T = unknown>(): Promise<D1Result<T>>;
}

interface D1Database {
  prepare(query: string): D1PreparedStatement;
}

interface R2Bucket {
  put(key: string, value: ArrayBuffer | ReadableStream | string): Promise<unknown>;
  get(key: string): Promise<unknown>;
  head(key: string): Promise<unknown>;
}

interface Queue<T> {
  send(message: T): Promise<void>;
  sendBatch(messages: Iterable<{ body: T }>): Promise<void>;
}

interface Fetcher {
  fetch(input: Request): Promise<Response>;
}

interface Ai {
  run(model: string, inputs: Record<string, unknown>, options?: Record<string, unknown>): Promise<unknown>;
}

interface Message<T> {
  id: string;
  timestamp: Date;
  body: T;
  attempts: number;
  ack(): void;
  retry(options?: { delaySeconds?: number }): void;
}

interface MessageBatch<T> {
  queue: string;
  messages: Message<T>[];
  ackAll(): void;
  retryAll(options?: { delaySeconds?: number }): void;
}

interface ExecutionContext {
  waitUntil(promise: Promise<unknown>): void;
  passThroughOnException(): void;
}

// Shape produced by lib/capture.mjs `buildQueueMessage`. Keep in sync with it;
// the runtime shape is covered by the node test suite.
interface CaptureQueueMessage {
  v: 1;
  id: string;
  form_id: string;
  received_at: string;
  fields: {
    email?: string;
    phone?: string;
    name?: string;
    company?: string;
    message?: string;
    consent: boolean;
    source_url?: string;
  };
}

interface Env {
  ASSETS: Fetcher;
  MAP_CACHE: KVNamespace;
  EDGE_DB: D1Database;
  ARCHIVE: R2Bucket;
  CAPTURE_Q: Queue<CaptureQueueMessage>;
  AI: Ai;
  ENVIRONMENT: string;
  TURNSTILE_BYPASS: string;
  TURNSTILE_SECRET_KEY?: string;
  CAPTURE_ALLOWED_ORIGINS: string;
  VPS_INGEST_URL: string;
  VPS_INGEST_TOKEN?: string;
  AI_DAILY_NEURON_CAP?: string;
  AI_MODEL_ALLOWLIST?: string;
  AI_NEURONS_PER_TOKEN?: string;
  AI_RATE_LIMIT_PER_HOUR?: string;
  AI_SHARED_SECRET?: string;
}

