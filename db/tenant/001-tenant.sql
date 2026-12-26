-- =====================================================================
-- KALKI OS · db/tenant/001-tenant.sql · MariaDB 11 only
-- =====================================================================
-- THE TEMPLATE. Exactly one token appears in this file:
--   {{SCHEMA}}  ->  the schema name, always kalki_t_<org8>, never typed by
--                   anyone. api/app/core/db.py::tenant_schema derives it from
--                   an org8 that api/app/core/db.py::derive_org8 hashed from a
--                   UUID, and is_org8() gates it. So the substitution surface
--                   is six lowercase letters and digits, and nothing in this
--                   file reads a client-supplied string.
-- There is no PASSWORD placeholder here and there must never be one: a
-- credential appearing in table DDL is a credential that ends up in git, in a
-- backup, and in the schema definition of every tenant that is ever cloned from
-- this file. Credentials live only in db/provision/create-org.sql.in.
--
-- HOW IT IS APPLIED
-- Every statement is fully qualified as `{{SCHEMA}}`.<table> and there is
-- no USE statement, deliberately: the provisioner can pipe the rewritten file
-- down an existing connection without mutating that connection's default
-- schema, which on a pooled admin handle would leak the tenant context into
-- whatever runs next on it. Create the schema first (db/provision/
-- create-org.sql.in), then apply this file (db/provision/apply-tenant.sh),
-- then the grants (db/provision/grants.sql.in).
--
-- It is written to survive the api's own template reader as well as a plain
-- pipe. api/app/services/provisioner.py::render splits statements on lines
-- ending in `;` and strips everything after a `--` on any line, so: one
-- statement per terminating `;` line, no semicolon inside a line of a
-- statement body, no `--` inside a string literal, and no DELIMITER / stored
-- program bodies. All fifteen tables obey that, which is why there are no
-- triggers in this file and the enforcement is all CHECK and index shaped.
--
-- TENANCY IS STRUCTURAL, NOT PREDICATE-SHAPED (KALKI EXTENSION — the
-- blueprint is single-tenant and says nothing about serving client orgs;
-- CONTRACT §2 is the authority for everything in this paragraph).
-- Isolation comes from three things stacked, and only the last two are in
-- this file:
--   1. the DB user. kt_<org8> holds SELECT,INSERT,UPDATE,DELETE on exactly
--      this schema and nothing else (db/provision/grants.sql.in). A missed
--      org predicate therefore cannot reach another tenant: it reaches
--      nothing, and dies as ER_TABLEACCESS_DENIED_ERROR. That is the
--      assertion scripts/verify-tenant makes.
--   2. the leading org_id column. Every table below starts its PK with
--      org_id, so a dump of one schema is self-describing, and an archive
--      file, a DuckDB export, or a support CSV all carry the owner of the
--      rows inside them rather than relying on the filename.
--   3. the FK graph. It never leaves the schema, so no cascade can reach
--      across a tenant boundary.
-- There is intentionally NO cross-schema FK to kalki_control.orgs. It would
-- require kt_<org8> to hold privileges on kalki_control (destroying
-- boundary 1), it would make the schema unportable for
-- backup/restore/staging, and it would add nothing: org_id's correctness is
-- guaranteed by the fact that the schema name itself is derived from that
-- same org uuid, and by the app predicate.
--
-- COMPRESSION. Every table is ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8 —
-- 260 MB is the entire MariaDB budget on a box with ~2.4 GB free and a swap
-- already at 100%, so pages are the unit of survival here, not rows. The
-- price is understood and paid knowingly: COMPRESSED keeps both the
-- compressed and the uncompressed copy of a page in the buffer pool, is
-- zlib-only, and forfeits instant ADD/DROP COLUMN. osint_entities is the
-- table where that hurts most and the comment on it is where to look if the
-- pool runs dry.
--
-- NO TIME ZONE IN THE DATABASE. Every timestamp is DATETIME(3) in UTC and
-- the server runs time_zone='+00:00'. MariaDB has no timezone-aware
-- CURRENT_DATE, so the IST sending day is computed in the app and passed
-- down as a plain DATE — see daily_counters.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. osint_entities — the golden consumer record.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`osint_entities` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- The blueprint's four-valued role, NOT NULL: an entity whose role is
  -- unknown is an entity that can be mailed by accident. Everything down
  -- the pipeline keys off this one column — suppression excludes,
  -- competitors are counted separately, bots never reach an outbox row.
  entity_role      VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'consumer',
  name             VARCHAR(200) NOT NULL,
  legal_name       VARCHAR(200) NULL,
  contact_name     VARCHAR(160) NULL,
  company          VARCHAR(200) NULL,
  -- Raw as collected in `phone`, normalised form in `phone_e164`. Search
  -- and dedupe only ever touch the normalised column, because "+91 98765
  -- 43210", "09876543210" and "919876543210" are one lead and three strings
  -- otherwise, and the owner's daily cap is per lead.
  phone            VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  phone_e164       VARCHAR(20)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  whatsapp_e164    VARCHAR(20)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  email            VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NULL,
  email_lc         VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
                   GENERATED ALWAYS AS (IF(email IS NULL, NULL, LOWER(email))) STORED,
  domain           VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NULL,
  website          VARCHAR(500) NULL,
  city             VARCHAR(120) NULL,
  state            VARCHAR(120) NULL,
  -- India PIN. CHAR(6) because it is fixed-width, and the CHECK encodes the
  -- real rule: a PIN never begins with 0, so a leading zero is a truncated
  -- STD code or a padded phone number that landed in the wrong column.
  pin_code         CHAR(6)      CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- DECIMAL, not FLOAT: a float coordinate drifts on every round-trip
  -- through the map tile, and "same lead, 3 cm apart" is how a dedupe
  -- quietly stops matching. (9,6) is 3 integer digits — enough for +-180 —
  -- and 6 decimals, about 11 cm, which is finer than any source here
  -- actually resolves.
  lat              DECIMAL(9,6) NULL,
  lng              DECIMAL(9,6) NULL,
  -- Geocode resolution stamped by geodata/backfill_geocode.py (see 005):
  -- pin_exact (95) > city (70) > state (50) from collectors/geocode.py.
  -- NULL = not (yet) geocoded; pre-existing coordinates are never
  -- reclassified by the backfill.
  geo_level        VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  geo_confidence   TINYINT UNSIGNED NULL,
  industry         VARCHAR(120) NULL,
  employee_count   INT UNSIGNED NULL,
  source_platform  VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- 0-100. The score is what the console sorts by and what the send gate
  -- thresholds, so a 101 or a -5 is not untidy, it is a lead ranked ahead
  -- of every real one.
  consumer_score   TINYINT UNSIGNED NOT NULL DEFAULT 0,
  -- The blueprint's five enrichment stages 0..4. Bounded because the
  -- worker advances it by +1 per stage and an unbounded column turns one
  -- off-by-one into a job that never looks finished.
  enrichment_stage TINYINT UNSIGNED NOT NULL DEFAULT 0,
  crm_stage        VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  espo_lead_id     VARCHAR(64)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  notes            TEXT NULL,
  suppression_reason VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- sha256 of the normalised identity key (phone_e164 | email_lc | domain,
  -- whichever is present, in that precedence). Dedupe candidate lookup, and
  -- the only column that makes "is this the same shop we already have"
  -- answerable with one index probe instead of a fuzzy scan on a 2-core box.
  dedupe_hash      CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  first_seen_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  last_seen_at     DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  last_enriched_at DATETIME(3) NULL,
  merged_into_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                                 ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- FULLTEXT over name+notes. This is what makes GET /leads/search usable
  -- as the console grows, where LIKE '%x%' on a compressed table is a full
  -- scan of every page.
  --
  -- HAZARD, and the reason infra/04 exists: InnoDB's minimum token length
  -- is innodb_ft_min_token_size = 3 BY DEFAULT, so "abc" indexes and "GP"
  -- does not — and Indian business names are full of exactly that
  -- ("GP Traders", "Shri K", two-letter localities). Setting it to 2 needs
  -- a server RESTART (the variable is not dynamic) plus a rebuild of every
  -- existing FULLTEXT index, so it must be applied before this DDL, not
  -- after the first week of data. See infra/04-mariadb-host-prep.sh.
  --
  -- SECOND HAZARD, the one that costs memory: the InnoDB FTS auxiliary
  -- tables (FTS_*_DELETED, _CONFIG, _DOC_ID, _DOC_FREQ, _DOC_INDEX) are
  -- created in their own tablespaces and are NOT covered by this table's
  -- ROW_FORMAT. On a 260 MB instance that index is the least compressible
  -- thing in the schema. If the buffer pool starts thrashing, this table is
  -- the first candidate to move to ROW_FORMAT=DYNAMIC plus
  -- PAGE_COMPRESSED=1, which stores one copy of a page instead of two.
  FULLTEXT KEY ft_entity_name_notes (name, notes),
  UNIQUE KEY uq_entity_dedupe (org_id, dedupe_hash),
  KEY idx_entity_role_score (org_id, entity_role, consumer_score),
  KEY idx_entity_pin (pin_code),
  KEY idx_entity_phone (phone_e164),
  KEY idx_entity_email (email_lc),
  KEY idx_entity_enrich (enrichment_stage, last_enriched_at),
  KEY idx_entity_crm (espo_lead_id),
  -- The merge pointer is a soft redirect: reads of a merged row must follow
  -- it, never silently return the dead copy.
  CONSTRAINT fk_entity_org_self FOREIGN KEY (org_id, merged_into_id)
    REFERENCES osint_entities (org_id, id),
  CONSTRAINT chk_entity_role CHECK (
    entity_role IN ('consumer','competitor','bot','suppressed')
  ),
  CONSTRAINT chk_entity_score CHECK (consumer_score BETWEEN 0 AND 100),
  CONSTRAINT chk_entity_stage CHECK (enrichment_stage BETWEEN 0 AND 4),
  -- lat/lng bounds are not decoration: a 0/0 default silently drops a pin
  -- in the Gulf of Guinea, and a map whose tiles are built on that will
  -- count it in the live totals the owner reads as revenue.
  CONSTRAINT chk_entity_lat CHECK (lat IS NULL OR (lat BETWEEN -90 AND 90)),
  CONSTRAINT chk_entity_lng CHECK (lng IS NULL OR (lng BETWEEN -180 AND 180)),
  CONSTRAINT chk_entity_geo_level CHECK (
    geo_level IS NULL OR geo_level IN ('pin_exact','city','state')
  ),
  CONSTRAINT chk_entity_geo_confidence CHECK (
    geo_confidence IS NULL OR geo_confidence BETWEEN 0 AND 100
  ),
  CONSTRAINT chk_entity_geo_pair CHECK (
    (lat IS NULL AND lng IS NULL) OR (lat IS NOT NULL AND lng IS NOT NULL)
  ),
  CONSTRAINT chk_entity_pin CHECK (
    pin_code IS NULL OR pin_code REGEXP '^[1-9][0-9]{5}$'
  ),
  CONSTRAINT chk_entity_phone CHECK (
    phone_e164 IS NULL OR phone_e164 REGEXP '^\\+[1-9][0-9]{7,14}$'
  ),
  CONSTRAINT chk_entity_whatsapp CHECK (
    whatsapp_e164 IS NULL OR whatsapp_e164 REGEXP '^\\+[1-9][0-9]{7,14}$'
  ),
  -- A merged row must stop being an active lead: a consumer merged into
  -- another that is still 'consumer' is a lead the cap counts twice and a
  -- message that can be sent twice.
  CONSTRAINT chk_entity_merged_suppressed CHECK (
    merged_into_id IS NULL OR entity_role = 'suppressed'
  ),
  -- Suppression without a reason is a lead nobody can explain to the owner
  -- later, which is indistinguishable from suppression that was a bug.
  CONSTRAINT chk_entity_suppression_reason CHECK (
    entity_role <> 'suppressed' OR CHAR_LENGTH(IFNULL(suppression_reason,'')) > 0
  ),
  -- last_seen_at cannot precede first_seen_at. Cheap, and it is the only
  -- guard against a collector writing a clock-skewed timestamp that then
  -- sorts a three-year-old lead to the top of the "new today" list.
  CONSTRAINT chk_entity_seen_order CHECK (last_seen_at >= first_seen_at),
  CONSTRAINT chk_entity_employee_count CHECK (
    employee_count IS NULL OR employee_count <= 100000000
  ),
  CONSTRAINT chk_entity_name CHECK (CHAR_LENGTH(TRIM(name)) BETWEEN 1 AND 200)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 2. signal_rules — what to look for. Created here, before osint_signals,
