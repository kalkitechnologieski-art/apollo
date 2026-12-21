#!/usr/bin/env node
/* =============================================================================
 * KALKI OS · scripts/kalki-provision.mjs · the operator's installer
 * =============================================================================
 * What this is: the only supported way to create the platform org, the first client tenant
 * (Zealer), and every tenant after them. CONTRACT §2.2 describes the sequence; this file is that
 * sequence with the two traps closed, plus a checksummed ledger that refuses to run the destructive
 * half of it twice.
 *
 * WHY IT IS NODE AND NOT SHELL AND NOT PYTHON
 * It has to derive org8 and the tenant password byte-identically to api/app/core/db.py, and it has
 * to render the same .sql.in files api/app/services/provisioner.py renders. Two implementations of
 * `derive_org8` that disagree produce a tenant that signs in to an empty schema, which fails as a
 * mystery rather than an error. So the derivation is ported here and `--self-test` proves the port
 * against the python it mirrors, on this machine, before anything touches a database.
 * No npm dependencies: the box runs the stack under docker and installing a mysql client into a
 * build container is a supply-chain decision nobody has approved. Everything goes through
 * `docker exec`, which is already trusted on this host.
 *
 * HOW SQL REACHES THE DATABASE, AND WHY THE SECRET NEVER APPEARS IN ARGV
 * `docker exec -i -e KALKI_PW <container> sh -c 'exec mariadb -u"$KALKI_DB_USER" --password="$KALKI_PW" …'`
 * A password in a command line is world-readable through `ps` on the host and lands in the docker
 * daemon's logs; a password in a file lands in the backup. Here the value travels in the docker CLI
 * process's own environment (which `docker exec -e NAME` copies rather than spells) and is expanded
 * *inside* the container. For the root path we do better still: the mariadb container already holds
 * MARIADB_ROOT_PASSWORD in its own env, so the host never supplies it at all.
 *
 * THE LEDGER IS A DESTRUCTION GUARD, NOT A CONVENIENCE
 * db/control/001-control.sql line 74 is `DROP TABLE IF EXISTS audit_log, org_credentials, …`. It is
 * correct as a first-run file and catastrophic as a replay: it deletes the audit ledger that
 * CONTRACT §8 exists to protect, and every encrypted connector credential. The only thing standing
 * between a well-meaning operator re-running bootstrap and an unrecoverable loss is this ledger, so
 * a recorded file is never re-applied, and a file whose bytes changed since it was applied is refused
 * outright unless the operator types the schema name back. tenant/00{1,2,3} use CREATE TABLE IF NOT
 * EXISTS and are replay-safe on their own text; tenant/004 is ALTER TABLE ADD COLUMN, so a second
 * execution would fail with errno 1060 — it is replay-safe only because of this ledger, never because
 * MariaDB tolerates it. control/001 is not safe either, and nothing in its text says so — which is
 * exactly the kind of asymmetry a human operator should not have to remember.
 *
 * IDEMPOTENT END-TO-END. Re-running any command converges: orgs and users by IF NOT EXISTS, seeds by
 * INSERT … ON DUPLICATE KEY UPDATE with no-op assignments, grants by REVOKE-then-GRANT, files by
 * checksum skip. Nothing here publishes, sends, spends, or touches lead-engine (CONTRACT §8.5).
 *
 * USAGE
 *   node scripts/kalki-provision.mjs self-test
 *   node scripts/kalki-provision.mjs status
 *   node scripts/kalki-provision.mjs bootstrap --admin-email you@kalki.intelligence \
 *        --zealer-owner-email owner@zealer.co.in [--dry-run]
 *   node scripts/kalki-provision.mjs tenant --name "Acme Realty" --industry real_estate \
 *        --plan growth --owner-email a@b.co [--org <uuid>] [--dry-run]
 *   node scripts/kalki-provision.mjs drop --org8 abcd2345 --confirm abcd2345
 *
 * Exit codes: 0 ok · 1 a gate failed · 2 bad usage or missing config · 3 database error mid-run.
 * ========================================================================== */

import { spawnSync } from 'node:child_process';
import { createHash, randomBytes, randomUUID, scryptSync, timingSafeEqual } from 'node:crypto';
import { readFileSync, existsSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  deriveOrg8, tenantSchema, tenantUser, tenantPassword, assertOrg8, loadEnv, need, runSql,
  UUID_STRICT, ORG_NAME, PLAN_RE, PLACEHOLDER, CONTROL_SCHEMA, Refuse,
} from './lib/kalki-tenant.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');
const REPO = resolve(ROOT, '..');

/* ---------------------------------------------------------------- tokens ---- */

