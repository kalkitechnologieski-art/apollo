#!/usr/bin/env node
/* =============================================================================
 * KALKI OS · scripts/verify-tenant.mjs · the tenancy proof
 * =============================================================================
 * CONTRACT §2 claims a security property that no build can demonstrate: that a tenant's database
 * account cannot read another tenant's rows. The claim is carried entirely by two statements in
 * db/provision/grants.sql.in, and a green `docker compose up` proves none of it. This file runs the
 * assertions the grants file's own PROOF section says to run, and fails if any of them is not exactly
 * true.
 *
 * WHY ERRORS ARE THE EXPECTED RESULT
 * The tenant probes are designed to FAIL. `SELECT COUNT(*) FROM kalki_control.users` run as
 * `kt_abcd1234` must raise errno 1142 (ER_TABLEACCESS_DENIED_ERROR). The three outcomes that mean the
 * boundary is gone are all innocent-looking:
 *   · rows come back                      — the grant is wider than this file believes
 *   · errno 1146 (table doesn't exist)    — the account can SEE the table and was stopped by luck;
 *                                           a missed predicate reads a real table the same way
 *   · errno 1045 (access denied for user) — wrong account or wrong password, so nothing was proved
 * A denial from a privilege check is a different fact from a denial from a missing object, and only the
 * first one is the mechanism CONTRACT §2 relies on: "a missed predicate fails with
 * ER_TABLEACCESS_DENIED_PRIV instead of leaking".
 *
 * WHAT THIS DOES NOT PROVE
 * Application-level tenancy. If a route resolves a tenant handle from a body field instead of the
 * session chain (§2), the database is still correct and the data still leaks — through the one account
 * that has rights. That is scripts/verify-auth.mjs and the org_id predicates. This file proves the
 * floor under them, which is the part that survives a bad commit.
 *
 * Nothing here writes, deletes, sends or spends. The single DDL probe (CREATE TABLE) is expected to be
 * refused; if it ever succeeds the script drops what it made and reports a hard failure, because at
 * that point the boundary is already gone and leaving the table behind would hide the evidence.
 *
 * USAGE
 *   node scripts/verify-tenant.mjs --org8 t201s5bu [--against m30ke1f5] [--env compose/.env]
 *   node scripts/verify-tenant.mjs --all                  # every provisioned org, cross-reads the rest
 *   node scripts/verify-tenant.mjs --org8 X --self        # no second tenant needed (skips cross-read)
 *
 * Exit: 0 every assertion held · 1 a boundary assertion failed · 2 usage/config · 3 database unreachable
 * ========================================================================== */

import {
  runSql, asRoot, tenantSchema, tenantUser, tenantPassword, loadEnv, need,
  rows, errnoOf, CONTROL_SCHEMA, ORG8_RE, Refuse,
} from './lib/kalki-tenant.mjs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');

const DENIED = 1142;
const EXPECTED_TABLES = [
  // 001-tenant.sql
  'osint_entities', 'osint_identifiers', 'osint_signals', 'osint_provenance', 'signal_rules',
  'competitor_watchlist', 'browser_sessions', 'enrichment_jobs', 'lists_views_suppression',
  'campaigns', 'taps', 'message_log', 'daily_counters', 'outbox', 'crm_mirror',
  // 002-signals-industry.sql
  'industry_packs', 'signal_playbooks', 'footprint_targets', 'footprint_metrics', 'entity_field_defs',
  // 003-whatsapp-outreach.sql
  'wa_bindings', 'wa_template_mirror', 'contact_consents', 'conversations', 'message_events',
  // 004-enrichment-state.sql
  'enrichment_hop_costs', 'collect_counters', 'archive_ledger',
];

/* ---------------------------------------------------------------- output ---- */

const results = [];
let pad = 0;
function note(name, ok, detail) {
  pad = Math.max(pad, name.length);
  results.push({ name, ok, detail });
}
function section(title) {
  process.stdout.write(`\n${title}\n${'─'.repeat(title.length)}\n`);
}

/* ------------------------------------------------------------ assertions ---- */

/**
 * A: the grant text itself. Two lines, no more — USAGE on *.* plus the four verbs on one schema.
 * The escaped spelling is checked here too, not as pedantry: MariaDB resolves unescaped `_` in a
 * database-level grant as a LIKE wildcard by specificity, so `kalki_t_%` would make this tenant's
 * reach depend on which other tenants exist. That is a ten-tenant leak waiting for an eleventh name.
 */
