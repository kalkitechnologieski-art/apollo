-- =============================================================
-- kalki-os tenant migration 004 — enrichment state, hop telemetry, collection ledger, archive proof
-- =============================================================
-- Applied per tenant by scripts/kalki-provision.mjs after 001-003, with {{SCHEMA}} replaced by that
-- tenant's schema name, exactly like the files before it.
--
-- WHY THIS FILE EXISTS
-- The worker was written by a different hand than 001-tenant.sql, against CONTRACT.md, and the two
-- disagree (scripts/verify-schema-drift.py reports it). Most of that disagreement is the worker's
-- fault and is fixed in the worker. This file is the part that is not: four pieces of state the
-- enrichment engine *demonstrably needs* and 001 never gave it. Each one below is justified by the
-- code path that would otherwise be unable to run, not by a general desire for more columns.
--
-- WHAT THIS FILE DELIBERATELY DOES NOT DO
-- It does not rename anything 001 already defines, and it does not add a settings blob to
-- organization_settings. 001 models caps as columns (cold_email_daily_cap, whatsapp_hourly_cap, ...)
-- and the api writes those columns; a second representation of the same knob in the same schema is how
-- two sources of truth get to disagree silently. Collection caps are not here either — they belong to
-- signal_playbooks.daily_entity_cap (002), which is per platform and per signal kind, which is what
-- "serve many industries" actually needs. See CONTRACT §6.

SET NAMES utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 1. enrichment_jobs — the resumable multi-hop state.
--
-- The enricher walks five hops (collectors/enrich.py HOPS) inside one job, and each hop can be
-- sniped by the cgroup. Three consequences, which are why these columns are not optional:
--   * `tier` — a sniped job is re-queued ONE TIER CHEAPER (attested -> rendered). Without the column
--     the fallback has nowhere to be written, and "retry cheaper" silently becomes "retry identical",
--     which on this box means the same OOM at the same hour tomorrow.
--   * `hop` + `cursor_json` — the position to resume from. Without them a job that died on hop 4
--     restarts at hop 1 and re-pays every upstream tool call.
--   * `priority` + `idempotency_key` — a tick that re-runs must not mint a second job for the same
--     entity. db.queue_job's ON DUPLICATE KEY UPDATE is the idempotency mechanism, and it only fires
--     if a UNIQUE KEY exists to collide with.
--
-- `idempotency_key` is NOT NULL on purpose: in MySQL/MariaDB a UNIQUE index treats NULLs as distinct,
-- so a nullable key makes the duplicate check quietly never match and every re-tick inserts a row.
-- ---------------------------------------------------------------------
ALTER TABLE `{{SCHEMA}}`.`enrichment_jobs`
  ADD COLUMN tier TINYINT UNSIGNED NOT NULL DEFAULT 2
    COMMENT 'capture ceiling for this attempt: 0 curl, 1 attested, 2 rendered, 3 harvest',
  ADD COLUMN hop  TINYINT UNSIGNED NOT NULL DEFAULT 1
    COMMENT 'the five-hop ladder; 1 when queued, advanced by the cursor on each resume',
  ADD COLUMN cursor_json JSON NULL
    COMMENT 'EnrichCursor.to_json(): per-hop yields, tool costs, digests',
  ADD COLUMN priority TINYINT UNSIGNED NOT NULL DEFAULT 50
    COMMENT '0-100; higher claims first within a tenant',
  ADD COLUMN idempotency_key VARCHAR(190) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT ''
    COMMENT 'caller-supplied, org-prefixed; the ON DUPLICATE target',
  ADD UNIQUE KEY uq_job_idempotency (org_id, idempotency_key),
  ADD CONSTRAINT chk_job_tier CHECK (tier BETWEEN 0 AND 3),
  ADD CONSTRAINT chk_job_hop CHECK (hop BETWEEN 1 AND 5),
  ADD CONSTRAINT chk_job_priority CHECK (priority <= 100);

-- The claim is ordered by priority and it must stay a range scan on the index 001 already built, so
-- the new ordering column rides an index of its own rather than forcing a filesort on the hot path.
ALTER TABLE `{{SCHEMA}}`.`enrichment_jobs`
  ADD KEY idx_job_claim_priority (status, next_retry_at, priority);