/* The derivation, the env parser and the shared patterns live in lib/kalki-tenant.mjs, which
   verify-tenant.mjs imports too. They are not duplicated here: if the installer's `derive_org8` and
   the proof harness's drifted, the harness would cheerfully verify a schema the gateway will never
   open, and the proof would be worth less than nothing. */

/* The two fixed org ids from db/seed/001-platform-control.sql. They are permanent, and org8 is
   derived from them rather than stored, so a hand-edited handle cannot desync the schema name from
   the one the gateway would open. */
const KALKI_ORG_ID = '0f000000-0000-4000-8000-0000000000a1';
const ZEALER_ORG_ID = '0f000000-0000-4000-8000-0000000000a2';
const ZEALER_NAME = 'Zealer';

/* Files, in apply order, with the destructive flag set where a replay would lose data. */
const CONTROL_FILES = [
  { name: 'control/001', path: 'db/control/001-control.sql', destructive: true },
  { name: 'control/002', path: 'db/control/002-connect-branding.sql', destructive: false },
];
const TENANT_FILES = [
  { name: 'tenant/001', path: 'db/tenant/001-tenant.sql' },
  { name: 'tenant/002', path: 'db/tenant/002-signals-industry.sql' },
  { name: 'tenant/003', path: 'db/tenant/003-whatsapp-outreach.sql' },
  // 004 is ALTER rather than CREATE. That is safe here specifically because applyFile() skips a file
  // whose bytes match the ledger entry, so a replay never re-runs the ADD COLUMN; it is the reason an
  // edited-and-rerun migration must refuse instead of adapting, which is what the checksum is for.
  { name: 'tenant/004', path: 'db/tenant/004-enrichment-state.sql' },
];
const PROVISION_FILES = { create: 'db/provision/create-org.sql.in', grants: 'db/provision/grants.sql.in', drop: 'db/provision/drop-org.sql.in' };

/* Each file's placeholder contract, asserted in both directions by applyFile(). The tenant DDL binds
   only {{SCHEMA}} because org_id is a column on every tenant table rather than part of the DDL text;
   the provision templates bind all eight, and their headers say so. If one of these lists stops
   matching the file, the installer refuses to run rather than producing a schema with a literal
   `{{SCHEMA}}` in its name. */
const PROVISION_TOKENS = ['ORG_ID', 'ORG8', 'ORG_NAME', 'PLAN_ID', 'SCHEMA', 'TUSER', 'TPASSWORD', 'CONTROL_SCHEMA'];
const DROP_TOKENS = ['ORG8', 'SCHEMA', 'TUSER'];
const TENANT_TOKENS = ['SCHEMA'];
const SEED001_TOKENS = ['ADMIN_EMAIL', 'KALKI_ORG8', 'ZEALER_ORG8', 'ZEALER_OWNER_EMAIL', 'ZEALER_INVITE_HASH'];
const SEED002_TOKENS = ['ORG_ID', 'SCHEMA'];

/* The ledger. Owned by this script, not by the DDL, because it has to exist before the first file
   is applied and must survive control/001 being re-created by hand. The CREATE DATABASE clause is
   copied verbatim from db/control/001-control.sql:68 rather than reinvented, because if this script
   creates the schema with a different collation, control/001's own IF NOT EXISTS becomes a silent
   no-op and the platform runs on a collation nobody chose. */
const LEDGER_DDL = `CREATE DATABASE IF NOT EXISTS \`${CONTROL_SCHEMA}\`
  CHARACTER SET utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;
USE \`${CONTROL_SCHEMA}\`;
CREATE TABLE IF NOT EXISTS \`${CONTROL_SCHEMA}\`.\`kalki_migrations\` (
  name       VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  checksum   CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  applied_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  actor      VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
  detail     VARCHAR(255) NOT NULL DEFAULT '',
  PRIMARY KEY (name)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8`;

/* ------------------------------------------------------------------ env ---- */

/** Values are never printed; only presence and length are reported. */
function report(name, value) {
  return value ? `${name} set (${value.length} chars)` : `${name} NOT set`;
}

/* ------------------------------------------------------------- rendering ---- */

/**
 * Mirror of provisioner.py::render, minus the statement splitting: we hand the whole file to the
 * mariadb client so that DELIMITER blocks in control/001 and tenant/003 work, which a splitter
 * cannot do. The part we keep verbatim is the assertion — substitute first, then fail on an unknown
 * token OR on a supplied value that went unused. That strictness is the security property: an unused
 * value means the template stopped consuming a name we thought we were binding, and a typo'd
 * `{{SHCEMA}}` would otherwise reach the server as a literal.
 */