function checkGrants(org8, tuser, container) {
  const r = asRoot(`SHOW GRANTS FOR '${tuser}'@'%'`, container);
  if (r.code !== 0) {
    note(`${tuser}: account exists`, false, (r.err || 'query failed').split('\n')[0]);
    return;
  }
  const lines = rows(r);
  note(`${tuser}: account exists`, true, `${lines.length} grant line(s)`);

  const upper = lines.map((l) => l.toUpperCase());
  const hasUsage = upper.some((l) => l.includes('GRANT USAGE ON *.*'));
  const verbLine = lines.find((l) => /GRANT SELECT/i.test(l));
  const extra = lines.filter((l) => l !== verbLine && !/GRANT USAGE ON \*\.\*/i.test(l));
  note('  default privilege is USAGE only', hasUsage, hasUsage ? '' : 'no USAGE ON *.* line — the account may hold global rights');
  note('  exactly two grant lines', extra.length === 0, extra.length ? `extra: ${extra.join(' | ').slice(0, 120)}` : '');

  const target = verbLine ? verbLine.replace(/.*ON\s+/i, '').split(/\s+TO\s+/i)[0] : '';
  const escaped = /`kalki\\_t\\_[a-z0-9]{8}`/i.test(verbLine || '');
  note('  target is the escaped single schema', escaped, target.slice(0, 60));
  const verbs = verbLine ? (verbLine.match(/^GRANT\s+([^ ]+(?:,\s*[^ ]+)*)/i) || [, ''])[1] : '';
  const verbSet = verbs.split(',').map((v) => v.trim().toUpperCase()).sort().join(',');
  note('  four verbs, nothing else', verbSet === 'DELETE,INSERT,SELECT,UPDATE', verbSet || 'none');
}

/** B/C: the privilege tables, which is where a hand-run repair leaves residue. */
function checkPrivilegeTables(tuser, schema, container) {
  const r = asRoot(
    `SELECT db, select_priv, insert_priv, update_priv, delete_priv, create_priv, alter_priv, drop_priv, grant_priv
       FROM mysql.db WHERE user='${tuser.replace(/[^a-z0-9_]/g, '')}'`, container);
  const line = rows(r)[0] || '';
  const parts = line.split('\t');
  const want = [schema, 'Y', 'Y', 'Y', 'Y', 'N', 'N', 'N', 'N'];
  note('mysql.db row is Y Y Y Y N N N N', parts.join(' ') === want.join(' '),
    line ? parts.join(' ') : 'no row — the grant did not land');

  for (const [table, col] of [['tables_priv', 'table_name'], ['columns_priv', 'column_name'], ['procs_priv', 'routine_name']]) {
    const q = asRoot(`SELECT ${col} FROM mysql.${table} WHERE user='${tuser.replace(/[^a-z0-9_]/g, '')}'`, container);
    note(`mysql.${table} is empty`, q.code === 0 && rows(q).length === 0,
      q.code !== 0 ? 'unreadable' : `${rows(q).length} row(s)`);
  }
}

/**
 * D–H: behaviour, as the tenant. This is the part that actually answers the question, and it is the
 * only check that would catch a grant widened somewhere other than grants.sql.in (a manual repair, a
 * mysql.* edit, a MariaDB upgrade that re-resolves a pattern).
 */
