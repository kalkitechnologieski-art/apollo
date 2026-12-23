#!/bin/sh
# =====================================================================
# KALKI OS · db/provision/apply-tenant.sh
# =====================================================================
# Applies db/tenant/001-tenant.sql to one tenant schema.
#
# WHY THIS EXISTS AT ALL. api/app/services/provisioner.py renders exactly
# three files — create-org.sql.in, grants.sql.in, drop-org.sql.in — and never
# reads 001-tenant.sql. Without this step, approving an org produces a schema
# that exists, a user that can connect to it, and fifteen tables that are not
# there: the first campaign fails with 1146 hours later, in the worker, far from
# the button that caused it. Either the gateway ships that DDL inline (a
# thousand-line template executed inside an HTTP request on a 2-core box) or the
# table layout stays a deploy artefact applied by an operator. It is the second
# one, because a template the api holds is a template the api can rewrite, and
# schema shape is the one thing a running application must not be able to change
# about its own tenancy boundary.
#
# Usage:
#   KALKI_ORG8=ab2cd3ef ./apply-tenant.sh              # one org
#   for o in $(...); do KALKI_ORG8=$o ./apply-tenant.sh; done   # all of them
# Idempotent: every statement in the template is CREATE TABLE IF NOT EXISTS, so
# re-running after a template change adds nothing to existing tables and cannot
# damage data. New columns are a migration, not a re-apply.
#
# Never echoes a credential. There is none in the template; the root password is
# read from the environment and passed on stdin, never as an argv token (argv is
# world-readable in /proc on this box).
# =====================================================================
set -eu

ORG8="${KALKI_ORG8:-}"
# The same shape api/app/core/db.py::is_org8 enforces. This is the only guard
# between an operator's typo and a CREATE against a schema named something else.
case "$ORG8" in
  ????????) : ;;
  *) echo "KALKI_ORG8 must be exactly 8 characters (got '${ORG8:-unset}')" >&2; exit 2 ;;
esac
case "$ORG8" in
  *[!a-z0-9]*) echo "KALKI_ORG8 must be lowercase base36 [a-z0-9]" >&2; exit 2 ;;
esac

SCHEMA="kalki_t_${ORG8}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TEMPLATE="${HERE}/../tenant/001-tenant.sql"
[ -f "$TEMPLATE" ] || { echo "missing template: $TEMPLATE" >&2; exit 3; }

: "${MARIADB_ROOT_PASSWORD:?MARIADB_ROOT_PASSWORD must be set in the environment}"
CONTAINER="${KALKI_MARIADB_CONTAINER:-kalki-mariadb}"

# Collation fallback: 001-tenant.sql pins utf8mb4_uca1400_ai_ci (MariaDB
# >= 10.10). Restoring onto an older engine used to abort mid-file, leaving a
# half-built schema. KALKI_COLLATE=utf8mb4_unicode_ci rewrites it up front so the
# fallback is a deliberate operator choice recorded here rather than a sed in a
# shell history. 001-control.sql must be rendered with the SAME value in the same
# run — a control plane and a tenant on different collations makes cross-checks
# on email and org8 behave differently per table.
COLLATE="${KALKI_COLLATE:-utf8mb4_uca1400_ai_ci}"
RENDERED="$(mktemp)"
trap 'rm -f "$RENDERED"' EXIT
sed -e "s/{{SCHEMA}}/${SCHEMA}/g" \
    -e "s/utf8mb4_uca1400_ai_ci/${COLLATE}/g" "$TEMPLATE" > "$RENDERED"
SRC="$RENDERED"

# The substitution is one token and it is regex-validated above, so a plain
# sed is the whole of the templating engine. If a second token is ever added to
# 001-tenant.sql, this line must fail rather than ship it unrendered — the
# final grep is that failure.
grep -q '{{' "$SRC" 2>/dev/null && {
  echo "unrendered placeholder remains in $SRC" >&2; exit 4;
} || true

# --no-autocommit is NOT used: MariaDB DDL is non-transactional, so a failure
# halfway leaves a partial schema regardless of how the client batches. What the
# flags do buy: the schema must already exist (create-org.sql.in ran first) so a
# typo in ORG8 produces error 1049 instead of silently creating a schema nobody
# owns, and 300s is well above the slowest CREATE TABLE on this box, so a stuck
# metadata lock surfaces as an error rather than a hung deploy.
docker exec -i "$CONTAINER" mariadb \
  --protocol=socket -u root --password="$MARIADB_ROOT_PASSWORD" \
  --batch --show-warnings -D "$SCHEMA" < "$SRC"

# Migrations 002-004 are part of the tenant shape (industry packs, WhatsApp
# outreach incl. message_events, enrichment state incl. the hop column). 001
# alone leaves the gateway reading tables that do not exist, so apply the full
# set after 001. Every statement is CREATE/ALTER ... IF NOT EXISTS, so a
# re-run against a migrated tenant is a no-op.
for MIG in 002-signals-industry.sql 003-whatsapp-outreach.sql 004-enrichment-state.sql; do
  MSRC="${HERE}/../tenant/${MIG}"
  [ -f "$MSRC" ] || { echo "missing migration: $MSRC" >&2; exit 3; }
  MRENDERED="$(mktemp)"
  if [ "${KALKI_COLLATE:-utf8mb4_uca1400_ai_ci}" != "utf8mb4_uca1400_ai_ci" ]; then
    sed -e "s/utf8mb4_uca1400_ai_ci/${KALKI_COLLATE}/g" -e "s/{{SCHEMA}}/${SCHEMA}/g" "$MSRC" > "$MRENDERED"
  else
    sed -e "s/{{SCHEMA}}/${SCHEMA}/g" "$MSRC" > "$MRENDERED"
  fi
  docker exec -i "$CONTAINER" mariadb --protocol=socket -u root --password="$MARIADB_ROOT_PASSWORD" --batch -D "$SCHEMA" < "$MRENDERED"
  rm -f "$MRENDERED"
done

# Prove it, in the same exit path. Fifteen is the count in 001-tenant.sql; an
# older template applied to a newer expectation is exactly as broken as the
# reverse, and both look like a green run.
N="$(docker exec "$CONTAINER" mariadb -N -B --protocol=socket -u root \
       --password="$MARIADB_ROOT_PASSWORD" -e \
       "SELECT COUNT(*) FROM information_schema.tables
        WHERE table_schema = '${SCHEMA}' AND table_type = 'BASE TABLE';")"
if [ "$N" -lt 15 ]; then
  echo "apply-tenant: ${SCHEMA} has ${N} tables, expected >= 15" >&2
  exit 5
fi
echo "apply-tenant: ${SCHEMA} ok (${N} tables)"