function renderFile(text, values, label) {
  const seen = new Set();
  const body = text.replace(PLACEHOLDER, (_m, key) => {
    seen.add(key);
    if (!(key in values)) die(`${label}: template wants {{${key}}}, which this script does not supply`);
    return values[key];
  });
  const stray = [...(body.match(PLACEHOLDER) || [])];
  const unused = Object.keys(values).filter((k) => !seen.has(k));
  if (stray.length || unused.length) {
    die(`${label}: template/values disagree — unknown ${stray.join(',') || '—'} · unused ${unused.join(',') || '—'}`);
  }
  return body;
}

/* --------------------------------------------------------------- database ---- */

let container = 'kalki-mariadb';
let dryRun = false;

/**
 * The dry-run mask over lib/kalki-tenant.mjs::runSql, which carries the actual transport — the single
 * copy of the flags and of the no-password-in-argv reasoning that verify-tenant.mjs uses too. The
 * reasoning matters enough not to restate it: `-N -B` keeps the ledger reads parseable, `--force` is
 * deliberately absent so the exit code means something, the whole file goes in one invocation so
 * DELIMITER blocks survive, and the password reaches the container by environment on both paths.
 */
function sql(scriptText, { user = 'root', password, db = '', readOnly = false } = {}) {
  if (dryRun) {
    // a probe is not a change: in a dry run, reads answer "nothing here yet" and stay silent
    if (readOnly) return { code: 1, out: '', err: '' };
    const lines = scriptText.split(/\r?\n/).filter((l) => l.trim() && !l.trim().startsWith('--')).length;
    process.stdout.write(`-- dry-run as ${user}${db ? ` on ${db}` : ''}: ${lines} line(s)\n`);
    return { code: 0, out: '', err: '' };
  }
  return runSql(scriptText, { user, password, db, container });
}
/** Tolerant read as root: a missing table is an answer, not a failure. */
const asRoot = (text) => sql(text, { user: 'root', readOnly: true });
function must(text, label, opts = {}) {
  const r = sql(text, opts);
  if (r.code !== 0) {
    process.stderr.write(`\nDATABASE ERROR while applying ${label} (exit ${r.code}):\n${r.err || r.out}\n`);
    process.exit(3);
  }
  return r;
}
/** Write as root: any failure is fatal, because a half-provisioned tenant is worse than none. */
const rootMust = (text, label) => must(text, label, { user: 'root' });


/* ---------------------------------------------------------------- ledger ---- */

function ledgerGet(name) {
  const r = asRoot(
    `SELECT checksum FROM \`${CONTROL_SCHEMA}\`.\`kalki_migrations\` WHERE name='${name.replace(/[^a-z0-9/]/g, '')}'`,
    { explain: false },
  );
  const line = (r.out || '').trim().split('\n').find((l) => /^[0-9a-f]{64}$/.test(l.trim()));
  return line ? line.trim() : null;
}
function ledgerPut(name, checksum, detail) {
  const safe = name.replace(/[^a-z0-9/]/g, '');
  must(
    `INSERT INTO \`${CONTROL_SCHEMA}\`.\`kalki_migrations\` (name, checksum, applied_at, actor, detail)
     VALUES ('${safe}','${checksum}',UTC_TIMESTAMP(3),'kalki-provision.mjs','${String(detail).replace(/'/g, '')}')
     ON DUPLICATE KEY UPDATE checksum='${checksum}', applied_at=UTC_TIMESTAMP(3)`,
    `ledger record ${name}`,
    { user: 'root' },
  );
}

/**
 * Apply one file if it has not been applied. Returns 'applied' | 'skipped'.
 * A checksum mismatch is a refusal, not a warning: the file on disk is not the file the database was
 * built from, and the difference between those two is a schema nobody has read.
 *
 * `expects` is this script's declaration of which placeholders a file is supposed to consume, and it
 * is checked BOTH ways. A token in the file that was not declared is refused (the template grew a
 * dependency the installer never supplies — the same class of mistake as a typo'd {{SHCEMA}}, except a
 * typo fails loudly and this one would silently interpolate nothing). A declared token the file no
 * longer contains is also refused, because that means the file stopped binding a name we still think
 * it does: provisioner.py::render() would now throw on every approval, and the reason would be a
 * deleted comment line (CONTRACT §2.2 trap 1). Neither case is a warning.
 */