function checkTenantCannotSeeOthers(org8, secret, others, container) {
  const tuser = tenantUser(org8);
  const pw = tenantPassword(secret, org8);
  const schema = tenantSchema(org8);

  // if this fails the derivation is wrong, not the grant — every probe below would then be noise
  const canary = runSql(`SELECT COUNT(*) AS c FROM \`${schema}\`.osint_entities;`,
    { user: tuser, password: pw, db: schema, container });
  note(`${tuser} can open its own schema`, canary.code === 0,
    canary.code === 0 ? `${rows(canary)[0] ?? '?'} entity rows` : `errno ${errnoOf(canary) ?? 'unknown'}`);

  // The canary separates "the grant is wrong" from "we never got in". A 1146 here still proves the
  // login worked (an empty schema, which checkSchemaIsPopulated reports), so only 1045/1044 stop the
  // probes below — reporting errno 1045 as a denied cross-read would be the dangerous misread, because
  // it looks like a pass for the boundary and a fail for nothing.
  const authErr = errnoOf(canary);
  if (canary.code !== 0 && (authErr === 1045 || authErr === 1044 || authErr === null)) {
    note(`${tuser}: probes skipped`, false,
      `login to ${schema} failed (errno ${authErr ?? 'no client'}) — wrong secret or wrong handle, so nothing below was proved`);
    return;
  }

  const control = runSql(`SELECT COUNT(*) FROM \`${CONTROL_SCHEMA}\`.users;`, { user: tuser, password: pw, container });
  const ce = errnoOf(control);
  const controlOk = control.code !== 0 && ce === DENIED;
  note('cannot read kalki_control.users', controlOk,
    control.code === 0 ? 'READ SUCCEEDED — CRITICAL' : `errno ${ce ?? '?'}${ce === 1146 ? ' (visibility, not privilege — not a proof)' : ''}`);

  const settings = runSql(`SELECT COUNT(*) FROM \`${CONTROL_SCHEMA}\`.org_credentials;`, { user: tuser, password: pw, container });
  note('cannot read org_credentials', settings.code !== 0 && errnoOf(settings) === DENIED,
    settings.code === 0 ? 'READ SUCCEEDED — every connector token on the box' : `errno ${errnoOf(settings) ?? '?'}`);

  for (const other of others) {
    if (other === org8) continue;
    const r = runSql(`SELECT COUNT(*) FROM \`${tenantSchema(other)}\`.osint_entities;`, { user: tuser, password: pw, container });
    note(`cannot read tenant ${other}`, r.code !== 0 && errnoOf(r) === DENIED,
      r.code === 0 ? `READ SUCCEEDED — ${rows(r)[0]} rows of another client's leads` : `errno ${errnoOf(r) ?? '?'}`);
  }

  // CREATE is not in the four verbs, so a tenant cannot widen its own surface (§2, grants.sql.in rule 1)
  const probe = `_verify_probe_${org8}`;
  const ddl = runSql(`CREATE TABLE \`${schema}\`.\`${probe}\` (id INT);`, { user: tuser, password: pw, container });
  if (ddl.code === 0) {
    runSql(`DROP TABLE \`${schema}\`.\`${probe}\`;`, { user: tuser, password: pw, container });
    note('cannot create a table', false, 'CREATE SUCCEEDED — dropped the probe; the boundary is gone');
  } else {
    note('cannot create a table', errnoOf(ddl) === DENIED, `errno ${errnoOf(ddl) ?? '?'}`);
  }

  const dbs = runSql('SHOW DATABASES;', { user: tuser, password: pw, container });
  const visible = rows(dbs).filter((d) => d.startsWith('kalki_t_'));
  note('SHOW DATABASES lists only its own schema', visible.length === 1 && visible[0] === schema,
    visible.join(', ') || 'none');

  const isq = runSql(
    `SELECT DISTINCT table_schema FROM information_schema.tables
       WHERE table_schema LIKE 'kalki\\_t\\_%' AND table_schema <> '${schema}';`,
    { user: tuser, password: pw, container });
  note('information_schema hides other tenants', isq.code === 0 && rows(isq).length === 0,
    rows(isq).length ? `visible: ${rows(isq).join(', ')}` : 'no foreign schema named');
}

/** I: the empty-schema bug CONTRACT §2.2 records — a tenant that signs in to nothing. */
function checkSchemaIsPopulated(org8, container) {
  const schema = tenantSchema(org8);
  const r = asRoot(
    `SELECT table_name FROM information_schema.tables WHERE table_schema='${schema}'`, container);
  const have = new Set(rows(r).map((t) => t.toLowerCase()));
  const missing = EXPECTED_TABLES.filter((t) => !have.has(t));
  note(`${schema} has all ${EXPECTED_TABLES.length} tenant tables`, missing.length === 0,
    missing.length ? `missing: ${missing.join(', ')}` : `${have.size} present`);

  const trg = asRoot(
    `SELECT trigger_name FROM information_schema.triggers WHERE trigger_schema='${schema}'`, container);
  note(`${schema} has the unread-count triggers`, rows(trg).length >= 2, `${rows(trg).length} trigger(s)`);
}

/* ------------------------------------------------------------------ main ---- */

function parseArgs(argv) {
  const opts = {};
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const key = a.slice(2).replace(/-([a-z])/g, (_m, c) => c.toUpperCase());
    if (key === 'all' || key === 'self') { opts[key] = true; continue; }
    opts[key] = argv[i + 1];
    i += 1;
  }
  return opts;
}

