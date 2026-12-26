-- 005-registries.sql — Real-time RERA projects, newly launched companies/domains
-- (Astrology/Vastu/Occult rivals + Real Estate/Interior/Architect/Builder buyers),
-- and smart per-source fetch caps. InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8.

CREATE TABLE IF NOT EXISTS rera_projects (
  id              CHAR(36)        NOT NULL,
  org_id          CHAR(36)        NOT NULL,
  state_code      VARCHAR(16)     NOT NULL,
  reg_no          VARCHAR(120)    NOT NULL,
  project_name    VARCHAR(240)    NOT NULL,
  promoter_name   VARCHAR(200)    NULL,
  project_type    VARCHAR(48)     NULL,
  status          VARCHAR(48)     NOT NULL DEFAULT 'registered',
  city            VARCHAR(120)    NULL,
  district        VARCHAR(120)    NULL,
  state           VARCHAR(120)    NULL,
  pin_code        CHAR(6)         NULL,
  lat             DECIMAL(9,6)    NULL,
  lng             DECIMAL(9,6)    NULL,
  website         VARCHAR(500)    NULL,
  phone_e164      VARCHAR(20)     NULL,
  email           VARCHAR(320)    NULL,
  source_name     VARCHAR(48)     NOT NULL,
  source_url      VARCHAR(500)    NOT NULL,
  entity_id       CHAR(36)        NULL,
  raw_meta        LONGTEXT        NULL,
  first_seen_at   DATETIME(3)     NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  last_seen_at    DATETIME(3)     NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id, org_id),
  UNIQUE KEY uq_rera_state_reg (org_id, state_code, reg_no),
  KEY idx_rera_city (org_id, city, first_seen_at),
  KEY idx_rera_pin (org_id, pin_code),
  KEY idx_rera_entity (org_id, entity_id)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS company_launches (
  id                CHAR(36)      NOT NULL,
  org_id            CHAR(36)      NOT NULL,
  source_name       VARCHAR(48)   NOT NULL,
  unique_key        VARCHAR(255)  NOT NULL,
  vertical          VARCHAR(32)   NOT NULL,
  entity_role       VARCHAR(16)   NOT NULL DEFAULT 'consumer',
  company_name      VARCHAR(240)  NOT NULL,
  domain            VARCHAR(255)  NULL,
  cin_or_reg        VARCHAR(80)   NULL,
  city              VARCHAR(120)  NULL,
  state             VARCHAR(120)  NULL,
  pin_code          CHAR(6)       NULL,
  lat               DECIMAL(9,6)  NULL,
  lng               DECIMAL(9,6)  NULL,
  website           VARCHAR(500)  NULL,
  email             VARCHAR(320)  NULL,
  phone_e164        VARCHAR(20)   NULL,
  whatsapp_e164     VARCHAR(20)   NULL,
  enrichment_status VARCHAR(24)   NOT NULL DEFAULT 'pending',
  source_url        VARCHAR(500)  NOT NULL,
  entity_id         CHAR(36)      NULL,
  detected_at       DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  enriched_at       DATETIME(3)   NULL,
  PRIMARY KEY (id, org_id),
  UNIQUE KEY uq_launch_source_key (org_id, source_name, unique_key),
  KEY idx_launch_vertical (org_id, vertical, detected_at),
  KEY idx_launch_role_status (org_id, entity_role, enrichment_status),
  KEY idx_launch_domain (org_id, domain),
  KEY idx_launch_pin (org_id, pin_code)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS registry_fetch_caps (
  source_name     VARCHAR(48)     NOT NULL,
  window_day      CHAR(10)        NOT NULL,
  window_hour     CHAR(13)        NOT NULL,
  fetched_today   INT UNSIGNED    NOT NULL DEFAULT 0,
  fetched_hour    INT UNSIGNED    NOT NULL DEFAULT 0,
  daily_cap       INT UNSIGNED    NOT NULL DEFAULT 300,
  hourly_cap      INT UNSIGNED    NOT NULL DEFAULT 40,
  cursor_value    VARCHAR(255)    NULL,
  last_status     VARCHAR(24)     NOT NULL DEFAULT 'ok',
  last_error      VARCHAR(240)    NULL,
  last_run_at     DATETIME(3)     NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (source_name)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;