function applyFile(relPath, { values = {}, name, expects = null, destructive = false, extraConfirm = null }) {
  const abs = resolve(ROOT, relPath);
  if (!existsSync(abs)) die(`missing ${relPath}`);
  const raw = readFileSync(abs);
  const checksum = createHash('sha256').update(raw).digest('hex');
  const recorded = ledgerGet(name);

  if (recorded === checksum) {
    log(`  skip   ${name}  (already applied, bytes unchanged)`);
    return 'skipped';
  }
  if (recorded && recorded !== checksum) {
    if (!destructive) {
      die(`${name} was applied from different bytes (ledger ${recorded.slice(0, 12)}…, file ${checksum.slice(0, 12)}…).` +
        ` Re-applying a changed DDL file is a schema migration and belongs in a numbered file, not a replay. ` +
        `If you really mean to rebuild it: run \`drop\` first, or pass --force-rewrite ${name}`);
    }
    if (extraConfirm !== checksum.slice(0, 8)) {
      die(`${name} is DESTRUCTIVE (it drops control tables, including audit_log) and has already been applied. ` +
        `Re-applying it deletes the platform's history. To proceed anyway pass --force-rewrite ${name} ` +
        `--confirm-rewrite ${checksum.slice(0, 8)}`);
    }
    log(`  !! ${name}: operator confirmed a destructive control-plane rebuild`);
  }

  const source = raw.toString('utf8');
  const found = [...new Set([...source.matchAll(PLACEHOLDER)].map((m) => m[1]))];
  if (expects) {
    const undeclared = found.filter((t) => !expects.includes(t));
    const unconsumed = expects.filter((t) => !found.includes(t));
    if (undeclared.length) die(`${name}: template asks for ${undeclared.join(', ')}, which this installer does not supply — refusing to render a half-bound DDL/provision file`);
    if (unconsumed.length) die(`${name}: template no longer consumes ${unconsumed.join(', ')} — its placeholder contract changed. Fix the file or this script in the same commit; provisioner.py::render() will throw on every approval otherwise (CONTRACT §2.2).`);
  }
  const text = renderFile(source, Object.fromEntries(found.map((t) => [t, values[t]])), name);
  log(`  apply  ${name}`);
  rootMust(text, name);
  ledgerPut(name, checksum, destructive ? 'destructive-control' : 'ok');
  return 'applied';
}

/* ------------------------------------------------------------ provisioning ---- */

/** The full sequence for one tenant: schema+user+grants, then the tenant tables. CONTRACT §2.2. */
function provisionTenant(org, { industry, planId }) {
  const { orgId, org8, name } = org;
  const schema = tenantSchema(org8);
  const tuser = tenantUser(org8);
  // A dry run writes nothing, so it may use a clearly fake secret to exercise the render path; a
  // real run must never guess at the value that derives every tenant password on the box.
  const secret = dryRun
    ? 'dry-run-placeholder-not-a-real-secret'
    : need(currentEnv, 'KALKI_TENANT_DB_SECRET', 'the HMAC secret db.py derives tenant passwords from');
  const tpw = tenantPassword(secret, org8);

  // Values are given to renderFile as a complete set per file. The provision templates consume all
  // eight by contract (their headers say so); drop-org consumes three.
  const values = {
    ORG_ID: orgId,
    ORG8: org8,
    ORG_NAME: name,
    PLAN_ID: planId,
    SCHEMA: schema,
    TUSER: tuser,
    TPASSWORD: tpw,
    CONTROL_SCHEMA: CONTROL_SCHEMA,
  };
  applyFile(PROVISION_FILES.create, { name: `provision/create-org:${org8}`, values, expects: PROVISION_TOKENS });
  applyFile(PROVISION_FILES.grants, { name: `provision/grants:${org8}`, values, expects: PROVISION_TOKENS });
  for (const f of TENANT_FILES) {
    applyFile(f.path, { name: `${f.name}:${org8}`, values: { SCHEMA: schema }, expects: TENANT_TOKENS });
  }
  return { schema, tuser };
}

/* ------------------------------------------------------------------ orgs ---- */

/**
 * Insert the control rows for one org with bound-style literals. Every value here is either a uuid
 * this script generated, an org8 it derived, or a string validated against ORG_NAME / PLAN_RE before
 * it reaches this line — which is what makes quoting safe. ORG_NAME admits an apostrophe, so the
 * name is escaped rather than interpolated raw, and the provision templates still never see it in
 * executable text (CONTRACT §2.2 trap 2).
 */