function listOrgs(container) {
  const r = asRoot(`SELECT org8 FROM \`${CONTROL_SCHEMA}\`.orgs ORDER BY created_at`, container);
  return rows(r).filter((o) => ORG8_RE.test(o));
}

/**
 * Argument shape is settled before the env file is read, so `--org8` typed as a schema name reports
 * the typo rather than the operator's missing compose/.env — two mistakes at once is one too many.
 */
function main() {
  const opts = parseArgs(process.argv.slice(2));
  const container = opts.container || 'kalki-mariadb';

  if (!opts.all && !opts.org8) {
    process.stdout.write('usage: node scripts/verify-tenant.mjs --org8 <handle> [--against <handle>] | --all\n');
    return 2;
  }
  const bad = (flag, val) => {
    process.stderr.write(`\nrefusing: ${flag} wants an 8-char handle [a-z0-9]{8}, not '${val}'\n`);
    return 2;
  };
  if (opts.org8 && !ORG8_RE.test(opts.org8)) return bad('--org8', opts.org8);
  // a schema name here would probe `kalki_t_kalki_t_…`, fail with 1049, and read as a broken boundary
  if (opts.against && !ORG8_RE.test(opts.against)) return bad('--against', opts.against);

  const env = loadEnv(resolve(ROOT, opts.env || 'compose/.env'));
  const secret = need(env, 'KALKI_TENANT_DB_SECRET', 'verify-tenant derives the tenant password, it never reads it from a table');

  const health = asRoot('SELECT VERSION()', container);
  if (health.code !== 0) {
    process.stderr.write(`\ncannot reach mariadb in ${container}: ${(health.err || 'no output').split('\n')[0]}\n`);
    return 3;
  }
  process.stdout.write(`kalki-verify-tenant · mariadb ${rows(health)[0]} · container ${container}\n`);
  process.stdout.write(`secrets: KALKI_TENANT_DB_SECRET set (${secret.length} chars), never printed\n`);

  let targets = [];
  let others = [];
  if (opts.all) {
    targets = listOrgs(container);
    if (!targets.length) {
      process.stderr.write('\nno orgs in kalki_control.orgs — run kalki-provision.mjs bootstrap first\n');
      return 2;
    }
  } else {
    targets = [opts.org8];
    const all = listOrgs(container);
    others = opts.self ? [] : all.filter((o) => o !== opts.org8);
    if (!others.length && !opts.against) {
      process.stdout.write('\nnote: no second tenant on the box, so the cross-tenant read is not proved by this run.\n');
      process.stdout.write('      provision a throwaway staging org (CONTRACT §8.6) and re-run --all for that proof.\n');
    }
  }
  if (opts.against) others = [opts.against, ...others.filter((o) => o !== opts.against)];

  for (const org8 of targets) {
    const schema = tenantSchema(org8);
    section(`tenant ${org8} · ${schema}`);
    const exists = asRoot(`SELECT 1 FROM information_schema.schemata WHERE schema_name='${schema}'`, container);
    if (rows(exists).length === 0) {
      note(`${schema} exists`, false, 'no such schema — was the tenant provisioned?');
      continue;
    }
    note(`${schema} exists`, true, '');
    checkGrants(org8, tenantUser(org8), container);
    checkPrivilegeTables(tenantUser(org8), schema, container);
    checkTenantCannotSeeOthers(org8, secret, others.length ? others : targets.filter((o) => o !== org8), container);
    checkSchemaIsPopulated(org8, container);
  }

  section('result');
  for (const r of results) {
    process.stdout.write(`  ${r.ok ? 'ok  ' : 'FAIL'}  ${r.name.padEnd(pad)}  ${r.detail || ''}\n`);
  }
  const failed = results.filter((r) => !r.ok);
  process.stdout.write(`\n${failed.length === 0 ? 'PASS' : 'BOUNDARY NOT PROVEN'}: ${results.length - failed.length}/${results.length} assertions held\n`);
  if (failed.length) {
    process.stdout.write('\nThe tenancy claim in CONTRACT §2 is structural, and one of its load-bearing\n' +
      'statements is not true on this box. Do not onboard a client onto it.\n');
  }
  return failed.length ? 1 : 0;
}

try {
  process.exit(main());
} catch (err) {
  if (err instanceof Refuse) { process.stderr.write(`\nREFUSED: ${err.message}\n`); process.exit(2); }
  process.stderr.write(`\nFAILED: ${err && err.stack ? err.stack.split('\n').slice(0, 3).join('\n') : err}\n`);
  process.exit(1);
}
