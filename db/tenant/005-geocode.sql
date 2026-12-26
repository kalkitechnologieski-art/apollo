-- =====================================================================
-- KALKI OS · db/tenant/005-geocode.sql · MariaDB 11 only
-- =====================================================================
-- Geocode stamps written by geodata/backfill_geocode.py from
-- collectors/geocode.py. `geo_level` is the resolution ladder
-- (pin_exact > city > state; NULL means "not geocoded by the backfill --
-- pre-existing coordinates are preserved, never reclassified") and
-- `geo_confidence` is that level's confidence (95 / 70 / 50).
--
-- osint_signals gains its own lat/lng because the map aggregate groups
-- signal rows directly; the values are denormalised from the signal's
-- entity at backfill time (a signal's place is its entity's place).
-- /map/signals keeps reading the entity columns, so an unmigrated signal
-- row still resolves through the join.
--
-- Idempotent: ADD COLUMN IF NOT EXISTS, safe to re-run. New tenants get
-- the same columns from 001-tenant.sql's CREATE TABLEs.
-- =====================================================================

SET NAMES utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;

ALTER TABLE `{{SCHEMA}}`.`osint_entities`
  ADD COLUMN IF NOT EXISTS geo_level      VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ADD COLUMN IF NOT EXISTS geo_confidence TINYINT UNSIGNED NULL;

ALTER TABLE `{{SCHEMA}}`.`osint_signals`
  ADD COLUMN IF NOT EXISTS lat            DECIMAL(9,6) NULL,
  ADD COLUMN IF NOT EXISTS lng            DECIMAL(9,6) NULL,
  ADD COLUMN IF NOT EXISTS geo_level      VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ADD COLUMN IF NOT EXISTS geo_confidence TINYINT UNSIGNED NULL;