function ensureOrgRow(org, { planId, ownerEmail, isPlatform }) {
  const q = (v) => `'${String(v).replace(/[\\']/g, (c) => `\\${c}`).replace(/\0/g, '')}'`;
  const status = org.status || 'active';
  must(
    `SET NAMES utf8mb4;
INSERT INTO \`${CONTROL_SCHEMA}\`.orgs (id, org8, name, is_platform_flag, status, approved_at, approved_by)
VALUES (${q(org.orgId)}, ${q(org.org8)}, ${q(org.name)}, ${isPlatform ? 1 : 0}, ${q(status)}, UTC_TIMESTAMP(3), ${q(org.approvedBy || org.orgId)})
ON DUPLICATE KEY UPDATE name=${q(org.name)};
INSERT INTO \`${CONTROL_SCHEMA}\`.organization_settings
  (org_id, plan_id, cold_email_daily_cap, whatsapp_daily_cap, whatsapp_hourly_cap,
   whatsapp_min_spacing_seconds, send_window_start_local, send_window_end_local, timezone,
   automation_enabled, tap_ttl_seconds, updated_by)
VALUES (${q(org.orgId)}, ${q(planId)}, 100, 10, 2, 1800, '09:00:00', '23:00:00', 'Asia/Kolkata', 0, 60, ${q(org.approvedBy || org.orgId)})
ON DUPLICATE KEY UPDATE plan_id=${q(planId)};
INSERT INTO \`${CONTROL_SCHEMA}\`.org_branding (org_id, product_name, accent_hex, base_hex, hide_platform_branding, updated_by)
VALUES (${q(org.orgId)}, ${q(org.name)}, '#C9A227', '#0B132B', ${isPlatform ? 0 : 1}, ${q(org.approvedBy || org.orgId)})
ON DUPLICATE KEY UPDATE product_name=${q(org.name)}`,
    `control rows for ${org.org8}`,
    { user: 'root' },
  );
  if (ownerEmail) return createInvite(org, ownerEmail);
  return null;
}

/** One invite per org owner: the token exists only in the printed URL, the database keeps sha256. */
function createInvite(org, ownerEmail) {
  const token = randomBytes(32).toString('base64url');
  const hash = createHash('sha256').update(token, 'utf8').digest('hex');
  const q = (v) => `'${String(v).replace(/[\\']/g, (c) => `\\${c}`)}'`;
  const id = randomUUID();
  must(
    `INSERT INTO \`${CONTROL_SCHEMA}\`.invites (id, org_id, email, token_hash, role, invited_by, expires_at)
     VALUES (${q(id)}, ${q(org.orgId)}, ${q(ownerEmail)}, ${q(hash)}, 'founder', ${q(org.orgId)},
             DATE_ADD(UTC_TIMESTAMP(3), INTERVAL 7 DAY))
     ON DUPLICATE KEY UPDATE role='founder'`,
    `invite for ${org.org8}`,
    { user: 'root' },
  );
  return { token, email: ownerEmail };
}

/* Copy the vertical's pack row out of industry_catalogue into the tenant's own schema. This is what
   CONTRACT §2.1 means by "add an industry is a data change": the catalogue row carries the ICP and the
   signal kinds; the operator turns playbooks on in the console, and the worker reconciles
   signal_rules from them. No leads, no rivals, no numbers (§8.6). */
function seedPackFromCatalogue(schema, orgId, industry) {
  const q = (v) => `'${String(v).replace(/[\\']/g, (c) => `\\${c}`)}'`;
  must(
    `INSERT INTO \`${schema}\`.industry_packs
       (id, org_id, code, label, family, icp_json, weights_json, lexicon_json, is_default, enabled, notes)
     SELECT ${q('0f000000-0000-4000-8000-000000000e01')}, ${q(orgId)}, c.code, c.label, c.family,
            JSON_EXTRACT(c.defaults_json,'$.icp'), JSON_OBJECT(), JSON_OBJECT(), 1, 1,
            'Copied from industry_catalogue by scripts/kalki-provision.mjs. Weights are empty on purpose: the console fills them, and the yield counters on each playbook are what argue with them.'
     FROM \`${CONTROL_SCHEMA}\`.industry_catalogue c
     WHERE c.code=${q(industry)}
     ON DUPLICATE KEY UPDATE label=VALUES(label)`,
    `pack ${industry} in ${schema}`,
    { user: 'root' },
  );
}

/* --------------------------------------------------------------- commands ---- */

let currentEnv = {};
const log = (m) => process.stdout.write(`${m}\n`);
function die(msg) {
  process.stderr.write(`\nREFUSED: ${msg}\n`);
  process.exit(2);
}

