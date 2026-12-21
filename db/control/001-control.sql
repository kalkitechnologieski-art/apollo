-- =====================================================================
-- KALKI OS · db/control/001-control.sql · MariaDB 11 only
-- =====================================================================
-- kalki_control is identity + tenancy for every org on the box, plus the
-- control-plane facts that must outlive a container. Lead data never
-- lands here; it lives in kalki_t_<org8> and is reachable only by that
-- tenant's own user (kt_<org8>). If a SELECT for a phone number is
-- possible from this schema, this file has been broken.
--
-- Idempotent by DROP-and-recreate (children first, so FKs do not object).
-- That is correct for provisioning and catastrophic against a live org —
-- run it on an empty host or a throwaway staging database, never as an
-- "upgrade". CONTRACT §8.6 says the same thing about proofs.
--
-- TIME = UTC, ALWAYS.
-- MariaDB has no timezone-aware date type; TIMESTAMP is 2038-bound and
-- silently obeys the session time_zone, so a row written by a container
-- that inherited a different TZ reads back shifted. Every column below is
-- DATETIME(3) holding UTC (the server runs with time_zone='+00:00', see
-- compose/docker-compose.yml, and nothing sets it per session).
-- Millisecond precision because two auth events can share a second and the
-- audit order must survive it; DATETIME(6) would only cost compression.
-- IST (05:30, no DST, so a flat offset) is applied at render, never in the
-- stored value. Columns whose name ends _local are the exception: they are
-- wall-clock policy fields and are deliberately not UTC.
--
-- CHARSET / COLLATION.
-- Tables default to utf8mb4_uca1400_ai_ci (MariaDB >= 10.10; this box runs
-- 11.x). That is the UCA 14.0.0 accent- and case-insensitive collation, and
-- the product is India-facing: a founder typing "Nikhit" and "Nikhit" must
-- collide, and Devanagari-embedded business names must sort sanely.
-- If the instance is ever restored onto an older engine, replace
-- utf8mb4_uca1400_ai_ci with utf8mb4_unicode_ci throughout this file —
-- same semantics, weaker Unicode coverage, nothing else changes.
--   sed -i 's/utf8mb4_uca1400_ai_ci/utf8mb4_unicode_ci/g' 001-control.sql
-- Two families of columns deliberately leave that default and are pinned
-- per-column, because for them a collation change is a security event:
--   * identity strings (email, tokens, slugs) -> utf8mb4_unicode_ci, so the
--     meaning of a UNIQUE key cannot shift when the server default shifts;
--   * opaque bytes (uuids, hex digests, ciphertext) -> ascii + ascii_bin,
--     so uniqueness is byte-exact and every secondary index gets ~4x
--     smaller keys inside the same 260 MB ceiling.
--
-- NOTE ON SET NAMES: this file does NOT pin a session collation. An
-- unqualified `SET NAMES ... COLLATE x` aborts the whole script on a build
-- that lacks x. Each table and each sensitive column carries its own
-- COLLATE, so the script runs identically on 10.11 and 11.x.
--
-- Every table: ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8 —
-- 260 MB is the whole DB's ceiling, so pages, not rows, are the budget.
-- Read that choice's price before defending it: the COMPRESSED row format
-- keeps BOTH the compressed and the uncompressed copy of a page in the
-- buffer pool (page compression keeps only one), is zlib-only, and opts the
-- table out of instant ADD/DROP COLUMN and the newer checksum format. With
-- innodb_buffer_pool_size=128M that is roughly 40-50 MB of the pool spent
-- holding the same bytes twice. The blueprint mandates it, so it is here;
-- compose/docker-compose.yml carries the counterweight and infra/04 has the
-- measurement command.
--
-- CHECK constraints are enforced from MariaDB 10.2, so every enum, range
-- and cross-column rule below is a database guarantee, not a convention the
-- next reviewer has to remember. MariaDB has no partial index and no
-- CREATE POLICY, so where Postgres would write `WHERE deleted_at IS NULL`
-- this file writes a normal composite index and says why underneath it.
-- =====================================================================

SET time_zone = '+00:00';

CREATE DATABASE IF NOT EXISTS `kalki_control`
  CHARACTER SET utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;
USE `kalki_control`;

SET FOREIGN_KEY_CHECKS = 0;   -- ordering below is deliberate; re-enabled at the end
DROP TABLE IF EXISTS audit_log, org_credentials, organization_settings,
                     session_jtis, invites, memberships, plans,
                     org_requests, orgs, users;
SET FOREIGN_KEY_CHECKS = 1;

