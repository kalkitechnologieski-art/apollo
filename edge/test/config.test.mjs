import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// Strips // and /* */ comments that are outside JSON strings, so the JSONC
// config can be asserted as plain JSON in CI.
function stripJsonc(text) {
  let out = "";
  let inString = false;
  let escaped = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    const next = text[i + 1];
    if (inString) {
      out += ch;
      if (escaped) escaped = false;
      else if (ch === "\\") escaped = true;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === '"') {
      inString = true;
      out += ch;
      continue;
    }
    if (ch === "/" && next === "/") {
      while (i < text.length && text[i] !== "\n") i++;
      out += "\n";
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 2;
      while (i < text.length && !(text[i] === "*" && text[i + 1] === "/")) i++;
      i++;
      continue;
    }
    out += ch;
  }
  return out;
}

const config = JSON.parse(stripJsonc(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8")));

test("config: golden rule - the worker never runs first for every path", () => {
  assert.ok(Array.isArray(config.assets.run_worker_first));
  assert.equal(config.assets.run_worker_first.includes("/*"), false);
  assert.deepEqual([...config.assets.run_worker_first].sort(), ["/api/edge/*", "/go/*"]);
  assert.equal(config.main, "worker/index.ts");
});

test("config: assets, compatibility and observability match the playbook", () => {
  assert.equal(config.assets.directory, "./out");
  assert.equal(config.assets.not_found_handling, "single-page-application");
  assert.ok(config.compatibility_flags.includes("nodejs_compat"));
  assert.equal(config.observability.head_sampling_rate, 0.1);
});

test("config: bindings are wired under the documented names", () => {
  assert.equal(config.kv_namespaces[0].binding, "MAP_CACHE");
  assert.equal(config.d1_databases[0].binding, "EDGE_DB");
  assert.equal(config.r2_buckets[0].binding, "ARCHIVE");
  assert.equal(config.queues.producers[0].binding, "CAPTURE_Q");
  assert.equal(config.queues.consumers[0].max_batch_size, 100);
  assert.equal(config.queues.consumers[0].queue, config.queues.producers[0].queue);
});

test("config: Workers AI binding and the 8k neuron cap are configured", () => {
  assert.equal(config.ai.binding, "AI");
  assert.equal(config.vars.AI_DAILY_NEURON_CAP, "8000");
  assert.equal(typeof config.vars.AI_MODEL_ALLOWLIST, "string");
  assert.ok(config.vars.AI_MODEL_ALLOWLIST.startsWith("@cf/"));
});

test("config: no Durable Objects (SSE/WebSocket ban) are configured", () => {
  assert.equal(config.durable_objects, undefined);
});