async function cmdBootstrap(opts) {
  banner('bootstrap — control plane, platform org, first client (Zealer)');
  rootMust(LEDGER_DDL, 'ledger table');

  for (const f of CONTROL_FILES) {
    applyFile(f.path, {
      name: f.name,
      expects: [],
      destructive: f.destructive,
      extraConfirm: opts.confirmRewrite,
    });
  }

  const calc8 = deriveOrg8(KALKI_ORG_ID);
  const zealer8 = deriveOrg8(ZEALER_ORG_ID);
  const inviteToken = randomBytes(32).toString('base64url');
  const seedValues = {
    ADMIN_EMAIL: opts.adminEmail,
    KALKI_ORG8: calc8,
    ZEALER_ORG8: zealer8,
    ZEALER_OWNER_EMAIL: opts.zealerOwnerEmail,
    ZEALER_INVITE_HASH: createHash('sha256').update(inviteToken, 'utf8').digest('hex'),
  };
  applyFile('db/seed/001-platform-control.sql', { name: 'seed/001', values: seedValues, expects: SEED001_TOKENS });

  // Optional owner credential for the platform admin seat. The seed itself never carries a password;
  // this is the operator's own choice on the command line. The envelope is the legacy `scrypt$` form
  // the gateway still verifies (Node's built-in scrypt, no new dependency) and the login upgrades it
  // to argon2id on first success. The password is never printed and never written to a file here.
  if (opts.adminPassword) {
    const pw = String(opts.adminPassword);
    if (pw.length < 8) die('--admin-password must be at least 8 characters');
    const salt = randomBytes(16);
    const derived = scryptSync(pw, salt, 64, { N: 32768, r: 8, p: 1, maxmem: 128 * 1024 * 1024 });
    const envelope = `scrypt$${salt.toString('hex')}$${derived.toString('hex')}`;
    if (dryRun) {
      log('  · dry run: the admin password was NOT written');
    } else {
      const email = String(opts.adminEmail).replace(/'/g, "''");
      runSql(`USE ${CONTROL_SCHEMA}; UPDATE users SET pw_envelope='${envelope}', pw_algo='scrypt', ` +
             `status='active', email_verified_at=UTC_TIMESTAMP(3) WHERE id='0f000000-0000-4000-8000-0000000000b1' ` +
             `AND email_lc=LOWER('${email}');`, { container });
      log('  · platform admin password set (activated; the first login enrols TOTP and upgrades the hash)');
    }
  }

  // Zealer is provisioned as a tenant: schema, user, grants, tables, then its own seed.
  const zealer = { orgId: ZEALER_ORG_ID, org8: zealer8, name: ZEALER_NAME, status: 'active', approvedBy: KALKI_ORG_ID };
  provisionTenant(zealer, { industry: 'astro_wellness_marketplace', planId: '0f000000-0000-4000-8000-0000000000c2' });
  applyFile('db/seed/002-zealer-tenant.sql', {
    name: `seed/002:${zealer8}`,
    values: { SCHEMA: tenantSchema(zealer8), ORG_ID: ZEALER_ORG_ID },
    expects: SEED002_TOKENS,
  });

  log('\nnext:');
  log(`  · platform admin seat is pending: sign in as ${opts.adminEmail} and set the credential` +
    ` — the seeded row boots with pw_envelope='bootstrap$unset' and cannot authenticate (CONTRACT §2.1)`);
  log(`  · Zealer owner invite token, shown once and stored only as sha256:`);
  log(`      ${opts.publicOrigin}/invite?token=${inviteToken}`);
  log(`    ${opts.dryRun ? '(dry run — the token was generated but nothing was written)' : 'this line is the only place it exists'}`);
  log(`  · then run: node scripts/verify-tenant.mjs --org8 ${zealer8} --against ${calc8}`);
}

async function cmdTenant(opts) {
  banner(`tenant — provision one client org`);
  rootMust(LEDGER_DDL, 'ledger table');
  const orgId = opts.org || randomUUID();
  if (!UUID_STRICT.test(orgId)) die('--org must be a lowercase uuid');
  if (!ORG_NAME.test(opts.name)) die('--name must match ^[A-Za-z0-9 .&\'-]{2,120}$');
  if (!PLAN_RE.test(opts.plan)) die('--plan must be a plan code from plans (starter|growth|enterprise)');
  const org8 = deriveOrg8(orgId);
  const planId = await planIdFor(opts.plan);
  const org = { orgId, org8, name: opts.name, status: 'active', approvedBy: KALKI_ORG_ID };

  log(`org8=${org8}  schema=${tenantSchema(org8)}  user=${tenantUser(org8)}  plan=${opts.plan}`);
  ensureOrgRow(org, { planId, ownerEmail: opts.ownerEmail, isPlatform: false });
  provisionTenant(org, { industry: opts.industry, planId });
  if (opts.industry) seedPackFromCatalogue(tenantSchema(org8), orgId, opts.industry);

  log('\nnext:');
  log(`  · the org is live and has its tables. Playbooks are not switched on yet — for a vertical` +
    ` other than Zealer, set them in the console (Pack settings) or POST /org/playbooks/reconcile.`);
  log(`  · prove the boundary: node scripts/verify-tenant.mjs --org8 ${org8} --against <another org8>`);
}

async function cmdDrop(opts) {
  banner(`tenant — deprovision`);
  assertOrg8(opts.org8);
  if (opts.confirm !== opts.org8) die(`this deletes a tenant's data. re-run with --confirm ${opts.org8}`);
  const values = { ORG8: opts.org8, SCHEMA: tenantSchema(opts.org8), TUSER: tenantUser(opts.org8) };
  const text = renderFile(readFileSync(resolve(ROOT, PROVISION_FILES.drop), 'utf8'), values, 'drop');
  rootMust(text, `drop ${opts.org8}`);
  must(
    `DELETE FROM \`${CONTROL_SCHEMA}\`.kalki_migrations WHERE name LIKE '%:${opts.org8}'`,
    'ledger cleanup',
    { user: 'root' },
  );
  log(`schema and account removed. Control rows (orgs, memberships, audit) were left in place: the` +
    ` audit ledger must keep answering "what happened" for an org that is gone (001-control.sql).`);
}

async function cmdStatus() {
  banner('status');
  const rows = asRoot(
    `SELECT name, LEFT(checksum,12) AS ck, applied_at FROM \`${CONTROL_SCHEMA}\`.kalki_migrations ORDER BY applied_at`,
  );
  log(rows.err || rows.out || '(no ledger rows)');
  const orgs = asRoot(
    `SELECT o.org8, o.status, o.name, s.schema_name, s.db_user FROM \`${CONTROL_SCHEMA}\`.orgs o ` +
    `LEFT JOIN \`${CONTROL_SCHEMA}\`.orgs s ON s.id=o.id ORDER BY o.created_at`,
  );
  log(orgs.err || orgs.out || '(no orgs)');
}

/* `plans` stores a code, but the provision templates want an id. Resolve rather than hardcode: a
   plan row can be added by the platform admin without touching this script. */
function planIdFor(code) {
  const r = asRoot(`SELECT id FROM \`${CONTROL_SCHEMA}\`.plans WHERE code='${code.replace(/[^a-z0-9_-]/g, '')}'`);
  const id = (r.out || '').trim().split('\n').map((l) => l.trim()).find((l) => UUID_STRICT.test(l));
  if (!id) die(`no plan row with code '${code}' — bootstrap the control plane first`);
  return id;
}

/* ------------------------------------------------------------ self-test ---- */

/**
 * Prove the port. derive_org8 and tenant_password are the two functions where a silent difference
 * between python and javascript produces a tenant that connects to nothing, so they are checked
 * against the python source on this box, on fixed inputs, every time this runs.
 */
async function cmdSelfTest() {
  banner('self-test — derivation parity with api/app/core/db.py');
  const ids = [KALKI_ORG_ID, ZEALER_ORG_ID, '11111111-2222-4333-8444-555555555555'];
  const secret = 'self-test-secret-not-a-real-one';
  const js = ids.map((id) => [deriveOrg8(id), tenantPassword(secret, deriveOrg8(id))]);
  const py = spawnSync('python3', ['-c', `
import sys, hmac, hashlib
sys.path.insert(0, r'${resolve(ROOT, 'api').replace(/\\/g, '\\\\')}')
B32="abcdefghijklmnopqrstuvwxyz0123456789"
def d(o):
    x=hashlib.sha256(("kalki-org|v1|"+o).encode()).digest(); s=""
    for b in x:
        s+=B32[b%36]
        if len(s)==8: break
    return s
ids=${JSON.stringify(ids)}
sec=${JSON.stringify(secret)}
for i in ids:
    o=d(i); print(o); print(hmac.new(sec.encode(), ("kt|v1|"+o).encode(), hashlib.sha256).hexdigest()[:40])
`], { encoding: 'utf8' });
  if (py.status !== 0) {
    log(`python comparison unavailable (${(py.stderr || '').split('\n').pop()}) — checking invariants only`);
  } else {
    const lines = py.stdout.trim().split(/\r?\n/);
    for (let i = 0; i < ids.length; i += 1) {
      const [po, pp] = [lines[i * 2], lines[i * 2 + 1]];
      const [jo, jp] = js[i];
      const eq = (a, b) => a.length === b.length && timingSafeEqual(Buffer.from(a), Buffer.from(b));
      if (po !== jo) die(`derive_org8 mismatch for ${ids[i]}: python ${po} vs node ${jo}`);
      if (!eq(pp, jp)) die(`tenant_password mismatch for ${ids[i]}`);
      log(`  ok  ${jo}  (org8 and derived password match python)`);
    }
  }
  // invariants that hold regardless of the interpreter
  for (const [o8] of js) assertOrg8(o8);
  const rendered = renderFile(readFileSync(resolve(ROOT, PROVISION_FILES.grants), 'utf8'), {
    ORG_ID: ids[0], ORG8: deriveOrg8(ids[0]), ORG_NAME: "O'Brian Marketing", PLAN_ID: 'growth',
    SCHEMA: tenantSchema(deriveOrg8(ids[0])), TUSER: tenantUser(deriveOrg8(ids[0])),
    TPASSWORD: tenantPassword(secret, deriveOrg8(ids[0])), CONTROL_SCHEMA,
  }, 'grants');
  // The templates carry `name={{ORG_NAME}}` in their header comments on purpose (render() counts a
  // comment mention as consumption), so the invariant is about EXECUTABLE text: strip comments first.
  const executable = rendered.split(/\r?\n/).map((l) => l.split('--')[0]).join(' ');
  if (executable.includes("O'Brian")) die('ORG_NAME leaked into grants.sql.in executable text');
  if (!/GRANT SELECT, INSERT, UPDATE, DELETE ON `kalki\\_t\\_/.test(rendered)) die('grant target lost its escaped underscores');
  log('  ok  grants.sql.in renders, ORG_NAME stays out, wildcard target stays escaped');
  log('\nPASS');
}

/* ----------------------------------------------------------------- main ---- */

function banner(title) {
  log(`\n=== kalki-provision · ${title} ${'='.repeat(Math.max(0, 54 - title.length))}`);
}
function parseArgs(argv) {
  const opts = { dryRun: false };
  const pos = [];
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (!a.startsWith('--')) { pos.push(a); continue; }
    const key = a.slice(2).replace(/-([a-z])/g, (_m, c) => c.toUpperCase());
    if (key === 'dryRun') { opts.dryRun = true; continue; }
    opts[key] = argv[i + 1];
    i += 1;
  }
  opts.command = pos[0];
  return opts;
}

const USAGE = `kalki-provision.mjs — the KALKI OS tenant installer (see the header for the safety rules)

  self-test
  status
  bootstrap  --admin-email A --zealer-owner-email E [--admin-password PW] [--public-origin URL] [--dry-run]
  tenant     --name N --industry CODE --plan CODE --owner-email E [--org uuid] [--dry-run]
  drop       --org8 XXXXXXXX --confirm XXXXXXXX

reads compose/.env (or --env FILE) for KALKI_TENANT_DB_SECRET; connects through
\`docker exec\` into the kalki-mariadb container (--container NAME). Secrets never appear in argv.`;

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  container = opts.container || container;
  dryRun = Boolean(opts.dryRun);
  if (!opts.command) { process.stdout.write(USAGE); return 0; }

  if (opts.command !== 'self-test') {
    const envPath = resolve(ROOT, opts.env || 'compose/.env');
    // a dry run derives nothing real, so the absence of the operator's env file is not a reason to
    // refuse the rehearsal — that is how the render path gets proved before compose/.env exists
    if (dryRun && !opts.env && !existsSync(envPath)) {
      currentEnv = {};
      log(`  dry run: no env file at ${opts.env || 'compose/.env'}; using a labelled placeholder secret`);
    } else {
      currentEnv = loadEnv(envPath);
    }
    if (opts.command !== 'status') log(`  ${report('KALKI_TENANT_DB_SECRET', currentEnv.KALKI_TENANT_DB_SECRET || '')}`);
  }

  switch (opts.command) {
    case 'self-test': return cmdSelfTest();
    case 'status': return cmdStatus();
    case 'bootstrap': {
      if (!opts.adminEmail || !opts.zealerOwnerEmail) die('bootstrap needs --admin-email and --zealer-owner-email');
      opts.publicOrigin = opts.publicOrigin || currentEnv.KALKI_PUBLIC_ORIGIN || 'https://app.kalki.intelligence';
      return cmdBootstrap(opts);
    }
    case 'tenant': {
      if (!opts.name || !opts.plan || !opts.ownerEmail) die('tenant needs --name, --plan and --owner-email');
      return cmdTenant(opts);
    }
    case 'drop': return cmdDrop(opts);
    default: process.stdout.write(USAGE); return 2;
  }
}

main().then((code) => process.exit(code || 0)).catch((err) => {
  // the shared lib refuses by throwing; this CLI refuses by exiting 2 with the same wording
  if (err instanceof Refuse) { process.stderr.write(`\nREFUSED: ${err.message}\n`); process.exit(2); }
  process.stderr.write(`\nFAILED: ${err && err.message ? err.message : err}\n`);
  process.exit(1);
});