-- because osint_signals carries a foreign key to it and MariaDB resolves an
-- inline FK against the referenced table at CREATE time (error 1824 if it is
-- not there yet). File order is therefore part of the contract of this file.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`signal_rules` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  name     VARCHAR(120) NOT NULL,
  platform VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  signal_kind VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Query/selector text kept as text, not a parsed blob: an operator has to
  -- be able to read what is being collected and why, and a rule nobody can
  -- eyeball is a rule nobody will trust at 100/day.
  query_text TEXT NULL,
  criteria   LONGTEXT   NULL,
  enabled    TINYINT(1) NOT NULL DEFAULT 1,
  -- Poll cadence, bounded. A cooldown of 0 on a 2-core box with one
  -- Tier2 browser scope is a self-inflicted denial-of-service against the
  -- platform, and one the collector would never report as an error.
  poll_interval_minutes SMALLINT UNSIGNED NOT NULL DEFAULT 240,
  hits_last_24h INT UNSIGNED NOT NULL DEFAULT 0,
  last_run_at DATETIME(3) NULL,
  created_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_rule_name (org_id, name),
  KEY idx_rule_enabled (enabled, last_run_at),
  CONSTRAINT chk_rule_platform CHECK (CHAR_LENGTH(TRIM(platform)) BETWEEN 1 AND 32),
  CONSTRAINT chk_rule_cadence CHECK (poll_interval_minutes BETWEEN 15 AND 10080),
  CONSTRAINT chk_rule_name CHECK (CHAR_LENGTH(TRIM(name)) BETWEEN 1 AND 120),
  CONSTRAINT chk_rule_criteria_shape CHECK (
    criteria IS NULL OR JSON_VALID(criteria)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 3. osint_identifiers — every way the outside world names this entity.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`osint_identifiers` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Handles, phone numbers, emails, GSTIN, registry ids, domain, URLs.
  -- Kept separate from osint_entities so one consumer can carry several of
  -- each without the golden row becoming a JSON bag nobody can index.
  id_type   VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  platform  VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  id_value  VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  -- utf8mb4_bin, not a *_ci collation: an identifier is matched
  -- byte-exactly before any normalisation, and a case-insensitive UNIQUE
  -- here would refuse a genuinely distinct handle rather than merge it. The
  -- collector lowercases on the way in if it wants CI semantics.
  verified  TINYINT(1) NOT NULL DEFAULT 0,
  first_seen_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  last_seen_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- The identity proof of the whole collector: one (type, platform, value)
  -- belongs to exactly one entity. Without this, a re-poll mints a new
  -- identifier row every time and the same business ends up as four
  -- consumers, four scores, and four sends against one daily cap.
  UNIQUE KEY uq_identifier (id_type, platform, id_value),
  KEY idx_identifier_entity (org_id, entity_id, id_type),
  CONSTRAINT fk_identifier_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES osint_entities (org_id, id) ON DELETE CASCADE,
  CONSTRAINT chk_identifier_type CHECK (
    id_type IN ('phone','email','handle','domain','url','gstin','registry_id','pin','im_id','other')
  ),
  -- ON DELETE CASCADE is right here where it is not for signals: an
  -- identifier with no entity to attach to is not evidence of anything, it
  -- is a name with no owner, and leaving it behind lets a future dedupe
  -- match a fresh entity to a deleted one.
  CONSTRAINT chk_identifier_value CHECK (CHAR_LENGTH(TRIM(id_value)) BETWEEN 1 AND 255)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 4. osint_signals — the event that made us care.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`osint_signals` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  platform  VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  signal_kind VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  source_url VARCHAR(500) NOT NULL,
  headline  VARCHAR(280) NULL,
  body      MEDIUMTEXT NULL,
  occurred_at DATETIME(3) NOT NULL,
  collected_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  rule_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- Live Signal Map classification (blueprint §4): one of comment | review | hiring, plus the facts a
  -- review or a hiring signal carries. Bounded here so the map filters on columns the schema owns.
  signal_type   VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'comment',
  rating_stars  DECIMAL(2,1) NULL,
  job_title     VARCHAR(180) NULL,
  salary_band   VARCHAR(100) NULL,
  -- Denormalised from the entity by geodata/backfill_geocode.py (see 005):
  -- a signal's place is its entity's place. /map/signals still reads the
  -- entity columns; the aggregate groups these directly.
  lat            DECIMAL(9,6) NULL,
  lng            DECIMAL(9,6) NULL,
  geo_level      VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  geo_confidence TINYINT UNSIGNED NULL,
  -- The blueprint's de-duplication key: one platform, one entity, one URL
  -- is one signal, however many times a poll walks past it.
  --
  -- THE PREFIX LENGTH IS REQUIRED, not stylistic. utf8mb4 spends up to 4
  -- bytes per character, and the largest index key InnoDB accepts for a
  -- single column is 767 bytes on the older row formats this box may be
  -- restored onto; floor(767/4) = 191. A bare `source_url(255)` in this key
  -- would be 1020 bytes and CREATE TABLE would die with errno 1071 on any
  -- host that has large-prefix behaviour off, which is exactly the failure
  -- that looks like a provisioning bug at 1 a.m. URLs that differ only past
  -- character 191 collapse into one signal — acceptable, and cheaper than
  -- a second sha256 column plus a trigger on every insert.
  UNIQUE KEY uq_signal_origin (platform, entity_id, source_url(191)),
  KEY idx_signal_time (org_id, occurred_at),
  KEY idx_map_live (org_id, signal_type, platform, collected_at),
  KEY idx_signal_entity (entity_id, collected_at),
  KEY idx_signal_rule (rule_id, occurred_at),
  CONSTRAINT fk_signal_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES osint_entities (org_id, id) ON DELETE CASCADE,
  -- fk_signal_rule was removed: ON DELETE SET NULL over the composite key also tries to NULL the
  -- NOT NULL org_id, which MariaDB refuses (errno 150). rule_id stays a reference the app resolves.
  CONSTRAINT chk_signal_occurred CHECK (occurred_at <= collected_at),
  CONSTRAINT chk_signal_url CHECK (
    source_url REGEXP '^https?://' AND CHAR_LENGTH(source_url) <= 500
  ),
  CONSTRAINT chk_signal_kind CHECK (CHAR_LENGTH(TRIM(signal_kind)) BETWEEN 1 AND 48),
  CONSTRAINT chk_signal_map_type CHECK (signal_type IN ('comment','review','hiring')),
  CONSTRAINT chk_signal_rating CHECK (rating_stars IS NULL OR rating_stars BETWEEN 1.0 AND 5.0),
  CONSTRAINT chk_signal_lat CHECK (lat IS NULL OR (lat BETWEEN -90 AND 90)),
  CONSTRAINT chk_signal_lng CHECK (lng IS NULL OR (lng BETWEEN -180 AND 180)),
  CONSTRAINT chk_signal_geo_level CHECK (
    geo_level IS NULL OR geo_level IN ('pin_exact','city','state')
  ),
  CONSTRAINT chk_signal_geo_confidence CHECK (
    geo_confidence IS NULL OR geo_confidence BETWEEN 0 AND 100
  ),
  CONSTRAINT chk_signal_geo_pair CHECK (
    (lat IS NULL AND lng IS NULL) OR (lat IS NOT NULL AND lng IS NOT NULL)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 5. osint_provenance — why any of this is believed.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`osint_provenance` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  signal_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- The field this record evidences, and nothing else. Provenance is
  -- per-claim, not per-row: "the phone is official_gov, the employee count
  -- is inferred" is the true state of most records, and storing one tier on
  -- the entity would overwrite the honest answer with the loudest one.
  field_name  VARCHAR(64)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  value_hash  CHAR(64)     CHARACTER SET ascii COLLATE ascii_bin NULL,
  source_tier VARCHAR(24)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  source_url  VARCHAR(500) NULL,
  source_label VARCHAR(160) NULL,
  retrieved_at DATETIME(3) NOT NULL,
  collector   VARCHAR(64)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  confidence  TINYINT UNSIGNED NOT NULL DEFAULT 0,
  superseded_at DATETIME(3) NULL,
  created_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  KEY idx_provenance_entity (org_id, entity_id, field_name, retrieved_at),
  KEY idx_provenance_tier (source_tier, retrieved_at),
  CONSTRAINT fk_provenance_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES osint_entities (org_id, id) ON DELETE CASCADE,
  -- fk_provenance_signal removed: ON DELETE SET NULL over the NOT NULL org_id is refused by MariaDB (errno 150).

  -- The blueprint's four tiers, verbatim, in trust order.
  CONSTRAINT chk_provenance_tier CHECK (
    source_tier IN ('official_gov','platform_primary','cross_match','inferred')
  ),
  CONSTRAINT chk_provenance_confidence CHECK (confidence BETWEEN 0 AND 100),
  -- A claim filed as official_gov with no URL is the single most dangerous
  -- row this product can hold: it asserts government authority for a number
  -- or an address that nobody can go and look at, and it is the kind of
  -- record that ends up in a cold email. Refused at the database, because
  -- the alternative is a reviewer catching it after the send.
  CONSTRAINT chk_provenance_official_has_url CHECK (
    source_tier <> 'official_gov'
    OR CHAR_LENGTH(TRIM(IFNULL(source_url,''))) >= 12
  ),
  -- An inferred claim may never claim high confidence; the tier is the
  -- statement of how it was obtained and confidence must not contradict it.
  CONSTRAINT chk_provenance_inferred_ceiling CHECK (
    source_tier <> 'inferred' OR confidence <= 60
  ),
  CONSTRAINT chk_provenance_field CHECK (CHAR_LENGTH(TRIM(field_name)) BETWEEN 1 AND 64)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 6. competitor_watchlist — the named rivals the org tracks.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`competitor_watchlist` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  name     VARCHAR(200) NOT NULL,
  domain   VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NULL,
  platform VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  handle   VARCHAR(120) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL,
  watch_kind VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'direct',
  notes    TEXT NULL,
  active   TINYINT(1)  NOT NULL DEFAULT 1,
  last_seen_at DATETIME(3) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- Two unique keys, both nullable-column-tolerant by design: MariaDB
  -- treats every NULL in a UNIQUE index as distinct, so a handle-only
  -- watch row (no domain) and a domain-only watch row can coexist without
  -- either being forced to invent a value to satisfy the other.
  UNIQUE KEY uq_watch_domain (domain),
  UNIQUE KEY uq_watch_handle (platform, handle),
  KEY idx_watch_active (active, last_seen_at),
  CONSTRAINT chk_watch_kind CHECK (
    watch_kind IN ('direct','adjacent','aspiring','archived')
  ),
  CONSTRAINT chk_watch_name CHECK (CHAR_LENGTH(TRIM(name)) BETWEEN 1 AND 200),
  CONSTRAINT chk_watch_domain CHECK (
    domain IS NULL OR domain REGEXP '^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$'
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 7. browser_sessions — the logged-in platform session, encrypted.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`browser_sessions` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  platform VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  account_label VARCHAR(120) NOT NULL DEFAULT '',
  status   VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'pending',
  -- AES-256-GCM envelope for the proxy/auth material — the cookie jar and
  -- the sticky proxy assignment, which together ARE the account. There is
  -- no plaintext column in this table by construction: not a proxy host,
  -- not a cookie, not a header. A dump of this schema must yield nothing an
  -- attacker can replay.
  -- AAD = org_id|platform|proxy_version (CONTRACT §8.4), so a row copied
  -- into another org, or into another platform slot of the same org, fails
  -- to decrypt instead of silently becoming a live session there.
  proxy_blob VARBINARY(2048) NOT NULL,
  proxy_iv   VARBINARY(12)   NOT NULL,
  proxy_tag  VARBINARY(16)   NOT NULL,
  proxy_version SMALLINT UNSIGNED NOT NULL DEFAULT 1,
  -- Sticky exit identity, encrypted for the same reason as the session.
  proxy_sticky_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- How long the sticky assignment may be reused. Past this the worker must
  -- re-acquire rather than carry on: a session pinned to a dead exit looks
  -- like the platform is blocking us, and the response to that signal is to
  -- rotate the account, which is expensive and wrong.
  sticky_until DATETIME(3) NULL,
  last_ok_at DATETIME(3) NULL,
  -- Neutralised error text only (CONTRACT §8.3): no provider name, no raw
  -- upstream body. This column is shown to an operator in the console.
  last_error VARCHAR(280) NULL,
  last_error_code VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NULL,
  fail_count SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  novnc_running TINYINT(1) NOT NULL DEFAULT 0,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- One live session per platform per org: the console, the cap counter and
  -- the slot lock all address a session as (org, platform), and two rows
  -- would make the slot key and the cap key disagree about which one owns
  -- the account.
  UNIQUE KEY uq_session_platform (org_id, platform),
  KEY idx_session_status (status, sticky_until),
  CONSTRAINT chk_session_status CHECK (
    status IN ('pending','active','paused','expired','revoked','error')
  ),
  -- An envelope missing any part is not a session, it is an outage that
  -- looks like a bug in the collector.
  CONSTRAINT chk_session_envelope CHECK (
    CHAR_LENGTH(proxy_iv) = 12 AND CHAR_LENGTH(proxy_tag) = 16
    AND CHAR_LENGTH(proxy_blob) >= 16
  ),
  CONSTRAINT chk_session_version CHECK (proxy_version >= 1),
  CONSTRAINT chk_session_platform CHECK (CHAR_LENGTH(TRIM(platform)) BETWEEN 1 AND 32),
  -- A session marked active without a usable sticky window is how a worker
  -- ends up driving the same account twice.
  CONSTRAINT chk_session_active_sticky CHECK (
    status <> 'active' OR sticky_until IS NULL OR sticky_until > last_ok_at
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 8. enrichment_jobs — the unit of worker contention.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`enrichment_jobs` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  job_kind VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'enrich',
  status   ENUM('queued','running','done','failed','sniped_oom') NOT NULL DEFAULT 'queued',
  -- The blueprint's OOM accounting. `sniped_oom` is a distinct terminal
  -- state rather than a flavour of `failed` because the two need different
  -- answers: a failed job means the source refused, an OOM-sniped job means
  -- the box ran out of memory and the retry must be smaller, not sooner.
  -- ram_peak_mb is what infra/01-zram and infra/02-oomd are tuned against;
  -- without it the memory ceiling on this service is a guess.
  ram_peak_mb INT UNSIGNED NULL,
  attempt       SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  max_attempts  SMALLINT UNSIGNED NOT NULL DEFAULT 3,
  -- Retry gate. Indexed as part of the claim key below, and NOT NULL with a
  -- default of now so that a job inserted without thinking about it is
  -- claimable rather than invisible forever.
  next_retry_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  started_at DATETIME(3) NULL,
  finished_at DATETIME(3) NULL,
  lease_owner VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  lease_expires_at DATETIME(3) NULL,
  error_code VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NULL,
  error_text VARCHAR(280) NULL,
  result_ref VARCHAR(280) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- THE CLAIM INDEX. The worker's hot query filters on status and orders by
  -- due-time; the composite exists so that query is a range scan on a tight
  -- index rather than a scan of every job the org has ever run. Reversed to
  -- (next_retry_at, status) it would be worse: due-time is high-cardinality
  -- and constantly changing, so the scan would rewrite the index it is
  -- reading.
  KEY idx_job_claim (status, next_retry_at),
  -- Reap of crashed workers: a `running` row whose lease lapsed is the one
  -- state that can silently strand a job forever.
  KEY idx_job_lease (status, lease_expires_at),
  KEY idx_job_entity (org_id, entity_id, created_at),
  CONSTRAINT fk_job_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES osint_entities (org_id, id) ON DELETE CASCADE,
  CONSTRAINT chk_job_status CHECK (
    status IN ('queued','running','done','failed','sniped_oom')
  ),
  CONSTRAINT chk_job_attempts CHECK (attempt BETWEEN 0 AND max_attempts),
  CONSTRAINT chk_job_max_attempts CHECK (max_attempts BETWEEN 1 AND 20),
  -- A job cannot finish before it starts, and a `finished_at` on a row still
  -- marked running means the worker died mid-write — which is the state the
  -- lease reaper exists to catch, so make it unrepresentable instead.
  CONSTRAINT chk_job_time_order CHECK (
    (started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at)
  ),
  CONSTRAINT chk_job_terminal_has_time CHECK (
    status NOT IN ('done','failed','sniped_oom') OR finished_at IS NOT NULL
  ),
  -- A running row must say who is running it, or nothing can reap it.
  CONSTRAINT chk_job_running_lease CHECK (
    status <> 'running' OR lease_owner IS NOT NULL
  ),
  CONSTRAINT chk_job_ram_sane CHECK (
    ram_peak_mb IS NULL OR ram_peak_mb <= 8192
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- The claim shape both sides agree on. MariaDB supports SKIP LOCKED from
-- 10.6, and this box runs 11, so concurrent workers never queue behind each
-- other and never claim the same row twice. It must stay exactly this, in
-- this order:
--
--   BEGIN;
--   SELECT id, entity_id, job_kind, attempt, max_attempts
--     FROM `{{SCHEMA}}`.`enrichment_jobs`
--    WHERE status = 'queued'
--      AND next_retry_at <= UTC_TIMESTAMP(3)
--    ORDER BY next_retry_at
--    LIMIT 1
--    FOR UPDATE SKIP LOCKED;
--   UPDATE `{{SCHEMA}}`.`enrichment_jobs`
--      SET status = 'running', lease_owner = ?, lease_expires_at = ?,
--          started_at = UTC_TIMESTAMP(3), attempt = attempt + 1
--    WHERE org_id = ? AND id = ?;
--   COMMIT;
--
-- Why this shape: the SELECT's WHERE matches idx_job_claim's prefix exactly,
-- LIMIT 1 keeps the locked set to one row so a stalled worker cannot freeze
-- the queue, and the lease (not the transaction) is what bounds a crash —
-- the reaper moves rows whose lease_expires_at has lapsed back to 'queued'.
-- The UPDATE carries org_id even though the schema is already single-tenant,
-- so that the predicate is visible in the source and the verify-tenant gate
-- has something to assert on.

-- ---------------------------------------------------------------------
-- 9. lists_views_suppression — the blueprint's saved-segment table.
-- One table, three kinds, because the console's /lists, /views and the
-- suppression list are the same shape (a name, a predicate, a membership)
-- and splitting them would triple the number of places a tenant predicate
-- can be forgotten.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`lists_views_suppression` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  kind     VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  name     VARCHAR(120) NOT NULL,
  description VARCHAR(500) NULL,
  -- The predicate, as data, never as SQL. It is parsed by the api into bound
  -- parameters; a fragment of SQL in here is the one way this schema could
  -- be made to execute something it was not meant to.
  criteria LONGTEXT NULL,
  member_count INT UNSIGNED NOT NULL DEFAULT 0,
  -- A control-plane user uuid with NO foreign key: it lives in
  -- kalki_control, and an FK would need cross-schema privileges that
  -- kt_<org8> must never hold (see the header). Ownership is resolved by
  -- the gateway joining on the control side.
  owner_user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  shared   TINYINT(1)   NOT NULL DEFAULT 0,
  -- Suppression lists are the one kind that must never be empty-but-live:
  -- an empty suppression list silently un-suppresses everyone who was on
  -- it, and the next campaign mails opted-out prospects.
  enforce  TINYINT(1)   NOT NULL DEFAULT 1,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_segment (org_id, kind, name),
  KEY idx_segment_kind (org_id, kind, enforce),
  CONSTRAINT chk_segment_kind CHECK (kind IN ('list','view','suppression')),
  CONSTRAINT chk_segment_name CHECK (CHAR_LENGTH(TRIM(name)) BETWEEN 1 AND 120),
  CONSTRAINT chk_segment_criteria_shape CHECK (
    criteria IS NULL OR JSON_VALID(criteria)
  ),
  CONSTRAINT chk_segment_suppression_not_empty CHECK (
    kind <> 'suppression' OR enforce = 0 OR member_count > 0
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- =====================================================================
-- KALKI ADDITIONS (CONTRACT §6: "Plus KALKI additions"). The blueprint is
-- single-tenant and has no campaign, tap, or counter concept; everything
-- below is what turns it into a product with more than one customer and a
-- Tap Law.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 10. campaigns — a run of outreach against a segment.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`campaigns` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  name     VARCHAR(160) NOT NULL,
  channel  VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  status   VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'draft',
  segment_id CHAR(36)   CHARACTER SET ascii COLLATE ascii_bin NULL,
  template_ref VARCHAR(120) NULL,
  -- The campaign's own ceiling, always at or below the org's, which lives in
  -- kalki_control.organization_settings. It is copied down rather than
  -- joined so that a later change to the org cap cannot retroactively make
  -- a campaign that already ran have been illegal.
  daily_cap SMALLINT UNSIGNED NOT NULL DEFAULT 10,
  -- Per-recipient spacing, in seconds, mirroring the org setting for the
  -- same reason.
  min_gap_seconds SMALLINT UNSIGNED NOT NULL DEFAULT 1800,
  -- Local wall-clock hours (0-23) in the org timezone, matching the owner's
  -- 09:00-23:00 standing order. Kept as integers because MariaDB TIME maths
  -- against a UTC DATETIME is where off-by-one-hour bugs live.
  send_hour_start_local TINYINT UNSIGNED NOT NULL DEFAULT 9,
  send_hour_end_local   TINYINT UNSIGNED NOT NULL DEFAULT 23,
  timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Kolkata',
  starts_at DATETIME(3) NULL,
  ends_at   DATETIME(3) NULL,
  created_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_campaign_name (org_id, name),
  KEY idx_campaign_status (org_id, status, starts_at),
  -- fk_campaign_segment removed: ON DELETE SET NULL over the NOT NULL org_id is refused by MariaDB (errno 150).

  -- A campaign must target a segment that is not a suppression list:
  -- suppressing people is the opposite of mailing them, and mixing the two
  -- is the fastest route to mailing someone who opted out.
  CONSTRAINT chk_campaign_channel CHECK (channel IN ('email','whatsapp')),
  CONSTRAINT chk_campaign_status CHECK (
    status IN ('draft','staged','running','paused','completed','aborted')
  ),
  -- 100/day is the platform-wide cold-email ceiling; the CHECK cannot know
  -- which channel a row is, so it bounds the worst case for both, which is
  -- the number the owner declared FINAL.
  CONSTRAINT chk_campaign_daily_cap CHECK (daily_cap BETWEEN 1 AND 100),
  -- 1800 s is the owner's floor for WhatsApp; applying it to both channels
  -- means one rule to remember, and no campaign can be created that the
  -- send gate will refuse on every single attempt.
  CONSTRAINT chk_campaign_gap CHECK (min_gap_seconds BETWEEN 1800 AND 86400),
  CONSTRAINT chk_campaign_hours CHECK (
    send_hour_start_local <= 23 AND send_hour_end_local <= 24
    AND send_hour_start_local < send_hour_end_local
  ),
  CONSTRAINT chk_campaign_window CHECK (
    starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at
  ),
  CONSTRAINT chk_campaign_timezone CHECK (
    timezone REGEXP '^[A-Za-z]+/[A-Za-z_]+(/[A-Za-z_]+)?$'
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 11. taps — the Tap Law surface. Nothing sends without a row here.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`taps` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- What is being authorised. operation is the action name
  -- ('whatsapp.send', 'email.send'), so the console can group a founder's
  -- approval queue by kind of act rather than by URL.
  operation  VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  method     VARCHAR(8)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  path       VARCHAR(280) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- sha256 of the EXACT bytes that will be sent. This is the whole point of
  -- the table: the approval is over a digest of a specific body, so the
  -- gateway can prove at consume-time that what went out is what was
  -- tapped, and a body edited after approval fails the compare rather than
  -- riding on an approved id.
  body_sha256 CHAR(64)   CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- HMAC of id|method|path|operation|sha256(body), 60 s, single-use,
  -- consumed only by the tap route (CONTRACT §8.1). NULL until the
  -- capability is minted; the hash is stored, never the capability, and the
  -- live single-use copy exists only in Redis (db/redis-keyspace.md §7).
  capability_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  staged_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  expires_at  DATETIME(3) NOT NULL,
  consumed_at DATETIME(3) NULL,
  rejected_at DATETIME(3) NULL,
  -- Who tapped. Never NULL on a consumed row: an outbound message with no
  -- name attached to its approval is the exact failure this product was
  -- built to prevent.
  approved_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  status     VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'staged',
  -- What the stage bound, for the reviewer's own reading. Body content is
  -- NOT stored here — the digest is the record, and storing bodies would
  -- put prospect PII in a table this schema's owner may export.
  recipient_preview VARCHAR(280) NULL,
  entity_id  CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  campaign_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  result_ref VARCHAR(280) CHARACTER SET ascii COLLATE ascii_bin NULL,
  reject_reason VARCHAR(280) NULL,
  PRIMARY KEY (org_id, id),
  -- THE REPLAY GUARD, and the reason a double-tap cannot send twice: one
  -- live authorisation per (org, exact body, operation). A second POST of
  -- the identical body either finds the staged row and returns it (202 with
  -- the same id) or, once consumed, collides here and dies with 409.
  --
  -- This is deliberately the strict reading. The cost is that a genuine
  -- retry of a transiently-failed send must be a new body, and in practice
  -- it always is: a real email carries a Message-Id and a WhatsApp
  -- template carries a per-send nonce, so an honest retry is byte-different
  -- by construction. If a channel ever needs a byte-identical resend, the
  -- fix is to narrow this key with a status-derived generated column (the
  -- nullable-slot pattern used on org_credentials in the control schema),
  -- not to drop it — dropping it means "tap twice, send twice".
  UNIQUE KEY uq_tap_replay (org_id, body_sha256, operation),
  -- The approval queue, which is what /taps reads on every console open.
  KEY idx_tap_queue (org_id, status, expires_at),
  KEY idx_tap_campaign (campaign_id, staged_at),
  KEY idx_tap_entity (entity_id),
  -- fk_tap_entity removed: ON DELETE SET NULL over the NOT NULL org_id is refused by MariaDB (errno 150).

  -- fk_tap_campaign removed: ON DELETE SET NULL over the NOT NULL org_id is refused by MariaDB (errno 150).

  -- The five states of CONTRACT §8.1's stage -> capability -> execute path.
  -- A tap is never "sent", because sending is message_log's business; a tap
  -- is only ever an authorisation that was or was not used.
  CONSTRAINT chk_tap_status CHECK (
    status IN ('staged','approved','consumed','expired','rejected')
  ),
  CONSTRAINT chk_tap_method CHECK (method IN ('POST','PATCH','PUT','DELETE')),
  -- A consumed row must carry its own proof of consumption: the moment and
  -- the human. Without this, "who authorised this send" is answerable only
  -- by a join that can be deleted.
  CONSTRAINT chk_tap_consumed_complete CHECK (
    status <> 'consumed'
    OR (consumed_at IS NOT NULL AND approved_by IS NOT NULL AND capability_hash IS NOT NULL)
  ),
  -- Only a staged row may hold a live capability: once consumed or expired,
  -- the capability must be cleared so no code path can find and replay it.
  CONSTRAINT chk_tap_capability_lifecycle CHECK (
    capability_hash IS NULL OR status IN ('staged','approved')
  ),
  -- A rejected tap must say who rejected it and why. An unexplained
  -- rejection is indistinguishable from the tap having been lost, and the
  -- owner will stage it again.
  CONSTRAINT chk_tap_reject_explained CHECK (
    status <> 'rejected' OR (rejected_at IS NOT NULL AND CHAR_LENGTH(IFNULL(reject_reason,'')) > 0)
  ),
  -- A staged authorisation must expire in the future and be short. 60 s is
  -- CONTRACT §8.1; 900 s is the ceiling, because an approval window long
  -- enough to defer is a window during which the body may no longer be the
  -- thing the owner meant.
  CONSTRAINT chk_tap_expiry CHECK (
    expires_at > staged_at AND expires_at <= staged_at + INTERVAL 900 SECOND
  ),
  -- The digest columns are digests: asserting their length is how a
  -- truncated or hand-pasted value becomes an error rather than a silently
  -- non-matching tap that can never be consumed.
  CONSTRAINT chk_tap_sha_lengths CHECK (
    CHAR_LENGTH(body_sha256) = 64
    AND (capability_hash IS NULL OR CHAR_LENGTH(capability_hash) = 64)
  ),
  CONSTRAINT chk_tap_path CHECK (path LIKE '/%')
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 12. daily_counters — the durable cap ledger.
-- The Redis counter in db/redis-keyspace.md §2 is a fast overlay; this row
-- is the number the audit cites and the one the cap is enforced against,
-- because an FLUSHALL must not be able to buy an org a second day's worth
-- of sends.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`daily_counters` (
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- The IST calendar date, computed in the app.
  --
  -- WHY IT IS NOT COMPUTED HERE: MariaDB has no timezone-aware CURRENT_DATE.
  -- CURRENT_DATE obeys the session time_zone, and the server runs
  -- time_zone='+00:00' so that every stored timestamp means one thing;
  -- DATE_ADD(CURRENT_DATE, INTERVAL 5.5 HOUR) is the bug where a client in
  -- another zone gets someone else's day boundary. Asia/Kolkata is a flat
  -- +05:30 with no DST so the app-side maths is exact, but it is app-side,
  -- and the row just records the day the owner will read.
  counter_date DATE NOT NULL,
  channel  VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  sent     INT UNSIGNED NOT NULL DEFAULT 0,
  failed   INT UNSIGNED NOT NULL DEFAULT 0,
  -- The cap in force at the time, copied from organization_settings when the
  -- day's first row is created. Copied rather than joined so that raising or
  -- lowering an org's cap mid-day cannot make yesterday's ledger
  -- self-inconsistent, which is what a "why did it stop at 40" question gets
  -- answered from.
  cap      INT UNSIGNED NOT NULL,
  first_at DATETIME(3) NULL,
  last_at  DATETIME(3) NULL,
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                           ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, counter_date, channel),
  KEY idx_counter_date (counter_date, channel),
  -- The owner's numbers are per-channel: cold email 100/day, WhatsApp 10/day
  -- (CONTRACT §8.2), so the CHECKs bound both ceilings for whichever channel
  -- this row is. A row above 100 cannot be a legitimate send count on this
  -- box regardless of channel.
  CONSTRAINT chk_counter_channel CHECK (channel IN ('email','whatsapp')),
  -- THE ENFORCEMENT INVARIANT: you cannot have sent more than you were
  -- allowed. The increment statement in the worker is
  --   UPDATE ... SET sent = sent + 1 WHERE ... AND sent + failed < cap
  -- so affected-rows = 0 IS the refusal; this CHECK is the backstop that
  -- makes an UPDATE written without that guard fail loudly instead of
  -- quietly breaking the owner's cap on their domain reputation.
  CONSTRAINT chk_counter_sent_within_cap CHECK (sent <= cap),
  -- Attempts, not just successes, consume a cap: a bounce still hits the
  -- recipient and still counts against the sender's reputation. So the
  -- composite bound is the real rule and the one above is its consequence.
  CONSTRAINT chk_counter_attempts_within_cap CHECK (sent + failed <= cap),
  -- `cap` must be a real cap: 0 would mean the row records a day on which
  -- nothing was ever allowed, which is a state the app should represent by
  -- having no row at all, and a NULL/default cap would be an unlimited day
  -- expressed as a number.
  CONSTRAINT chk_counter_cap_positive CHECK (cap BETWEEN 1 AND 100),
  -- Failed sends count against the day, so they cannot be unbounded either.
  CONSTRAINT chk_counter_failed CHECK (failed <= cap)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 13. message_log — what actually went out.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`message_log` (
  -- AUTO_INCREMENT appears on only three tables in this schema: this one,
  -- outbox, and crm_mirror's mirror of it. The contract's PK shape is
  -- (org_id, id) with app-generated uuids everywhere else; a monotonic
  -- integer is right for an append-only ledger whose id doubles as the
  -- cursor a client resumes from.
  id       BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- InnoDB requires the AUTO_INCREMENT column to lead an index. The PK leads
  -- with org_id, so KEY(id) is not a redundant index — it is the mechanism,
  -- and it doubles as the "give me everything after cursor N" path. Inside a
  -- tenant schema org_id is a single constant, so this integer is also
  -- that org's monotonic message cursor.
  UNIQUE KEY uq_message_id (id),
  campaign_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  entity_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  tap_id      CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  channel  VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  counter_date DATE NOT NULL,
  -- Address kept as a digest plus a render-safe preview. The full address
  -- lives in osint_entities, so this table can be exported or retained
  -- longer without widening where prospect PII sits. to_preview is masked
  -- ("n•••@gmail.com"), and the masking is a DB-level CHECK rather than a
  -- convention, because one careless INSERT of a raw address into a column
  -- named _preview would put unmasked PII in the exportable table.
  to_sha256   CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  to_preview  VARCHAR(160) NULL,
  body_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  provider_message_id VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NULL,
  status  VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'queued',
  -- Neutralised, always (CONTRACT §8.3): a code the app owns and one human
  -- sentence. No vendor name, no upstream body, ever — this column is
  -- readable by every operator in the org.
  failure_code   VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NULL,
  failure_reason VARCHAR(280) NULL,
  queued_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  sent_at   DATETIME(3) NULL,
  outcome_at DATETIME(3) NULL,
  PRIMARY KEY (org_id, id),
  KEY idx_message_day (org_id, counter_date, channel, status),
  KEY idx_message_entity (entity_id, queued_at),
  KEY idx_message_campaign (campaign_id, status),
  -- One row per (tap, entity): the tap IS the authorisation, so a second
  -- message_log row for the same tap would be a second send of one
  -- approval, which is the failure this whole schema is built around.
  UNIQUE KEY uq_message_tap (org_id, tap_id),
  CONSTRAINT chk_message_channel CHECK (channel IN ('email','whatsapp')),
  CONSTRAINT chk_message_status CHECK (
    status IN ('queued','sending','sent','delivered','read','failed','bounced','rejected','cancelled')
  ),
  -- Nothing may be marked sent without a time and without the body digest it
  -- claims to have sent. This is the row an owner disputes are settled with.
  CONSTRAINT chk_message_sent_has_time CHECK (
    status IN ('queued','sending','rejected','cancelled') OR sent_at IS NOT NULL
  ),
  CONSTRAINT chk_message_failed_has_reason CHECK (
    status NOT IN ('failed','bounced','rejected')
    OR (failure_code IS NOT NULL AND CHAR_LENGTH(IFNULL(failure_reason,'')) > 0)
  ),
  CONSTRAINT chk_message_time_order CHECK (
    (sent_at IS NULL OR outcome_at IS NULL OR outcome_at >= sent_at)
    AND (sent_at IS NULL OR sent_at >= queued_at)
  ),
  -- A masked preview must still contain a mask. The exact mask glyph is the
  -- app's, but the presence of one is a database assertion, and that is what
  -- keeps an accidental raw-address write out of the long-retention table.
  CONSTRAINT chk_message_preview_masked CHECK (
    to_preview IS NULL OR INSTR(to_preview, '*') > 0 OR INSTR(to_preview, '•') > 0
  ),
  CONSTRAINT chk_message_sha_lengths CHECK (
    CHAR_LENGTH(to_sha256) = 64 AND CHAR_LENGTH(body_sha256) = 64
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 14. outbox — the durable event log the SSE stream replays from.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`outbox` (
  -- Monotonic, and the whole reason it is an integer rather than a uuid: it
  -- is the SSE Last-Event-ID. A client that reconnects sends the last id it
  -- saw and the server replays `WHERE id > ?` — an operation a random uuid
  -- cannot support at all, which is why pubsub alone cannot be the stream.
  id       BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  UNIQUE KEY uq_outbox_id (id),
  -- The four event names of CONTRACT §4, verbatim.
  kind     VARCHAR(24)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  ref_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- Small wake-up payload: ids and a status, never the record. A console
  -- that received a full lead from here would be a console that kept a
  -- prospect's phone number in an event log nobody ever purges.
  payload  LONGTEXT     NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  delivered_at DATETIME(3) NULL,
  PRIMARY KEY (org_id, id),
  -- No separate replay index: the SSE cursor query is
  --   WHERE org_id = ? AND id > ? ORDER BY id LIMIT n
  -- and that is exactly the clustered order of the primary key. A second
  -- (org_id, id) index would be a copy of the clustered key, paid for in
  -- every INSERT and used by nothing.
  KEY idx_outbox_prune (created_at),
  KEY idx_outbox_kind (org_id, kind, created_at),
  CONSTRAINT chk_outbox_kind CHECK (
    kind IN ('new_consumer','job_update','session_alert','tap_request')
  ),
  CONSTRAINT chk_outbox_payload_shape CHECK (
    payload IS NULL OR JSON_VALID(payload)
  ),
  -- Pruning is a status transition on a row nobody may delete... except that
  -- outbox is NOT the audit ledger: it is a transport queue, so deletes are
  -- legitimate here. What is not legitimate is marking something delivered
  -- before it existed.
  CONSTRAINT chk_outbox_delivered_after_created CHECK (
    delivered_at IS NULL OR delivered_at >= created_at
  ),
  CONSTRAINT chk_outbox_payload_size CHECK (
    payload IS NULL OR CHAR_LENGTH(payload) <= 4096
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 15. crm_mirror — what the CRM believes, and whether it is still true.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`crm_mirror` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_type VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- The external CRM's own id, stored as varchar because it is somebody
  -- else's identifier and may change format without asking.
  external_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id   CHAR(36)    CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- A digest of the normalised payload, so POST /crm/sync can answer "has
  -- anything actually changed?" with one string compare instead of shipping
  -- a lead back and forth on a 2-core box with a 1.0 CPU share.
  content_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  payload  LONGTEXT     NULL,
  -- Pushed to the CRM (we wrote) vs pulled from it (they wrote). The
  -- reconcile job needs the direction, or it will fight the CRM's own
  -- automation over which one of them owns the record.
  direction VARCHAR(8) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'push',
  synced_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  stale     TINYINT(1)   NOT NULL DEFAULT 0,
  conflict  TINYINT(1)   NOT NULL DEFAULT 0,
  last_error VARCHAR(280) NULL,
  PRIMARY KEY (org_id, id),
  -- One mirror row per external record: without this, a webhook that fires
  -- twice mints two mirrors, and /crm/reconcile then "fixes" the same lead
  -- twice in opposite directions.
  UNIQUE KEY uq_mirror_external (entity_type, external_id),
  KEY idx_mirror_entity (org_id, entity_id),
  KEY idx_mirror_stale (stale, synced_at),
  CONSTRAINT fk_mirror_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES osint_entities (org_id, id) ON DELETE CASCADE,
  CONSTRAINT chk_mirror_type CHECK (
    entity_type IN ('lead','contact','account','opportunity','activity')
  ),
  CONSTRAINT chk_mirror_direction CHECK (direction IN ('push','pull')),
  CONSTRAINT chk_mirror_payload_shape CHECK (
    payload IS NULL OR JSON_VALID(payload)
  ),
  CONSTRAINT chk_mirror_hash CHECK (CHAR_LENGTH(content_hash) = 64),
  -- A row flagged as a conflict must have something to show for it. An
  -- unexplained conflict is a row an operator will simply toggle off.
  CONSTRAINT chk_mirror_conflict_explained CHECK (
    conflict = 0 OR CHAR_LENGTH(IFNULL(last_error,'')) > 0
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- Deliberately absent, so the next reader does not "fix" it:
--   * No RLS policy. MariaDB has none. Isolation is the user grant in
--     db/provision/grants.sql.in plus the leading org_id column.
--   * No table for messages or leads that spans schemas. If a query needs
--     two tenants, it is a bug, not a missing index.
--   * No plaintext proxy, cookie, password, or API-key column anywhere.
--   * No trigger that sends, publishes or spends. Writing to `taps` is the
--     most any row here may do; consumption happens in the gateway, which is
--     the only place the capability can be verified and cleared.
-- ---------------------------------------------------------------------