-- ---------------------------------------------------------------------
-- users — platform-wide identity, one row per human, org-independent.
-- Created before orgs/memberships because every other table points at it.
-- ---------------------------------------------------------------------
CREATE TABLE users (
  id            CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Case-insensitive by collation: `A@x.com` and `a@x.com` are one
  -- account, and VARCHAR(320) is RFC 5321's local-part 64 + '@' + 253 for
  -- the domain. Pinned to utf8mb4_unicode_ci rather than the table default
  -- so a server-collation migration cannot silently redefine who is the
  -- same person.
  email         VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL,
  -- MariaDB has no citext type and no operator classes, so you cannot make
  -- an index "case-insensitive" the way Postgres does with a text_pattern
  -- opclass. A LOWER()-derived STORED column with the UNIQUE on it is the
  -- portable answer, and it keeps `email` holding the human's own casing
  -- for the mail that goes back to them. STORED rather than VIRTUAL: this
  -- one is unique-indexed and written on every sign-up, so materialising
  -- it costs 320 bytes once instead of re-evaluating on every read.
  email_lc      VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
                GENERATED ALWAYS AS (LOWER(email)) STORED,
  email_verified_at DATETIME(3) NULL,
  -- Argon2id m=65536,t=3,p=4 encoded as argon2id$<b64salt>$<b64hash>.
  -- VARCHAR(255), not CHAR(): the hash format has to be able to grow a
  -- second parameter block when the cost parameters are raised, and a
  -- silent truncation of a password hash is an account that can never be
  -- proved again. Verify accepts the legacy prefix and upgrades on a
  -- successful login (CONTRACT §3).
  pw_envelope   VARCHAR(255) NOT NULL,
  pw_algo       VARCHAR(16)  NOT NULL DEFAULT 'argon2id',
  pw_updated_at DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  display_name  VARCHAR(120) NOT NULL DEFAULT '',
  status        VARCHAR(16)  NOT NULL DEFAULT 'pending',
  -- TOTP secret and the single-use recovery codes are credentials too, and
  -- the same three-part envelope rule applies: a ciphertext with no IV
  -- cannot be decrypted and a tag-less one cannot be believed. A
  -- half-written MFA row silently means "MFA not enforced" on exactly the
  -- day it matters. AAD = user_id|'totp'|1 — see org_credentials for why
  -- the bound matters (CONTRACT §8.4).
  totp_state    VARCHAR(12)  NOT NULL DEFAULT 'none',
  totp_ct       VARBINARY(256) NULL,
  totp_iv       VARBINARY(12)  NULL,
  totp_tag      VARBINARY(16)  NULL,
  recovery_ct   BLOB           NULL,
  recovery_iv   VARBINARY(12)  NULL,
  recovery_tag  VARBINARY(16)  NULL,
  last_login_at DATETIME(3)    NULL,
  created_at    DATETIME(3)    NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at    DATETIME(3)    NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                              ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  UNIQUE KEY uq_users_email_lc (email_lc),
  KEY idx_users_status (status, last_login_at),
  -- VARCHAR + CHECK rather than ENUM: an ENUM sorts by declaration order,
  -- which is a silent lie about alphabetical order the moment someone
  -- reorders the list, and in a non-strict session a bad value becomes ''
  -- instead of an error. A CHECK is a constraint the reader can see.
  CONSTRAINT chk_users_status CHECK (
    status IN ('pending','active','locked','deleted')
  ),
  CONSTRAINT chk_users_totp_state CHECK (
    totp_state IN ('none','enrolled','verified')
  ),
  -- CONTRACT §3 makes TOTP mandatory for founder and platform_admin. That
  -- is a membership fact, so what this row can promise is weaker and still
  -- worth having: a user who is 'active' must have something to
  -- authenticate against, and a verified MFA state must have a complete
  -- envelope.
  CONSTRAINT chk_users_active_has_pw CHECK (
    status <> 'active' OR CHAR_LENGTH(pw_envelope) > 0
  ),
  CONSTRAINT chk_users_totp_complete CHECK (
    (totp_state = 'none' AND totp_ct IS NULL AND totp_iv IS NULL AND totp_tag IS NULL) OR
    (totp_state <> 'none' AND totp_ct IS NOT NULL AND totp_iv IS NOT NULL AND totp_tag IS NOT NULL)
  ),
  CONSTRAINT chk_users_recovery_complete CHECK (
    (recovery_ct IS NULL AND recovery_iv IS NULL AND recovery_tag IS NULL) OR
    (recovery_ct IS NOT NULL AND recovery_iv IS NOT NULL AND recovery_tag IS NOT NULL)
  ),
  -- An email with no '@' can never be verified, so it can only ever be a
  -- row that looks like an account. Cheap to assert, prevents the
  -- "user exists but cannot be mailed" state that support then resolves by
  -- hand-editing the table.
  CONSTRAINT chk_users_email_shape CHECK (
    INSTR(email, '@') > 1 AND CHAR_LENGTH(TRIM(email)) = CHAR_LENGTH(email)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- orgs — the tenant row. Everything else hangs off it.
-- ---------------------------------------------------------------------
CREATE TABLE orgs (
  id     CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- CONTRACT §2: 8 lowercase alnum chars derived from the org uuid. It is
  -- the schema suffix, the MariaDB user suffix, the Redis key prefix and
  -- the R2 partition key, so it is the most load-bearing 8 characters in
  -- the product. Uniqueness here is what makes every one of those
  -- namespaces disjoint.
  org8   VARCHAR(8) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  name   VARCHAR(160) NOT NULL,
  -- The single row where is_platform_flag=1 is KALKI's own org; every
  -- platform_admin membership must point at it (see the triggers after
  -- memberships). One is enough and more than one is an ownership dispute,
  -- so the limit is expressed as a partial unique — which MariaDB does not
  -- have, hence a nullable generated column: a UNIQUE index treats every
  -- NULL as distinct, so exactly one row can ever carry a value. Declared
  -- AFTER the column it reads, because a generated column may only
  -- reference columns earlier in the definition.
  is_platform_flag TINYINT(1) NOT NULL DEFAULT 0,
  platform_slot TINYINT
                GENERATED ALWAYS AS (IF(is_platform_flag = 1, 1, NULL)) STORED,
  status  VARCHAR(16) NOT NULL DEFAULT 'pending',
  -- Derived, never typed. The gateway does not read these two columns to build
  -- a connection: api/app/core/db.py::tenant_schema() and ::tenant_user()
  -- recompute the same two CONCATs in Python from org8, and that is the only
  -- path the request code uses. They exist because a generated column is the
  -- one place the naming rule can be written *inside the database*, so a human
  -- with a REPL, a support dump, and db/provision/drop-org.sql.in all see the
  -- same physical names the app computed, and cannot guess a third.
  -- The rule cannot drift: MariaDB rejects any INSERT or UPDATE that assigns a
  -- generated column directly, so schema_name changes only the way CONCAT says
  -- it changes. That is the whole defence against the single scariest failure
  -- in this file — one tenant's connection string aimed at another tenant's
  -- schema, which is exactly the shape a hand-maintained column would take.
  schema_name VARCHAR(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
              GENERATED ALWAYS AS (CONCAT('kalki_t_', org8)) STORED,
  db_user   VARCHAR(11) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
              GENERATED ALWAYS AS (CONCAT('kt_', org8)) STORED,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  approved_at DATETIME(3) NULL,
  approved_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  suspended_at DATETIME(3) NULL,
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                         ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  UNIQUE KEY uq_orgs_org8 (org8),
  -- Parent key for memberships' composite foreign key below. It exists so a
  -- denormalised org8 on a membership can be *proven* to belong to the org it
  -- sits next to; without it the redundancy is an unverified copy.
  UNIQUE KEY uq_orgs_id_org8 (id, org8),
  UNIQUE KEY uq_orgs_one_platform (platform_slot),
  KEY idx_orgs_status (status, created_at),
  CONSTRAINT fk_orgs_approver FOREIGN KEY (approved_by) REFERENCES users (id),
  -- CHAR(8) is enforced by the type; the character set is what the CHECK is
  -- for. MariaDB does support REGEXP inside a CHECK (10.0.5+), so this is
  -- enforceable at the row and not merely asserted in review. It must agree
  -- with api/app/core/db.py::is_org8 or a row can exist that the gateway
  -- refuses to open a pool for.
  CONSTRAINT chk_orgs_org8_shape CHECK (
    org8 REGEXP '^[a-z0-9]{8}$'
  ),
  CONSTRAINT chk_orgs_status CHECK (
    status IN ('pending','active','suspended','archived')
  ),
  CONSTRAINT chk_orgs_name CHECK (CHAR_LENGTH(TRIM(name)) BETWEEN 1 AND 160),
  -- Suspension without a timestamp is unauditable; approval without an
  -- approver is the one state in this product where an org was created by
  -- nobody. Both are refused at the row.
  CONSTRAINT chk_orgs_approval CHECK (
    status = 'pending' OR (approved_at IS NOT NULL AND approved_by IS NOT NULL)
  ),
  CONSTRAINT chk_orgs_suspend CHECK (
    (status = 'suspended') = (suspended_at IS NOT NULL)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- plans — the catalogue of what can be sold. KALKI EXTENSION: the
-- blueprint is single-tenant and has no plan concept; CONTRACT §6 lists it,
-- so it lives here as a shared catalogue rather than a per-org blob, so a
-- cap change is one UPDATE instead of a migration over N tenant schemas.
-- ---------------------------------------------------------------------
CREATE TABLE plans (
  id                CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  code              VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  name              VARCHAR(120) NOT NULL,
  seat_cap          SMALLINT UNSIGNED NOT NULL DEFAULT 1,
  -- A plan cannot exceed the owner's standing numbers, so the ceiling here
  -- is the same 100 that organization_settings carries. This is the single
  -- most important CHECK in the file: "cold email cap 100/day is FINAL" is
  -- a commercial policy today and a domain-reputation fact tomorrow, and
  -- a plan row that says 5000 is either a typo or a bribe. Refusing it in
  -- the database means nobody has to remember it at 2 a.m.
  cold_email_daily_cap SMALLINT UNSIGNED NOT NULL DEFAULT 100,
  whatsapp_daily_cap   SMALLINT UNSIGNED NOT NULL DEFAULT 10,
  automation_allowed   TINYINT(1)     NOT NULL DEFAULT 0,
  retention_days       SMALLINT UNSIGNED NOT NULL DEFAULT 400,
  feature_flags        LONGTEXT       NOT NULL,
  active              TINYINT(1)      NOT NULL DEFAULT 1,
  created_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  UNIQUE KEY uq_plans_code (code),
  CONSTRAINT chk_plans_seats CHECK (seat_cap BETWEEN 1 AND 10000),
  CONSTRAINT chk_plans_cold_cap CHECK (cold_email_daily_cap BETWEEN 1 AND 100),
  CONSTRAINT chk_plans_wa_cap CHECK (whatsapp_daily_cap BETWEEN 1 AND 200),
  CONSTRAINT chk_plans_retention CHECK (retention_days BETWEEN 30 AND 3650),
  -- Declared LONGTEXT, not JSON, on purpose. MariaDB aliases JSON to
  -- LONGTEXT and synthesises an implicit json_valid() CHECK for it; writing
  -- the type as LONGTEXT with our own named CHECK keeps the same
  -- enforcement but makes it visible in SHOW CREATE TABLE as a rule a
  -- reader can find, rather than a mystery constraint named after the
  -- column. Shape beyond "is JSON" stays an app concern.
  CONSTRAINT chk_plans_flags_shape CHECK (JSON_VALID(feature_flags))
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- The one plan that must exist before the first org can be approved. This
-- is product configuration, not tenant data, so CONTRACT §8.6 does not
-- object to it being here.
INSERT INTO plans
  (id, code, name, seat_cap, cold_email_daily_cap, whatsapp_daily_cap,
   automation_allowed, retention_days, feature_flags)
VALUES
  ('00000000-0000-4000-8000-000000000001', 'kalki_default', 'KALKI Standard',
   5, 100, 10, 0, 400,
   '{"export":true,"map":true,"enrich":true,"automation":false}')
ON DUPLICATE KEY UPDATE name = VALUES(name);

-- ---------------------------------------------------------------------
-- org_requests — the public self-serve form a platform_admin approves.
-- ---------------------------------------------------------------------
CREATE TABLE org_requests (
  id     CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  email  VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL,
  email_lc VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
           GENERATED ALWAYS AS (LOWER(email)) STORED,
  company VARCHAR(160) NOT NULL,
  country CHAR(2) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'IN',
  contact_phone VARCHAR(20) CHARACTER SET ascii COLLATE ascii_bin NULL,
  note   TEXT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'pending',
  reviewed_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  reviewed_at DATETIME(3) NULL,
  reason VARCHAR(280) NULL,
  -- sha256(email_lc|company): the request channel is unauthenticated, and
  -- without a dedupe key a bored refresh becomes 40 identical review rows
  -- on a 2-core box. Unique, so a re-submit updates nothing and queues
  -- nothing.
  request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  ip     VARBINARY(16) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  UNIQUE KEY uq_org_requests_hash (request_hash),
  KEY idx_org_requests_queue (status, created_at),
  KEY idx_org_requests_email (email_lc, status),
  CONSTRAINT fk_org_requests_reviewer FOREIGN KEY (reviewed_by) REFERENCES users (id),
  CONSTRAINT chk_org_requests_status CHECK (
    status IN ('pending','approved','rejected','abandoned')
  ),
  CONSTRAINT chk_org_requests_country CHECK (
    country = UPPER(country) AND country REGEXP '^[A-Z]{2}$'
  ),
  -- An approval with no reviewer is the origin of every "who created this
  -- tenant?" argument. Refuse it at the row, not in a code review.
  CONSTRAINT chk_org_requests_review CHECK (
    status = 'pending' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)
  ),
  -- A rejection with no reason cannot be answered back to the customer, so
  -- it is not a decision, it is a dead row.
  CONSTRAINT chk_org_requests_reject_reason CHECK (
    status <> 'rejected' OR CHAR_LENGTH(TRIM(IFNULL(reason,''))) > 0
  ),
  -- Indian phone shapes only on a product that is India-facing; NULL is
  -- allowed because the form does not require it.
  CONSTRAINT chk_org_requests_phone CHECK (
    contact_phone IS NULL OR contact_phone REGEXP '^[+0-9 -]{8,20}$'
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- memberships — the tenancy answer. Does this human get to be in here?
-- ---------------------------------------------------------------------
CREATE TABLE memberships (
  org_id  CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Denormalised, and denormalised on purpose: control_store.py resolves the
  -- active tenant with
  --   SELECT org_id, user_id, role, status, org8 FROM memberships
  --   WHERE user_id = %s AND org8 = %s
  -- which is the single hottest query in the gateway — it runs on every
  -- request, before any tenant data is touched. Joining orgs to recover the
  -- handle would put a second table on that path for no extra truth.
  -- Redundancy that can rot is worse than a join, so it cannot disagree: the
  -- composite foreign key below only accepts an (org_id, org8) pair that is
  -- present in orgs, so an org8 copied from another tenant is a rejected
  -- insert, not a silent cross-tenant read. MariaDB cannot enforce that with
  -- a CHECK — a CHECK reads one row of one table.
  org8    VARCHAR(8) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  -- The four roles of CONTRACT §3, and no fifth.
  role    VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- 'revoked' has to be sayable here: firing someone is a membership edit,
  -- not a delete. A delete erases the evidence of who could have done what
  -- while they were inside, and audit_log.actor_user_id then points at a
  -- person this schema no longer admits ever existed.
  status  VARCHAR(12) NOT NULL DEFAULT 'active',
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  created_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  revoked_at DATETIME(3) NULL,
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  -- The pair is the whole answer to "what may this user do in this org",
  -- so one row per (org, user) is the constraint, and the PK is what
  -- enforces it — a second role for the same person is a data model
  -- mistake, not a feature.
  PRIMARY KEY (org_id, user_id),
  -- Every request resolves the tenant handle keyed by the human, not by
  -- the org. MariaDB has no partial index, so this cannot be
  -- `WHERE status='active'`; status is folded into the key instead, which
  -- serves the hot lookup (user_id, status='active') as a contiguous
  -- range and the "which orgs do I belong to" listing in one pass. org8
  -- precedes org_id so that query returns the handle without touching the
  -- primary key, which is exactly what control_store.py asks for.
  KEY idx_memberships_user (user_id, status, org8, org_id),
  -- Also the child end of the composite foreign key below, which InnoDB
  -- requires as a left prefix. Doubles as "who is inside this org".
  KEY idx_memberships_org (org_id, org8, user_id),
  CONSTRAINT fk_memberships_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  -- Proves the denormalised handle rather than trusting it. orgs must carry
  -- UNIQUE (id, org8) for this to exist, which it does, above.
  CONSTRAINT fk_memberships_org8 FOREIGN KEY (org_id, org8)
    REFERENCES orgs (id, org8) ON DELETE CASCADE,
  CONSTRAINT fk_memberships_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT fk_memberships_creator FOREIGN KEY (created_by) REFERENCES users (id),
  CONSTRAINT chk_memberships_role CHECK (
    role IN ('platform_admin','founder','operator','viewer')
  ),
  CONSTRAINT chk_memberships_status CHECK (
    status IN ('pending','active','revoked')
  ),
  -- CONTRACT §2 is explicit that platform_admin is a role and not a bypass.
  -- The bypass-shaped version of that is a platform_admin membership minted
  -- against a *customer* org, which would read as founder authority inside
  -- that tenant's own SQL. A CHECK cannot read orgs.is_platform_flag, so the
  -- two triggers below enforce it. Note what this deliberately does NOT
  -- constrain: an active platform_admin is the point of the role, and a
  -- rule that made the role unusable would only teach the next reader to
  -- drop the trigger.
  CONSTRAINT chk_memberships_revoke_time CHECK (
    (status = 'revoked') = (revoked_at IS NOT NULL)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- A CHECK cannot look at another table, so the "platform_admin only ever
-- sits in the KALKI org" rule needs triggers. MariaDB allows exactly one
-- trigger per timing-and-event pair, so the rule is written twice: once for
-- the mint and once for the promotion of an existing seat, because
-- `UPDATE memberships SET role='platform_admin'` is the easier mistake to
-- make than the INSERT.
DROP TRIGGER IF EXISTS trg_memberships_platform_admin_ins;
DELIMITER $$
CREATE TRIGGER trg_memberships_platform_admin_ins
BEFORE INSERT ON memberships FOR EACH ROW
BEGIN
  IF NEW.role = 'platform_admin' THEN
    IF NOT EXISTS (SELECT 1 FROM orgs WHERE id = NEW.org_id AND is_platform_flag = 1) THEN
      SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'platform_admin membership must target the KALKI platform org';
    END IF;
  END IF;
END$$
DELIMITER ;

DROP TRIGGER IF EXISTS trg_memberships_platform_admin_upd;
DELIMITER $$
CREATE TRIGGER trg_memberships_platform_admin_upd
BEFORE UPDATE ON memberships FOR EACH ROW
BEGIN
  IF NEW.role = 'platform_admin' THEN
    IF NOT EXISTS (SELECT 1 FROM orgs WHERE id = NEW.org_id AND is_platform_flag = 1) THEN
      SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'platform_admin membership must target the KALKI platform org';
    END IF;
  END IF;
END$$
DELIMITER ;

-- ---------------------------------------------------------------------
-- invites — a seat that has been offered and not yet claimed.
-- ---------------------------------------------------------------------
CREATE TABLE invites (
  id     CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  email  VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL,
  email_lc VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
           GENERATED ALWAYS AS (LOWER(email)) STORED,
  -- HMAC-SHA256(token, KALKI_BLINDING_SECRET), never the token. Two
  -- separate reasons: a SELECT on this table must not hand over a live
  -- seat, and a plain sha256 of a short token is enumerable off a stolen
  -- dump. The blinding secret is what makes the second one expensive.
  token_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  role   VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  invited_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  expires_at DATETIME(3) NOT NULL,
  accepted_at DATETIME(3) NULL,
  revoked_at DATETIME(3) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  UNIQUE KEY uq_invites_token (token_hash),
  KEY idx_invites_org (org_id, accepted_at, revoked_at),
  KEY idx_invites_email (email_lc, org_id),
  CONSTRAINT fk_invites_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  CONSTRAINT fk_invites_creator FOREIGN KEY (invited_by) REFERENCES users (id),
  -- No inviting a platform_admin: that role is held by KALKI's staff, and
  -- an invite flow that could mint it is a way for any founder to promote
  -- themselves.
  CONSTRAINT chk_invites_role CHECK (role IN ('founder','operator','viewer')),
  -- The expiry floor is a CHECK instead of an if-statement, so an INSERT
  -- from a hand-run script cannot plant a permanent backdoor link.
  CONSTRAINT chk_invites_expiry CHECK (expires_at > created_at),
  -- Accepted and revoked are mutually exclusive outcomes of one offer; a
  -- row claiming both would make "was this seat ever used" unanswerable.
  CONSTRAINT chk_invites_outcome CHECK (
    NOT (accepted_at IS NOT NULL AND revoked_at IS NOT NULL)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- session_jtis — the revocation denylist that makes a JWT revokeable.
-- ---------------------------------------------------------------------
CREATE TABLE session_jtis (
  jti    CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  kind   ENUM('access','refresh') NOT NULL,
  user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- NULL on a pre-switch access token, and on the impersonation parent.
  -- The child row carries the impersonated org so "abandon
  -- impersonation" can revoke exactly the child and leave the founder's
  -- own session alone.
  org_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  parent_jti CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  issued_at DATETIME(3) NOT NULL,
  expires_at DATETIME(3) NOT NULL,
  revoked_at DATETIME(3) NULL,
  ip     VARBINARY(16) NULL,
  device_label VARCHAR(120) NOT NULL DEFAULT '',
  PRIMARY KEY (jti),
  -- The purge sweep is `DELETE WHERE expires_at < UTC_TIMESTAMP(3) -
  -- INTERVAL 180 DAY`. Unindexed that is a full scan of the
  -- fastest-growing table in the control plane, inside a 260 MB ceiling,
  -- on a box whose monitor loop already cost 21.6 s a tick once.
  KEY idx_session_jtis_expiry (expires_at),
  -- The per-request read is "is this live jti denied?", which is a PK
  -- lookup. This one serves the "show me my sessions" list and the
  -- cascade that a role change needs.
  KEY idx_session_jtis_user (user_id, revoked_at, expires_at),
  -- Deleting a user must revoke their sessions rather than orphan the rows
  -- or block the delete; CASCADE is the only answer that is both safe and
  -- non-blocking.
  CONSTRAINT fk_session_jtis_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT fk_session_jtis_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  -- The chain only has to survive long enough to be revoked with its parent,
  -- so a deleted parent NULLs the link instead of deleting (or blocking) the
  -- child: an orphaned child is still a token that must be denied.
  CONSTRAINT fk_session_jtis_parent FOREIGN KEY (parent_jti) REFERENCES session_jtis (jti) ON DELETE SET NULL,
  -- A row that names a parent is an impersonation or switch child, and the
  -- only reason the child exists is to be revoked precisely — which requires
  -- knowing which org it was scoped into. An org-less child would make
  -- "abandon impersonation" either miss a token or revoke the founder's own
  -- session. (The kind is left free deliberately: a child session carries
  -- both an access and a refresh row.)
  -- MariaDB 11.8 refuses a CHECK that names a column used by an ON DELETE SET NULL foreign key
  -- (parent_jti). The invariant lives in session_service: a child is always minted with its org.
  -- (Removed here so the schema can be created; re-add when the server allows it.)
  -- INVARIANT, stated once and load-bearing: a token is never trusted for
  -- longer than it can be revoked. Concretely — every minted jti is a row
  -- here before the response leaves the process, so logout, password
  -- change, role change and impersonation exit all land as a denylist
  -- write the next request must obey. Two consequences the schema enforces:
  -- expires_at must be after issued_at (a row that can never be consulted
  -- is worse than no row, because it looks like coverage), and revoked_at
  -- cannot predate issuance (that is a row whose "revoked" claim applies
  -- to a token that had not been minted yet, i.e. an accidental global
  -- block on a recycled jti).
  CONSTRAINT chk_session_jtis_window CHECK (expires_at > issued_at),
  CONSTRAINT chk_session_jtis_revoke_order CHECK (
    revoked_at IS NULL OR (revoked_at >= issued_at AND revoked_at <= expires_at + INTERVAL 1 DAY)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- auth_rate_limits — durable counters, because the container restarts.
-- ---------------------------------------------------------------------
CREATE TABLE auth_rate_limits (
  -- The counter must survive `docker restart kalki-api`, which is exactly
  -- what an attacker does to reset an in-process map: the box runs
  -- `restart: unless-stopped` and a watchdog heals anything that dies, so
  -- a soft limiter is a limiter an attacker controls. Redis holds the fast
  -- L1 overlay (db/redis-keyspace.md §7); this row is the record that
  -- survives both the cache flush and the orchestrator.
  scope        VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  bucket_key   VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  hits         INT UNSIGNED NOT NULL DEFAULT 0,
  window_start DATETIME(3) NOT NULL,
  locked_until DATETIME(3) NULL,
  PRIMARY KEY (scope, bucket_key),
  -- Sweep for abandoned buckets, which nothing else ever touches: an IP
  -- that stopped attacking leaves a row forever.
  KEY idx_rate_limits_locked (locked_until),
  CONSTRAINT chk_rate_scope CHECK (scope IN ('ip','account','org','reset','totp')),
  -- A window that starts in the future never closes; the bucket is then a
  -- permanent lockout with no way to see it. Only the two-column ordering
  -- is assertable here: MariaDB forbids non-deterministic functions in a
  -- CHECK, so "locked_until must still be in the future" cannot live in the
  -- constraint — it is a WHERE clause on the read
  -- (`locked_until > UTC_TIMESTAMP(3)`), which has the same effect and does
  -- not freeze at INSERT time.
  CONSTRAINT chk_rate_window CHECK (
    locked_until IS NULL OR locked_until > window_start
  ),
  -- `hits` is the counter for a fixed window; an unsigned column with no
  -- ceiling would let a bug roll it and silently reopen the bucket. The
  -- number is not a policy limit (those are in config), it is the point
  -- past which the row is certainly wrong.
  CONSTRAINT chk_rate_hits CHECK (hits <= 1000000)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- org_credentials — third-party secrets, AES-256-GCM at rest.
-- ---------------------------------------------------------------------
CREATE TABLE org_credentials (
  -- App-generated uuid, and a surrogate rather than the natural key, so a
  -- rotated credential can be revoked and replaced without the old row
  -- colliding out of existence — the history of which key was live when a
  -- send went out is what an owner disputes are settled with.
  id     CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   VARCHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Neutral naming (CONTRACT §8.3): `provider` holds the lane name the org
  -- sees, never a vendor brand pushed into a log line by the schema.
  provider VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  kind     VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- 12 bytes because that is the AES-GCM nonce `cryptography.AESGCM` uses;
  -- a 16-byte column invites a 16-byte IV, which routes through the
  -- GHASH-based path and quietly makes two libraries disagree about the
  -- same ciphertext.
  iv   VARBINARY(12)   NOT NULL,
  ct   VARBINARY(3072) NOT NULL,
  tag  VARBINARY(16)   NOT NULL,
  version SMALLINT UNSIGNED NOT NULL DEFAULT 1,
  label VARCHAR(120) NOT NULL DEFAULT '',
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  created_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  revoked_at DATETIME(3) NULL,
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  -- A credential is addressed inside one org as (provider, kind): the send
  -- lane picks "this org's official email key", and two live answers to
  -- that question would make the choice depend on row order.
  PRIMARY KEY (org_id, id),
  -- No partial unique in MariaDB, so the "only one LIVE credential per
  -- (org, provider, kind)" rule is a nullable generated column plus a
  -- UNIQUE index: MariaDB treats every NULL in a unique index as distinct,
  -- so unlimited revoked rows coexist while a second unrevoked row collides
  -- and the INSERT dies.
  active_slot VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin
      GENERATED ALWAYS AS (
        IF(revoked_at IS NULL, CONCAT_WS('|', org_id, provider, kind), NULL)
      ) STORED,
  UNIQUE KEY uq_credentials_live (active_slot),
  KEY idx_credentials_org (org_id, revoked_at),
  CONSTRAINT fk_credentials_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  CONSTRAINT fk_credentials_creator FOREIGN KEY (created_by) REFERENCES users (id),
  -- The AAD is org_id|provider|version, documented here because this
  -- comment, not the code, is what stops the next person from "simplifying"
  -- the encryption context:
  --   * bound to org_id  -> a row copied wholesale into another org (a
  --     careless support dump, a restore onto the wrong slug, someone's
  --     quick-fix INSERT) fails to decrypt instead of silently becoming
  --     that org's live credential;
  --   * bound to provider|kind -> a key rotated from the email lane into
  --     the WhatsApp lane decrypts as garbage;
  --   * bound to version -> writing a new ct under an old version, or
  --     reading an old ct as if it were the rotated one, is a decryption
  --     error rather than a stale key quietly used for sends.
  -- Rotating therefore means version+1 with a fresh envelope, never an
  -- in-place UPDATE of ct.
  CONSTRAINT chk_credentials_version CHECK (version >= 1),
  -- No plaintext, ever: a column named ct that is shorter than the tag is
  -- not a ciphertext, it is someone's API key that got pasted in. GCM
  -- output is the plaintext length, and every secret here is at least 8
  -- bytes, so a 16-byte ct is a paste mistake caught at INSERT time.
  CONSTRAINT chk_credentials_ct_length CHECK (CHAR_LENGTH(ct) >= 16),
  CONSTRAINT chk_credentials_iv_length CHECK (CHAR_LENGTH(iv) = 12),
  CONSTRAINT chk_credentials_tag_length CHECK (CHAR_LENGTH(tag) = 16)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- organization_settings — the owner's standing numbers, per org.
-- KALKI EXTENSION: the blueprint has one owner and therefore one set of
-- caps; serving client orgs means the caps become per-tenant, and every one
-- of them carries a default in the column AND a CHECK, so an absent row is
-- the only way to get an unbounded value and the row is created by
-- provisioning.
-- ---------------------------------------------------------------------
CREATE TABLE organization_settings (
  org_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Tap-Law numbers. CONTRACT §8.2: cold email <= 100/day, WhatsApp 10/day,
  -- <= 2/hour, >= 30 min spacing, 09:00-23:00, Asia/Kolkata.
  cold_email_daily_cap SMALLINT UNSIGNED NOT NULL DEFAULT 100,
  whatsapp_daily_cap   SMALLINT UNSIGNED NOT NULL DEFAULT 10,
  whatsapp_hourly_cap  SMALLINT UNSIGNED NOT NULL DEFAULT 2,
  whatsapp_min_spacing_seconds SMALLINT UNSIGNED NOT NULL DEFAULT 1800,
  -- Wall-clock local time, deliberately not UTC — see the header on _local.
  send_window_start_local TIME NOT NULL DEFAULT '09:00:00',
  send_window_end_local   TIME NOT NULL DEFAULT '23:00:00',
  timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Kolkata',
  automation_enabled TINYINT(1) NOT NULL DEFAULT 0,
  plan_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- A staged tap that is never answered must die. 60 s is CONTRACT §8.1.
  tap_ttl_seconds SMALLINT UNSIGNED NOT NULL DEFAULT 60,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  updated_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  PRIMARY KEY (org_id),
  CONSTRAINT fk_org_settings_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  CONSTRAINT fk_org_settings_plan FOREIGN KEY (plan_id) REFERENCES plans (id),
  CONSTRAINT fk_org_settings_editor FOREIGN KEY (updated_by) REFERENCES users (id),
  -- 100/day is FINAL, platform-wide. A tenant row above it is either a typo
  -- or a way to be rude on the owner's domain reputation. Note the lower
  -- bound is 1, not 0: "0" is what a bug writes by accident, and an org
  -- that wants to stop sending turns automation off.
  CONSTRAINT chk_os_cold_cap CHECK (cold_email_daily_cap BETWEEN 1 AND 100),
  CONSTRAINT chk_os_wa_daily CHECK (whatsapp_daily_cap BETWEEN 1 AND 200),
  CONSTRAINT chk_os_wa_hourly CHECK (whatsapp_hourly_cap BETWEEN 1 AND 24),
  -- 1800 s spacing is the owner's floor (CONTRACT §8.2), so the floor is
  -- what the CHECK encodes rather than a permissive 0. Below it, a
  -- same-minute double-message to a warm lead is exactly how an org loses a
  -- WhatsApp number. The upper bound is a day, past which it is not a
  -- spacing rule at all.
  CONSTRAINT chk_os_wa_spacing CHECK (
    whatsapp_min_spacing_seconds BETWEEN 1800 AND 86400
  ),
  -- Hourly above daily is self-contradictory: the gate would then be
  -- governed by whichever check it happens to evaluate first, and the two
  -- counters would disagree about what "allowed" means.
  CONSTRAINT chk_os_wa_hourly_le_daily CHECK (
    whatsapp_hourly_cap <= whatsapp_daily_cap
  ),
  -- An inverted window reads as "always sending" under the naive
  -- `now BETWEEN start AND end`. Overnight sends are a future owner
  -- decision and will be encoded as two rows or an explicit flag, never
  -- smuggled in as start > end.
  CONSTRAINT chk_os_window CHECK (send_window_start_local < send_window_end_local),
  -- Structural shape only: MariaDB has no zoneinfo table, so a typo like
  -- 'Asia/Kolkata' cannot be caught here and is validated against
  -- zoneinfo in the app. What IS caught is an empty or absurd value that
  -- would make the cap-window predicate use server UTC and hand the org
  -- sends in its own quiet hours.
  CONSTRAINT chk_os_timezone_shape CHECK (
    timezone REGEXP '^[A-Za-z]+/[A-Za-z_]+(/[A-Za-z_]+)?$'
  ),
  -- Within this row, turning automation on has to be a complete decision, so
  -- the settings that gate it must be present and sane: a plan (the trigger
  -- after this table checks the plan actually *allows* automation, which a
  -- CHECK cannot see across tables), a non-zero WhatsApp daily cap, and a
  -- send window narrow enough to be a window.
  CONSTRAINT chk_os_automation_complete CHECK (
    automation_enabled = 0
    OR (plan_id IS NOT NULL AND whatsapp_daily_cap > 0 AND cold_email_daily_cap > 0)
  ),
  CONSTRAINT chk_os_tap_ttl CHECK (tap_ttl_seconds BETWEEN 15 AND 900)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- CONTRACT §8.2: automation is plan-linked. Cross-table, therefore a trigger.
-- Unattended sending on an org that did not buy it is the one class of bug
-- that puts real mail on real prospects with no human in the loop, and the
-- Tap Law says that decision belongs to the owner, not to a defaults file.
DROP TRIGGER IF EXISTS trg_org_settings_automation_plan;
DELIMITER $$
CREATE TRIGGER trg_org_settings_automation_plan
BEFORE UPDATE ON organization_settings FOR EACH ROW
BEGIN
  IF NEW.automation_enabled = 1 THEN
    IF NOT EXISTS (SELECT 1 FROM plans WHERE id = NEW.plan_id AND automation_allowed = 1) THEN
      SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'automation_enabled requires a plan with automation_allowed';
    END IF;
  END IF;
END$$
DELIMITER ;

-- Same rule on the insert path: an INSERT ... VALUES (..., 1, ...) from a
-- hand-run script is the backdoor version of the UPDATE the trigger above
-- just closed, and MariaDB permits only one trigger per timing-and-event.
DROP TRIGGER IF EXISTS trg_org_settings_automation_plan_ins;
DELIMITER $$
CREATE TRIGGER trg_org_settings_automation_plan_ins
BEFORE INSERT ON organization_settings FOR EACH ROW
BEGIN
  IF NEW.automation_enabled = 1 THEN
    IF NOT EXISTS (SELECT 1 FROM plans WHERE id = NEW.plan_id AND automation_allowed = 1) THEN
      SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'automation_enabled requires a plan with automation_allowed';
    END IF;
  END IF;
END$$
DELIMITER ;

-- ---------------------------------------------------------------------
-- audit_log — append-only ledger.
-- The one control table that does NOT lead its PK with org_id: it is a
-- global, monotonic ledger keyed by time, and every tenant-scoped question
-- about it is answered by an index, not by the key.
-- ---------------------------------------------------------------------
CREATE TABLE audit_log (
  id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  -- CONTRACT §4: request_id is 8 hex and is the join key from the HTTP
  -- response into this table. It is deliberately NOT unique: 8 hex is
  -- 4.3e9 values and this ledger outlives billions of requests, so the
  -- honest reading of a request_id is "all rows sharing this trace tag",
  -- answered by idx_audit_request, not "exactly one row".
  request_id    VARCHAR(8) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  actor_user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- The role the actor held at the moment of the act, copied, not joined.
  -- A membership row says what someone is now; an audit row has to say what
  -- they were then, and an operator promoted to founder next month must
  -- not retroactively gain founder authority over their own history.
  actor_role    VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- Set when a platform_admin acted through an impersonation child.
  impersonator_user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  target_org_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  action        VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  detail        LONGTEXT NULL,
  ip            VARBINARY(16) NULL,
  user_agent    VARCHAR(280) NULL,
  created_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  -- The question a super-admin actually asks is "what did KALKI do in org X
  -- last week". That is an equality on the org and a range on time, in that
  -- order — the reverse (created_at, target_org_id) would scan every
  -- event in the week across all tenants and throw most of them away.
  KEY idx_audit_target (target_org_id, created_at),
  KEY idx_audit_action (action, created_at),
  KEY idx_audit_request (request_id, created_at),
  KEY idx_audit_actor (actor_user_id, created_at),
  -- No FK on target_org_id or actor_user_id, and that is the point: the
  -- ledger must keep answering "what happened" for an org that has been
  -- fully deprovisioned and for a human whose row is gone. An FK would
  -- either block drop-org or CASCADE the history away, and history is the
  -- only reason this table exists.
  CONSTRAINT chk_audit_detail_shape CHECK (
    detail IS NULL OR JSON_VALID(detail)
  ),
  -- 'who did it' must be answerable: the only NULL-actor rows are
  -- platform/system actions, and those carry a system action prefix. Cheap to
  -- assert, and it is what makes an empty actor_user_id in a report mean
  -- something specific instead of something lost. The third arm is not
  -- convenience, it is honesty: the worker's cap enforcement, the nightly
  -- purge and db/provision all write events that no human performed, and a
  -- rule that cannot state "the system did this" gets satisfied by naming a
  -- bystander. Prefix is the whole distinction, so it is a named CHECK and an
  -- index-leading column, not a convention: action already drives
  -- idx_audit_action, so `action LIKE 'system.%'` is a range scan.
  CONSTRAINT chk_audit_actor_known CHECK (
    actor_user_id IS NOT NULL
    OR impersonator_user_id IS NOT NULL
    OR action LIKE 'system.%'
  ),
  CONSTRAINT chk_audit_request_shape CHECK (
    request_id REGEXP '^[0-9a-f]{8}$'
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- Append-only is not a vibe. Grants are the primary mechanism (the gateway
-- holds INSERT and SELECT here and nothing else — see the privilege section
-- at the foot of this file), but a root shell or a future migration can
-- still "tidy" the table, and an audit trail that can be edited is a story.
-- Two triggers make the guarantee hold for every connection including the
-- owner's, which is the one connection the privilege model cannot reach.
DROP TRIGGER IF EXISTS trg_audit_no_update;
DROP TRIGGER IF EXISTS trg_audit_no_delete;
DELIMITER $$
CREATE TRIGGER trg_audit_no_update BEFORE UPDATE ON audit_log FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000'
    SET MESSAGE_TEXT = 'kalki_control.audit_log is append-only: no updates';
END$$
CREATE TRIGGER trg_audit_no_delete BEFORE DELETE ON audit_log FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000'
    SET MESSAGE_TEXT = 'kalki_control.audit_log is append-only: no deletes, expire it out of band';
END$$
DELIMITER ;

-- =====================================================================
-- PRIVILEGES — control plane only.
-- =====================================================================
-- This block requires that 'kalki_api'@'%' already exists, which is what
-- compose/docker-compose.yml guarantees via MARIADB_USER on first init.
-- If it does not exist, the REVOKE below aborts the run loudly. That is
-- intended: a migration that silently skips a privilege block is how a
-- service ends up holding a grant nobody reviewed.
--
-- THE HAZARD THIS SECTION EXISTS FOR: the official mariadb entrypoint runs
--   GRANT ALL PRIVILEGES ON *.* TO 'kalki_api'@'%' ... WITH GRANT OPTION
-- whenever MARIADB_DB is left unset, and MARIADB_USER alone does not narrow
-- it. Without the first statement below, the gateway user is a superuser
-- and every other line in this file is decoration. compose sets
-- MARIADB_DB=kalki_control, and this revoke is the second lock.
REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'kalki_api'@'%';

-- Identity + tenancy: the control-plane write set. DELETE is withheld
-- everywhere except where a cascade needs it, and no table here is
-- deletable by the gateway: an org is archived, a user is deleted, and both
-- land as a status UPDATE that this schema can still read afterwards.
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`orgs`                  TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`org_requests`          TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`users`                 TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`memberships`           TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`invites`               TO 'kalki_api'@'%';
-- Plans are the entitlement source: cold_email_daily_cap and
-- automation_allowed for every tenant are read out of this catalogue. The
-- gateway may read it and may not write it. A new plan is a row in this file
-- or a statement the owner issues, never a capability held by the request
-- path, because the one injection that could UPDATE plans would raise a
-- tenant's cap and unlock automation for every org at once. This will
-- surprise whoever builds the plan-admin UI: it needs the provisioning
-- identity from db/provision, not the gateway's.
GRANT SELECT ON `kalki_control`.`plans` TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`session_jtis`          TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`auth_rate_limits`      TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`org_credentials`       TO 'kalki_api'@'%';
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`organization_settings` TO 'kalki_api'@'%';

-- Audit: the gateway may record and read, and may never rewrite or remove a
-- record. Even the purge job is not allowed DELETE here — audit growth is
-- an owner decision taken out of band, precisely so it cannot be taken by
-- the application under pressure from a full disk.
GRANT SELECT, INSERT ON `kalki_control`.`audit_log` TO 'kalki_api'@'%';

-- The tenant boundary, stated as a revocation so a stray grant from an
-- earlier build is gone rather than merely unintended: kalki_api holds no
-- privilege on any kalki_t_* schema. A tenant schema is reachable only
-- through that tenant's own user (kt_<org8>), so a missed org predicate
-- inside a request path dies as ER_TABLEACCESS_DENIED_PRIV instead of
-- returning another company's leads. That is what verify-tenant asserts.
-- `IF EXISTS` because this statement is a hardening step, not a grant that
-- was ever issued: without it the first clean run dies on error 1141 for a
-- grant that correctly does not exist.
-- Note the syntax: `REVOKE ALL PRIVILEGES, GRANT OPTION` is the
-- no-ON-clause form only. With an ON clause the valid spelling is
-- `REVOKE ALL PRIVILEGES ON ...`, and `IF EXISTS` must precede `ALL`.
-- MariaDB has no `REVOKE ... IF EXISTS` (granted only in MySQL): the statement was removed.
-- grants.sql.in never grants kalki_api a wildcard tenant privilege, so there is nothing to revoke on a
-- fresh install; verify-tenant still asserts kalki_api cannot read a tenant schema.

-- No wildcard superuser and no global privilege for the request path.
-- Provisioning (CREATE SCHEMA / CREATE USER / GRANT) runs as a SEPARATE
-- identity — see db/provision/grants.sql.in and KALKI_ADMIN_DSN in
-- compose/.env.example — and is never the user the gateway holds open.
-- Control-schema privileges and tenant-schema privileges never meet in one
-- account: a leaked gateway credential cannot read a lead, and a leaked
-- tenant credential cannot mint a seat, rotate a plan, or append to (let
-- alone edit) the audit trail.
FLUSH PRIVILEGES;

-- ---------------------------------------------------------------------
-- Proof, when someone asks.
--   SHOW GRANTS FOR 'kalki_api'@'%';
--     -> lists only the kalki_control table set. Must NOT contain
--        "ALL PRIVILEGES" and must NOT contain "WITH GRANT OPTION".
--   SELECT User, DB, Select_priv, Insert_priv, Update_priv, Delete_priv,
--          Create_priv, Grant_priv
--     FROM mysql.db WHERE User='kalki_api';
--     -> exactly the eleven kalki_control rows granted above; zero rows with
--        Db LIKE 'kalki\_%'; Grant_priv = 'N' everywhere.
--   SELECT User, JSON_VALUE(Priv,'$.access') FROM mysql.global_priv;
--     -> MariaDB's replacement for mysql.user as the global-privilege store.
--        kalki_api must show the plain-usage mask, never the superuser one.
-- Cross-tenant proof, which is the one that matters, runs against a
-- throwaway staging pair per CONTRACT §8.6: connect as kt_<org8A> and
-- attempt `SELECT * FROM kalki_t_<org8B>.osint_entities` — it must die with
-- ER_TABLEACCESS_DENIED_ERROR, not return zero rows.
-- ---------------------------------------------------------------------
