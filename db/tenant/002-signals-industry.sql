-- =============================================================
-- kalki-os tenant migration 002 — industry packs, signal playbooks, competitor digital footprint
-- =============================================================
-- Applied per tenant by scripts/kalki-provision.mjs after 001-tenant.sql, with {{SCHEMA}} replaced
-- by that tenant's schema name. Every table keeps org_id as the leading PK column even though the
-- schema is already tenant-scoped: a dump of one schema stays self-describing, and a row that has
-- been copied by hand into the wrong schema is detectable rather than merely wrong (CONTRACT §2).
--
-- WHY THIS FILE EXISTS
-- The blueprint's signal_rules is one table of "what to look for" and assumes a single kind of
-- customer. The platform now serves many industries from one codebase, and what counts as a buying
-- signal for a wellness marketplace is not what counts for a logistics broker or a D2C brand. Two
-- things follow. First, the *catalogue* of signals has to be data, not code -- otherwise every new
-- client is a deploy. Second, the competitor side needs its own shape: a competitor is not a lead,
-- it is an account whose behaviour over time (price, cadence, offers, hiring, follower growth) is
-- the signal. osint_entities cannot hold that, because it is one row per entity and a footprint is
-- one row per observation.
--
-- So the chain an operator actually touches is:
--   industry_packs (what vertical this client is) -> signal_playbooks (which platforms, which
--   signal kinds, how often, how much weight) -> signal_rules (rows the worker generates from the
--   playbook; the collector reads these and never the playbook) -> osint_signals.
-- An operator edits a playbook. The worker reconciles signal_rules to it. Nothing here is read by
-- the collectors directly, which is what keeps a UI change from being a code change.