-- ---------------------------------------------------------------------
-- 2. enrichment_hop_costs — one row per hop attempt.
--
-- This is the OOM accounting the resource law is tuned against. CONTRACT §7 puts MemoryMax=1100M on a
-- Tier2 scope and 001's ram_peak_mb on the job row records the worst peak of the whole job; neither
-- tells the owner WHICH hop costs what. Without this table the only way to answer "why is enrichment
-- slow for this tenant" is to run it again and watch. With it, the answer is a GROUP BY.
--
-- The key is (org_id, job_id, hop): a retried job re-walks the same hop, and ON DUPLICATE keeps the
-- latest measurement rather than accumulating a history nobody reads. Hop-level history lives in the
-- parquet archive (004 section 4), not here.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`enrichment_hop_costs` (
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  job_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  hop      TINYINT UNSIGNED NOT NULL,
  hop_name VARCHAR(32)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- The Outcome enum from collectors/base.py, as text: a blocked source and a runtime crash are
  -- different answers and the console must be able to count them separately.
  status   VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  reason   VARCHAR(200) NULL,
  elapsed_ms INT UNSIGNED NOT NULL DEFAULT 0,
  tool_calls   SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  ram_peak_mb  INT UNSIGNED NOT NULL DEFAULT 0,
  -- Which class of source this hop's yield came from (collectors/provenance.py SourceTier). Kept here
  -- because confidence is per observation, not per job: hop 4 is official_gov and hop 3 is cross_match.
  source_tier  VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  captured_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, job_id, hop),
  KEY idx_hop_cost_job (org_id, job_id),
  KEY idx_hop_cost_name (org_id, hop_name, captured_at),
  CONSTRAINT fk_hop_cost_job FOREIGN KEY (org_id, job_id)
    REFERENCES enrichment_jobs (org_id, id) ON DELETE CASCADE,
  CONSTRAINT chk_hop_cost_hop CHECK (hop BETWEEN 1 AND 5),
  CONSTRAINT chk_hop_cost_tier CHECK (
    source_tier IN ('official_gov','platform_primary','cross_match','inferred')
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8;

-- ---------------------------------------------------------------------
-- 3. collect_counters — the durable mirror of the Redis collection throttle.
--
-- 001's daily_counters is the SEND ledger and cannot host these rows: it is keyed
-- (org_id, counter_date, channel), its columns are sent/failed/cap, and
-- chk_counter_channel restricts channel to ('email','whatsapp'). The worker's counters are the
-- opposite axis — how much we *read* per platform (collected/gated/enriched/archived). Redis is the
-- throttle because it is fast; this table is the record because Redis runs volatile-lru and can evict
-- the whole keyspace under memory pressure, which is exactly when the owner wants to know what the
-- worker had already done.
--
-- No cap CHECK here, deliberately: the caps live in signal_playbooks.daily_entity_cap and are per
-- platform and per signal kind, so a bound on this row would have to duplicate that policy and would
-- then be a second source of truth about the same limit. The throttle is enforced where the cap lives.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`collect_counters` (
  org_id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  counter_date DATE NOT NULL COMMENT 'IST calendar day, computed in the app (see 001 daily_counters)',
  platform     VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  kind         VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  amount       INT UNSIGNED NOT NULL DEFAULT 0,
  first_at     DATETIME(3) NULL,
  last_at      DATETIME(3) NULL,
  updated_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                        ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, counter_date, platform, kind),
  KEY idx_collect_counter_day (counter_date, platform),
  CONSTRAINT chk_collect_kind CHECK (kind IN ('collected','gated','enriched','archived')),
  CONSTRAINT chk_collect_amount CHECK (amount BETWEEN 1 AND 1000000)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8;

-- ---------------------------------------------------------------------
-- 4. archive_ledger — proof of retention, written after a successful upload.
--
-- collectors/archive.py has always built the row for this table (rows_to_ledger, whose docstring names
-- it) and worker/jobs.py has always tried to write it. Nothing created it, so the monthly archive
-- reported "archived" and then threw on the ledger insert. This is the table that answers the only
-- question an owner has about retention: *is month X actually in cold storage, and is the object the
-- one we wrote?*
--
-- Keyed (org_id, dt, table_name) with dt = 'YYYY-MM': one org-month of one table is one object, so a
-- re-run of the archive job for the same month updates the proof instead of adding a second claim
-- about the same month. sha256 is the object digest, which is what makes a silently-truncated
-- upload detectable on restore rather than at restore time.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`archive_ledger` (
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  dt       CHAR(7) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'YYYY-MM (IST month of the export)',
  table_name VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  object_key VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  row_count    BIGINT UNSIGNED NOT NULL DEFAULT 0,
  sha256       CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  compression  VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'zstd',
  archived_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, dt, table_name),
  KEY idx_archive_ledger_key (org_id, object_key),
  -- A month string, not a date: the export boundary is a calendar month, and a row that claims
  -- '2026-12-15' means someone formatted the wrong value, which would split one month across two
  -- ledger rows and make "what do we hold" unanswerable.
  CONSTRAINT chk_archive_month CHECK (dt REGEXP '^[0-9]{4}-(0[1-9]|1[0-2])$'),
  CONSTRAINT chk_archive_sha CHECK (sha256 REGEXP '^[0-9a-f]{64}$'),
  CONSTRAINT chk_archive_compression CHECK (compression IN ('zstd','gzip','none'))
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8;
