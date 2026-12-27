-- =====================================================================
-- KALKI OS ? db/tenant/006-notifications.sql ? MariaDB 11 only
-- =====================================================================
-- In-app notifications (bell dropdown + prime OS digests). Rows are
-- written by scripts/digest-notifications.py (hourly, LLM-composed with
-- a deterministic fallback) and read/acked via /ops/notifications.
-- dedupe_key makes identical state produce no repeat notification:
-- the writer hashes the facts snapshot and skips the insert (and the
-- LLM call) when the same digest already exists for the org.
--
-- Idempotent: CREATE TABLE IF NOT EXISTS, safe to re-run.
-- =====================================================================

SET NAMES utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`notifications` (
  `id`          CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `org_id`      CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `kind`        VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'digest',
  `title_hi`    VARCHAR(120) NOT NULL,
  `body_hi`     VARCHAR(280) NOT NULL,
  `prime`       TINYINT(1) UNSIGNED NOT NULL DEFAULT 0,
  `dedupe_key`  VARCHAR(190) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `read_at`     DATETIME(3) NULL,
  `created_at`  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`org_id`, `id`),
  UNIQUE KEY `uq_notifications_dedupe` (`org_id`, `dedupe_key`),
  KEY `idx_notifications_org_created` (`org_id`, `created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8;