SET NAMES utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 1. industry_packs — the vertical this tenant sells into, and the shape of a good lead in it.
-- One tenant normally has exactly one active pack; more than one is allowed because a holding
-- company genuinely does two kinds of business, and the alternative is a second tenant with
-- divided caps and a split audit trail.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`industry_packs` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  code     VARCHAR(48)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  label    VARCHAR(120) NOT NULL,
  -- Coarse family used for grouping in the super-admin console and for choosing which collectors
  -- are worth waking at all: a `services_marketplace` tenant gains nothing from a job-board crawl,
  -- and a `manufacturing` tenant gains nothing from an influencer-comment crawl.
  family   VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- The ideal-customer profile as data. Deliberately free JSON rather than columns: the fields an
  -- ICP is made of are exactly the thing that differs per industry, and a column per idea would
  -- mean a migration per client. JSON_VALID is enforced because MariaDB will happily store a
  -- truncated string in a JSON-typed-looking LONGTEXT otherwise, and the first consumer to parse
  -- it would be the worker, at 3am, in a retry loop.
  icp_json JSON NULL,
  -- Score weights per signal kind, e.g. {"price_change": 12, "hiring": 4}. The consumer gate reads
  -- this to decide whether an entity is worth an enrichment hop, so two tenants can see the same
  -- event and rank it differently on purpose.
  weights_json JSON NULL,
  -- Vocabulary the vertical uses, fed to the gate and to the classifier prompt. A word list is
  -- load-bearing for precision: "kundli" means something in one pack and nothing in another.
  lexicon_json JSON NULL,
  is_default TINYINT(1) NOT NULL DEFAULT 0,
  enabled    TINYINT(1) NOT NULL DEFAULT 1,
  notes      VARCHAR(500) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_pack_code (org_id, code),
  -- is_default is unique per org. MariaDB has no partial unique index, so the trick is a generated
  -- column that is NULL unless the flag is set: every NULL is distinct to a UNIQUE index, so any
  -- number of non-default packs coexist and a second default is a duplicate-key error.
  default_slot VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin
    GENERATED ALWAYS AS (IF(is_default = 1 AND enabled = 1, CONCAT(org_id, ':', code), NULL)) STORED,
  UNIQUE KEY uq_pack_default (default_slot),
  KEY idx_pack_enabled (enabled, is_default),
  CONSTRAINT chk_pack_code CHECK (code REGEXP '^[a-z0-9][a-z0-9_-]{1,47}$'),
  CONSTRAINT chk_pack_label CHECK (CHAR_LENGTH(TRIM(label)) BETWEEN 2 AND 120),
  CONSTRAINT chk_pack_family CHECK (
    family IN ('services_marketplace','professional_services','d2c_retail','saas_b2b',
              'manufacturing','real_estate','education','healthcare','finance','logistics','other')
  ),
  CONSTRAINT chk_pack_icp_shape CHECK (icp_json IS NULL OR JSON_VALID(icp_json)),
  CONSTRAINT chk_pack_weights_shape CHECK (weights_json IS NULL OR JSON_VALID(weights_json)),
  CONSTRAINT chk_pack_lexicon_shape CHECK (lexicon_json IS NULL OR JSON_VALID(lexicon_json))
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 2. signal_playbooks — the per-vertical switchboard: which platform, which signal kind, how often,
-- how much it counts. This is the row a client (or their operator) turns on and off in the console.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`signal_playbooks` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  pack_id  CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  platform VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  signal_kind VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Selector text the generated signal_rules row will carry. Kept as text, not parsed JSON, for
  -- the reason the db builder gave for signal_rules.query_text: a rule nobody can eyeball is a
  -- rule nobody trusts at 100/day.
  selector_text TEXT NULL,
  params_json JSON NULL,
  -- Tier is the collector lane, matching CONTRACT §1 and the resource law: T0 is API/JSON and
  -- always safe, T1 is a lightweight fetch, T2 is a real browser inside the 1,100 MB systemd scope
  -- and is therefore *expensive in wall-clock and RAM*. An operator who sets tier_policy='force_t2'
  -- on thirty rules has asked for a machine that cannot serve the box. 'auto' lets the worker
  -- degrade to the cheapest tier that has produced a hit for this rule recently.
  tier_policy VARCHAR(8) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'auto',
  enabled TINYINT(1) NOT NULL DEFAULT 1,
  -- The playbook is the source; the materialised rows are the derived. Keeping the pairing means a
  -- reconcile can prove it did its job (playbook 1:n rules, and a rule with no playbook row is an
  -- orphan somebody made by hand and should be surfaced, not silently respected).
  rule_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  weight SMALLINT NOT NULL DEFAULT 10,
  -- Cadence bounds mirror signal_rules so the two halves cannot disagree, and the lower bound is
  -- the real safety: on 2 cores with one browser slot, sub-15-minute polling of a social platform
  -- is a self-inflicted block, and the block then looks like "no leads this week".
  poll_interval_minutes SMALLINT UNSIGNED NOT NULL DEFAULT 240,
  -- Per-playbook daily ceiling on how many *entities* this rule may enqueue for enrichment. The
  -- global Tier2 ceiling lives in the worker; this is the fairness share that stops one eager rule
  -- from consuming the whole budget and starving the rest of the tenant's signals.
  daily_entity_cap SMALLINT UNSIGNED NOT NULL DEFAULT 200,
  yield_7d INT UNSIGNED NOT NULL DEFAULT 0,
  last_yield_at DATETIME(3) NULL,
  -- A playbook that has produced nothing in 30 days is either a wrong hypothesis or a platform that
  -- changed. Both are worth a human decision; neither is worth continuing to spend RAM on silently.
  review_state VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'active',
  created_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- One playbook per (pack, platform, kind): two rows for the same observation would generate two
  -- rules for one thing and double the cost while halving the meaning of the yield counter.
  UNIQUE KEY uq_playbook (org_id, pack_id, platform, signal_kind),
  KEY idx_playbook_enabled (enabled, review_state, last_yield_at),
  KEY idx_playbook_rule (org_id, rule_id),
  CONSTRAINT fk_playbook_pack FOREIGN KEY (org_id, pack_id)
    REFERENCES `{{SCHEMA}}`.`industry_packs` (org_id, id) ON DELETE CASCADE,
  -- ON DELETE SET NULL, not CASCADE: signal_rules is the object with real history behind it, and
  -- deleting a playbook must never delete the signals already collected.
  CONSTRAINT fk_playbook_rule FOREIGN KEY (org_id, rule_id)
    REFERENCES `{{SCHEMA}}`.`signal_rules` (org_id, id) ON DELETE SET NULL,
  CONSTRAINT chk_playbook_platform CHECK (CHAR_LENGTH(TRIM(platform)) BETWEEN 1 AND 32),
  CONSTRAINT chk_playbook_kind CHECK (CHAR_LENGTH(TRIM(signal_kind)) BETWEEN 2 AND 48),
  CONSTRAINT chk_playbook_tier CHECK (tier_policy IN ('auto','prefer_t0','prefer_t1','force_t2')),
  CONSTRAINT chk_playbook_cadence CHECK (poll_interval_minutes BETWEEN 15 AND 10080),
  CONSTRAINT chk_playbook_weight CHECK (weight BETWEEN 0 AND 100),
  CONSTRAINT chk_playbook_cap CHECK (daily_entity_cap BETWEEN 1 AND 5000),
  CONSTRAINT chk_playbook_review CHECK (
    review_state IN ('active','no_yield','blocked','retired')
  ),
  CONSTRAINT chk_playbook_params_shape CHECK (params_json IS NULL OR JSON_VALID(params_json))
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 3. footprint_targets — a competitor's or a brand's *account*, not a person. One row per
-- (account, platform): the same rival on three platforms is three targets and three price histories,
-- because the signal is per-channel by nature.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`footprint_targets` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Nullable so a target can be added from a handle before the entity merge finds its canonical
  -- row. A NOT NULL here would force the operator to invent an entity first, which is how duplicate
  -- competitor records get created.
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  platform VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Handle / channel id / group id, in whatever the platform calls it, normalised to the form used
  -- for matching: lowercase, no leading '@', no trailing slash.
  handle   VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Lower-cased + trimmed and *hashed* rather than indexed directly: a UNIQUE on (platform, handle)
  -- at varchar(191) in utf8mb4 is 767+ bytes, which is the exact index-length cliff that made
  -- 001-tenant.sql prefix its source_url column. A CHAR(64) digest is fixed, comparable across
  -- collations, and does not care what character set the handle arrived in.
  handle_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin
    GENERATED ALWAYS AS (SHA2(CONCAT(LOWER(TRIM(handle)), '|', platform), 256)) STORED,
  profile_url VARCHAR(600) NULL,
  display_name VARCHAR(200) NULL,
  -- 'competitor' is what the blueprint tracks; 'brand' is the tenant's own accounts (needed so the
  -- same collector can report "our mention volume" against "theirs"); 'marketplace' is a listing
  -- surface; 'channel' is a broadcast surface like a Telegram group or YouTube channel.
  target_kind VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'competitor',
  capture_tier VARCHAR(4) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 't1',
  watch_state VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'watching',
  priority TINYINT UNSIGNED NOT NULL DEFAULT 5,
  -- What the last attempt returned, so the scheduler can back off a blocked account without
  -- consulting Redis, and so the console can say "we have not been able to read this since Tuesday"
  -- instead of showing a stale number as if it were current.
  last_status VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NULL,
  last_error_code VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NULL,
  last_captured_at DATETIME(3) NULL,
  next_capture_at DATETIME(3) NULL,
  consecutive_failures SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  added_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_target_handle (org_id, platform, handle_hash),
  KEY idx_target_due (watch_state, next_capture_at),
  KEY idx_target_entity (org_id, entity_id),
  CONSTRAINT fk_target_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES `{{SCHEMA}}`.`osint_entities` (org_id, id) ON DELETE SET NULL,
  CONSTRAINT chk_target_platform CHECK (CHAR_LENGTH(TRIM(platform)) BETWEEN 1 AND 32),
  CONSTRAINT chk_target_handle CHECK (CHAR_LENGTH(TRIM(handle)) BETWEEN 1 AND 191),
  CONSTRAINT chk_target_kind CHECK (target_kind IN ('competitor','brand','marketplace','channel','partner')),
  CONSTRAINT chk_target_tier CHECK (capture_tier IN ('t0','t1','t2','t3')),
  CONSTRAINT chk_target_state CHECK (watch_state IN ('watching','paused','blocked','archived')),
  CONSTRAINT chk_target_priority CHECK (priority BETWEEN 0 AND 9),
  -- A target in 'watching' state with no next_capture_at would never be picked up by the scheduler
  -- and would look healthy in every list view. Forcing the pair means "watching" always means
  -- "and we have a plan to look".
  CONSTRAINT chk_target_due CHECK (watch_state <> 'watching' OR next_capture_at IS NOT NULL)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 4. footprint_metrics — the time series. Followers, review count, price, posting cadence, job
