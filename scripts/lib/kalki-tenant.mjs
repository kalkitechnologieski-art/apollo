/* =============================================================================
 * KALKI OS · scripts/lib/kalki-tenant.mjs · the derivation, in one place
 * =============================================================================
 * derive_org8 / tenant_schema / tenant_user / tenant_password decide the NAME of a tenant's schema and
 * the CREDENTIAL of its database account. Two implementations that disagree do not fail: they produce a
 * tenant that connects to an empty schema, or an installer that creates a schema the gateway will never
 * open. So this file is the only javascript copy, imported by both kalki-provision.mjs and
 * verify-tenant.mjs, and `kalki-provision.mjs self-test` proves it against the python it mirrors
 * (api/app/core/db.py) rather than against a comment that says it matches.
 *
 * Nothing here is reversible from the schema name: org8 comes out of sha256, and the password out of
 * HMAC. The org id is the only thing that has to be remembered.
 * ========================================================================== */

import { createHash, createHmac } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { readFileSync, existsSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

export const HERE = dirname(fileURLToPath(import.meta.url));
export const ROOT = resolve(HERE, '../..');

export const B32 = 'abcdefghijklmnopqrstuvwxyz0123456789';
export const UUID_STRICT = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export const ORG_NAME = /^[A-Za-z0-9 .&'-]{2,120}$/;
export const ORG8_RE = /^[a-z0-9]{8}$/;
export const PLAN_RE = /^[a-z0-9_-]{1,32}$/;
export const PLACEHOLDER = /\{\{([A-Z0-9_]+)\}\}/g;
export const CONTROL_SCHEMA = 'kalki_control';

export class Refuse extends Error {}
export function die(msg) {
  throw new Refuse(msg);
}

export function assertOrg8(org8) {
  if (!ORG8_RE.test(org8 || '')) die(`tenant handle is not 8 chars of [a-z0-9]: ${org8}`);
  return org8;
}

/** Port of api/app/core/db.py::derive_org8. */
export function deriveOrg8(orgId) {
  if (!UUID_STRICT.test(orgId)) die(`org id is not a lowercase uuid: ${orgId}`);
  const digest = createHash('sha256').update(`kalki-org|v1|${orgId}`, 'utf8').digest();
  let out = '';
  for (const byte of digest) {
    out += B32[byte % B32.length];
    if (out.length === 8) break;
  }
  return out;
}
export const tenantSchema = (org8) => `kalki_t_${assertOrg8(org8)}`;
export const tenantUser = (org8) => `kt_${assertOrg8(org8)}`;
/** Port of db.py::tenant_password — HMAC-SHA256(secret, "kt|v1|"+org8)[:40]. */
export function tenantPassword(secret, org8) {
  assertOrg8(org8);
  if (!secret || secret.length < 16) die('KALKI_TENANT_DB_SECRET is missing or too short to derive from');
  return createHmac('sha256', secret).update(`kt|v1|${org8}`, 'utf8').digest('hex').slice(0, 40);
}

/** Parse a dotenv file. Empty values are treated as unset; nothing here prints a value. */
export function loadEnv(path) {
  if (!existsSync(path)) die(`no env file at ${path} — copy compose/.env.example to compose/.env and fill it`);
  const out = {};
  for (const raw of readFileSync(path, 'utf8').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq < 1) continue;
    const key = line.slice(0, eq).trim();
    let val = line.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) val = val.slice(1, -1);
    if (val !== '') out[key] = val;
  }
  return out;
}
export function need(env, key, hint) {
  const v = env[key];
  if (!v) die(`${key} is not set${hint ? ` (${hint})` : ''}`);
  return v;
}

/**
 * Run SQL through the mariadb CLI inside the container, script text on stdin.
 *
 * `-N -B` keeps output parseable. `--force` is NOT passed, so the client aborts at the first error and
 * the exit code means something — for verify-tenant that is the whole method, because the expected
 * result of several probes IS an error.
 *
 * The password never enters argv. For root we reference $MARIADB_ROOT_PASSWORD from the container's own
 * environment, so the host never handles the platform's most powerful credential. For a tenant account
 * the value is copied via `docker exec -e NAME` (no `=`), which keeps it out of the daemon's command log
 * and out of every user's `ps` — the least-bad option that does not write a credential to disk, per
 * CONTRACT §8.4.
 */
export function runSql(scriptText, { container = 'kalki-mariadb', user = 'root', password, db = '' } = {}) {
  const args = ['exec', '-i'];
  const env = { ...process.env };
  let pwExpr;
  if (password === undefined) {
    pwExpr = '--password="$MARIADB_ROOT_PASSWORD"';
  } else {
    args.push('-e', 'KALKI_DB_PW');
    env.KALKI_DB_PW = password;
    pwExpr = '--password="$KALKI_DB_PW"';
  }
  const parts = ['mariadb', '-N', '-B', '--no-auto-rehash', '--default-character-set=utf8mb4',
    `-u'${String(user).replace(/[^A-Za-z0-9_-]/g, '')}'`, pwExpr];
  if (db) parts.push(`-D '${db.replace(/[^A-Za-z0-9_]/g, '')}'`);
  args.push(container, 'sh', '-c', `exec ${parts.join(' ')}`);
  const res = spawnSync('docker', args, {
    input: String(scriptText).replace(/\r\n/g, '\n'),
    encoding: 'utf8',
    env,
    maxBuffer: 64 * 1024 * 1024,
  });
  if (res.error) die(`docker exec failed: ${res.error.message} — is the mariadb container running?`);
  return { code: res.status ?? 1, out: res.stdout || '', err: res.stderr || '' };
}
export const asRoot = (text, container) => runSql(text, { user: 'root', container });

/** MariaDB puts `ERROR <errno> (<sqlstate>)` on stderr; that number is the assertion, not the text. */
export function errnoOf(result) {
  const m = /ERROR\s+(\d{4})/.exec(result.err || '');
  return m ? Number(m[1]) : null;
}
export const rows = (result) => (result.out || '').split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
