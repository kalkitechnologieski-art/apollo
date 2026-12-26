-- =============================================================
-- kalki-os control migration 002 — white-label connector flows, per-tenant branding, industry catalogue
-- =============================================================
-- Control schema, not tenant schema: these three tables describe *the platform's* relationship to a
-- tenant (who may connect, what the console looks like when they do, which verticals we sell into),
-- and none of them hold lead data. CONTRACT §2 keeps identity, credentials and org configuration here.
--
-- THE CONNECT FLOW IS AN AUTHORISATION, NOT A SEND. Owner decision, 20 Dec 2026: WhatsApp runs over
-- the white-label connector lane, one tenant at a time, initiated by that tenant's founder in their
-- own browser. Completing a connection grants the platform the right to send *on the tenant's own
-- account to their own opted-in contacts*; it does not authorise any message. Every send still needs
-- its own tap against its own body hash (CONTRACT §8.1). This table stores the handshake, never a
-- token -- the token lands in org_credentials, encrypted, by the code that finishes the flow.

-- ---------------------------------------------------------------------
-- 1. connect_flows — one row per connector handshake, single-use, short-lived, fail-closed.
-- ---------------------------------------------------------------------
USE `kalki_control`;

CREATE TABLE IF NOT EXISTS connect_flows (
  id         CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id     VARCHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  initiated_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Neutral capability label the UI shows ("WhatsApp business messaging"). The connector platform's
  -- own name lives in config and in one adapter module, never here, because this row is readable by
  -- a tenant and appears in their audit log (CONTRACT §8.3).
  capability VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  provider   VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'default',
  state      VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'staged',
  -- Opaque value handed to the connector and returned on the callback. It is derived with the HMAC
  -- blinding secret rather than being a random blob, so verification is a recompute and a replay
  -- against a different org fails the equality check without a lookup -- the same property that
  -- makes the session cookies unguessable and unjoinable across tenants.
  state_token CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- Single use is enforced structurally, not by convention: consumed_at is written by exactly one
  -- UPDATE whose WHERE clause requires it to still be NULL. Two callbacks racing on one flow means
  -- one of them is a replay, and the loser must not be able to bind credentials.
  nonce_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  redirect_after VARCHAR(500) NULL,
  -- What the connector reports back about the account, kept non-secret: the display name and the
  -- number tail are what the founder needs to see to confirm they connected the right business.
  bound_label VARCHAR(200) NULL,
  bound_ref  VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL,
  credential_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  failure_code VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ip VARBINARY(16) NULL,
  user_agent VARCHAR(280) NULL,
  expires_at DATETIME(3) NOT NULL,
  consumed_at DATETIME(3) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (id),
  -- An org may hold only one *live* flow per capability at a time. Two open handshakes for the same
  -- mailbox is how a founder ends up with a binding they did not finish and cannot explain.
  live_slot VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin
    GENERATED ALWAYS AS (IF(consumed_at IS NULL AND credential_id IS NULL, CONCAT(org_id, '|', capability), NULL)) STORED,
  UNIQUE KEY uq_flow_live (live_slot),
  UNIQUE KEY uq_flow_token (state_token),
  KEY idx_flow_expiry (expires_at),
  KEY idx_flow_org (org_id, capability, created_at),
  CONSTRAINT fk_flow_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  CONSTRAINT chk_flow_capability CHECK (
    capability IN ('whatsapp_messaging','email_smtp','cold_outreach','crm_sync','calendar','payments','social_read')
  ),
  CONSTRAINT chk_flow_state CHECK (state IN ('staged','redirected','awaiting_verify','bound','failed','expired','revoked')),
  -- Expiry inside the row, not only in Redis: a callback that arrives after the window must be
  -- refused by the database even if the cache entry was lost, because the cache is the part of this
  -- system that is allowed to disappear.
  CONSTRAINT chk_flow_short_lived CHECK (
    expires_at > created_at AND expires_at <= DATE_ADD(created_at, INTERVAL 15 MINUTE)
  ),
  CONSTRAINT chk_flow_token_shape CHECK (state_token REGEXP '^[0-9a-f]{64}$'),
  -- A bound flow must point at the credential row it created, and nothing else may.
  CONSTRAINT chk_flow_bound_has_credential CHECK (
    (state = 'bound') = (credential_id IS NOT NULL)
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 2. org_branding — per-tenant white-label, because the console is one build serving many clients.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS org_branding (
  org_id    CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  product_name VARCHAR(120) NOT NULL,
  -- Logo and mark are stored as data URLs capped at the size the client resizes them to before
  -- upload; the incumbent does the same with profile pictures in PG, and the reason is the same:
  -- no object-storage round trip, no signed URL to leak, and the console renders offline.
  logo_data_url MEDIUMTEXT NULL,
  mark_data_url MEDIUMTEXT NULL,
  accent_hex CHAR(7) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '#C9A227',
  base_hex   CHAR(7) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '#0B132B',
  -- Support surface a client's own team sees instead of ours.
  support_email VARCHAR(320) NULL,
  support_whatsapp VARCHAR(20) CHARACTER SET ascii COLLATE ascii_bin NULL,
  help_url VARCHAR(500) NULL,
  hide_platform_branding TINYINT(1) NOT NULL DEFAULT 0,
  -- Custom domain is deferred (owner decision 20 Dec 2026: one console, org switcher, in-app
  -- white-label). The column pair exists so the later feature is a state change on a row that is
  -- already here, rather than a migration under time pressure; nothing serves a domain until verified.
  custom_domain VARCHAR(253) CHARACTER SET ascii COLLATE ascii_bin NULL,
  domain_verified_at DATETIME(3) NULL,
  updated_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id),
  UNIQUE KEY uq_brand_domain (custom_domain),
  CONSTRAINT fk_brand_org FOREIGN KEY (org_id) REFERENCES orgs (id) ON DELETE CASCADE,
  CONSTRAINT chk_brand_name CHECK (CHAR_LENGTH(TRIM(product_name)) BETWEEN 2 AND 120),
  CONSTRAINT chk_brand_accent_shape CHECK (accent_hex REGEXP '^#[0-9A-Fa-f]{6}$'),
  CONSTRAINT chk_brand_base_shape CHECK (base_hex REGEXP '^#[0-9A-Fa-f]{6}$'),
  -- A domain is not usable until it resolves and gets a certificate; storing it unverified is fine,
  -- *serving* on it is a different question that this CHECK keeps answerable.
  CONSTRAINT chk_brand_domain_shape CHECK (
    custom_domain IS NULL OR custom_domain REGEXP '^[a-z0-9.-]+\.[a-z]{2,}$'
  ),
  CONSTRAINT chk_brand_wa_shape CHECK (
    support_whatsapp IS NULL OR support_whatsapp REGEXP '^[1-9][0-9]{7,14}$'
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 3. industry_catalogue — the verticals the platform ships packs for, and what each one turns on.
-- Control-side because it is *our* product configuration, replicated into a tenant at provisioning
-- time; a tenant editing its own copy must not change anyone else's defaults.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS industry_catalogue (
  code     VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  label    VARCHAR(120) NOT NULL,
  family   VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- The playbook rows a new tenant gets seeded with, as data. This is the difference between
  -- "multi-tenant" and "configurable": a new industry is a row here plus a pack copy, not a release.
  defaults_json JSON NOT NULL,
  platforms_json JSON NOT NULL,
  -- Which collectors are worth starting for this vertical, so the worker can skip a whole tier for a
  -- tenant that has no use for it on a 2-core box.
  collector_tiers VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 't0,t1',
  is_public TINYINT(1) NOT NULL DEFAULT 1,
  sort_order SMALLINT UNSIGNED NOT NULL DEFAULT 100,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (code),
  KEY idx_catalogue_public (is_public, sort_order),
  CONSTRAINT chk_catalogue_code CHECK (code REGEXP '^[a-z0-9][a-z0-9_-]{1,47}$'),
  CONSTRAINT chk_catalogue_family CHECK (
    family IN ('services_marketplace','professional_services','d2c_retail','saas_b2b',
              'manufacturing','real_estate','education','healthcare','finance','logistics','other')
  ),
  CONSTRAINT chk_catalogue_tiers CHECK (collector_tiers REGEXP '^t[0-3](,t[0-3]){0,3}$'),
  CONSTRAINT chk_catalogue_defaults_shape CHECK (JSON_VALID(defaults_json)),
  CONSTRAINT chk_catalogue_platforms_shape CHECK (JSON_VALID(platforms_json))
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- Least-privilege runtime grants for kalki_api matching 001-control.sql.
GRANT SELECT, INSERT, UPDATE ON `kalki_control`.`connect_flows` TO 'kalki_api'@'%';
GRANT SELECT ON `kalki_control`.`industry_catalogue` TO 'kalki_api'@'%';