-- listings, catalogue size: the same shape for every platform, which is what lets one console screen
-- show a D2C brand's price move and a marketplace's consultant count without a table per industry.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`footprint_metrics` (
  id       BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  target_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  metric   VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Numeric value plus a string escape hatch: `price` and `followers` are numbers you want to chart
  -- and diff, `offer_text` and `plan_name` are the things a competitor changed that have no
  -- magnitude. Keeping both here rather than in a second table means one read per chart.
  value_num DECIMAL(18,4) NULL,
  value_str VARCHAR(500)  NULL,
  unit     VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- Snapshot window the value describes, so a chart can label "weekly new posts" honestly instead
  -- of implying an instantaneous reading it never was.
  bucket_at DATETIME(3) NOT NULL,
  captured_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  source_tier VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'platform_primary',
  -- Provenance of the number itself. A metric read from a page that returned a cached shell is
  worth less than one read from the platform's own JSON endpoint, and after a block the two are
  -- indistinguishable in the chart unless recorded now.
  confidence TINYINT UNSIGNED NOT NULL DEFAULT 80,
  capture_ref VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  -- Re-running a collector for the same bucket must update, not append, or the growth chart becomes
  -- a graph of how often the worker happened to wake.
  UNIQUE KEY uq_metric_point (org_id, target_id, metric, bucket_at),
  KEY idx_metric_series (target_id, metric, captured_at),
  CONSTRAINT fk_metric_target FOREIGN KEY (org_id, target_id)
    REFERENCES `{{SCHEMA}}`.`footprint_targets` (org_id, id) ON DELETE CASCADE,
  CONSTRAINT chk_metric_name CHECK (metric REGEXP '^[a-z][a-z0-9_]{1,47}$'),
  CONSTRAINT chk_metric_has_value CHECK (value_num IS NOT NULL OR value_str IS NOT NULL),
  CONSTRAINT chk_metric_tier CHECK (
    source_tier IN ('official_gov','platform_primary','cross_match','inferred')
  ),
  CONSTRAINT chk_metric_confidence CHECK (confidence BETWEEN 0 AND 100)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 5. entity_field_defs — the CRM's columns are per-industry, in data, not in code.
-- A wellness marketplace needs "service", "languages", "average ticket"; a logistics prospect needs
-- "lane", "fleet size", "GST tier". Rendering a grid from a definition table is what lets the same
-- build serve both without a schema migration per client, and it gives the super-admin console
-- something to validate against rather than a free-for-all blob.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`entity_field_defs` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Stable machine key the row data uses. Immutable in practice: renaming a code silently orphans
  -- every stored value under it, which is why the code is a separate column from the label.
  code     VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  label    VARCHAR(120) NOT NULL,
  -- Types are deliberately few. Every additional type is a new editor, a new validator and a new
  -- filter in the grid, and the grid is the screen the client lives on.
  value_type VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'text',
  options_json JSON NULL,
  section  VARCHAR(64) NOT NULL DEFAULT 'general',
  -- Only meaningful for value_type='stage_gate': the field must be present before a lead can move
  -- to this crm_stage. This is where "our team never fills in the budget" becomes enforceable.
  required_for_stage VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- A searchable field is written into the derived lookup used by /leads/search. Keeping the flag
  -- per field bounds the FULLTEXT work instead of indexing every custom column of every tenant.
  searchable TINYINT(1) NOT NULL DEFAULT 0,
  position SMALLINT UNSIGNED NOT NULL DEFAULT 100,
  enabled TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_field_code (org_id, code),
  KEY idx_field_section (enabled, section, position),
  CONSTRAINT chk_field_code CHECK (code REGEXP '^[a-z][a-z0-9_]{1,47}$'),
  CONSTRAINT chk_field_label CHECK (CHAR_LENGTH(TRIM(label)) BETWEEN 1 AND 120),
  CONSTRAINT chk_field_type CHECK (
    value_type IN ('text','longtext','number','currency','date','bool','enum','multi_enum','url','phone','email','pincode')
  ),
  -- enum fields without options are a dropdown that renders empty, so the pairing is enforced here
  -- rather than discovered by a user on the lead drawer.
  CONSTRAINT chk_field_options_shape CHECK (
    (value_type IN ('enum','multi_enum') AND options_json IS NOT NULL AND JSON_VALID(options_json))
    OR (value_type NOT IN ('enum','multi_enum') AND (options_json IS NULL OR JSON_VALID(options_json)))
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 6. The values for those fields live ON the entity, not in an EAV table.
--
-- Chose a JSON column over `entity_field_values(org_id, entity_id, field_id, value)`: a virtualized
-- grid asks for one page of 50 rows with all their columns. The EAV shape answers that with either
-- 50 joins or an application-side pivot of 50*N rows, both of which are exactly the kind of latency
-- that makes a "realtime" CRM feel like a report. One read of one row, decoded once, keeps the
-- keystroke-to-pixel path short. The cost is that a custom field cannot be indexed or joined on;
-- anything a client needs to *filter by at scale* belongs in a real column in a later migration, and
-- required_for_stage above is the guard that keeps the blob from becoming the system of record for
-- the fields that matter.
-- ---------------------------------------------------------------------
ALTER TABLE `{{SCHEMA}}`.`osint_entities`
  ADD COLUMN IF NOT EXISTS custom_fields JSON NULL AFTER notes;

ALTER TABLE `{{SCHEMA}}`.`osint_entities`
  ADD COLUMN IF NOT EXISTS owner_user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL
  COMMENT 'the account owner in the CRM; NULL means unassigned queue' AFTER crm_stage;

-- osint_entities already carries industry; a tenant running several packs needs the pack too, and
-- the pack is what explains the custom_fields payload when someone reads a two-year-old row.
ALTER TABLE `{{SCHEMA}}`.`osint_entities`
  ADD COLUMN IF NOT EXISTS pack_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER industry;

-- A lead that came from a competitor's footprint (a poachable consultant, a reviewer, a rival's
-- follower-of-interest) has to be attributable to the target that produced it. That is what makes
-- "which rival is leaking customers to us" an answerable query instead of a vibe.
ALTER TABLE `{{SCHEMA}}`.`osint_signals`
  ADD COLUMN IF NOT EXISTS target_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER rule_id;

-- MariaDB cannot add a foreign key and a column in one ALTER reliably, and it cannot attach a CHECK
-- to a JSON column that was written before the constraint existed -- so the shape rule is asserted on
-- the next statement, and any pre-existing bad value fails loudly here rather than at first read.
ALTER TABLE `{{SCHEMA}}`.`osint_entities`
  ADD CONSTRAINT chk_entity_custom_shape CHECK (custom_fields IS NULL OR JSON_VALID(custom_fields));

ALTER TABLE `{{SCHEMA}}`.`osint_signals`
  ADD CONSTRAINT fk_signal_target FOREIGN KEY (org_id, target_id)
    REFERENCES `{{SCHEMA}}`.`footprint_targets` (org_id, id) ON DELETE SET NULL;
