-- =============================================================
-- kalki-os tenant migration 003 — WhatsApp outreach: binding, templates, consent, threads, receipts
-- =============================================================
-- Same rules as 002: applied per tenant by scripts/kalki-provision.mjs, {{SCHEMA}} substituted.
--
-- WHAT LIVES HERE AND WHAT DOES NOT
-- The connector's tokens (business access token, app secret, webhook verify token) are NOT in a
-- tenant schema. They are per-org encrypted rows in kalki_control.org_credentials, because the
-- control plane is the only place with the master key, the rotation path, and the audit trail for a
-- credential read. What a tenant schema legitimately holds is the *non-secret* shape of the
-- account: which phone number is bound, its display name, its messaging limit tier, which templates
-- Meta has approved, and the conversation history that the client's own sales team works from.
-- A row here that looks like a secret is a bug; the columns are named to make that visible.
--
-- THE PROVIDER IS NOT NAMED IN THIS SCHEMA. Owner decision 20 Dec 2026 is that WhatsApp runs through
-- the white-label connector lane, and the connector platform's own name belongs in one adapter
-- module and one env value, never in a table, a UI string, a log line or an error body (CONTRACT
-- §8.3). `channel = 'whatsapp'` and `binding_kind` say what the customer recognises; nothing here
-- says who operates the pipe behind it.
--
-- CONSENT IS A TABLE, NOT A FLAG. WhatsApp Business Cloud policy makes the recipient's opt-in the
-- sender's liability, and a rejection that arrives with an opt-out message needs to be provable
-- after the fact. A boolean on the entity cannot survive that: no source, no timestamp, no text, no
-- withdrawal history. So opt-in is its own append-friendly record, and suppression (001) stays the
-- hard stop that outranks it.

SET NAMES utf8mb4 COLLATE utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 1. wa_bindings — which WhatsApp Business number this tenant sends from, and what it is allowed to do.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`wa_bindings` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  binding_kind VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'cloud_api',
  -- External identifiers are public once a message is delivered (the number the customer sees, the
  -- display name in their thread). They are stored because the console has to show them; they are
  -- not secrets and must not be treated as the authorisation to send.
  wa_account_ref  VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL,
  phone_number_ref VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- E.164 without the '+' is what every outbound API wants; the last four are what a UI may show a
  -- member who has no business reading the whole number.
  phone_e164      VARCHAR(20)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  phone_tail      VARCHAR(4)   CHARACTER SET ascii COLLATE ascii_bin
    GENERATED ALWAYS AS (IF(phone_e164 IS NULL, NULL, RIGHT(phone_e164, 4))) STORED,
  display_name    VARCHAR(200) NULL,
  verified_business TINYINT(1) NOT NULL DEFAULT 0,
  -- Meta tiers are per-account, not per-platform, and they change with quality. Storing the tier the
  -- connector reported -- rather than assuming the owner's cap -- is what stops a campaign from
  -- queueing 5,000 messages to an account permitted 250/day and getting the number downgraded.
  limit_tier      VARCHAR(24)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  limit_daily     INT UNSIGNED NULL,
  quality_rating  VARCHAR(12)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  status          VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'pending',
  -- The control-plane credential row this binding decrypts against. A reference, never a value.
  credential_ref  CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  webhook_state   VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'unverified',
  last_error_code VARCHAR(48)  CHARACTER SET ascii COLLATE ascii_bin NULL,
  connected_at    DATETIME(3) NULL,
  disconnected_at DATETIME(3) NULL,
  created_by      CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_binding_account (org_id, wa_account_ref),
  -- One *live* binding per org: two active numbers means two rate-limit ledgers and two opt-in
  -- stories, and daily_counters (001) is keyed per channel, not per number. A second binding is
  -- allowed only after the first is disconnected or superseded, which the generated slot expresses.
  live_slot VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin
    GENERATED ALWAYS AS (IF(status IN ('connected','degraded'), org_id, NULL)) STORED,
  UNIQUE KEY uq_binding_live (live_slot),
  KEY idx_binding_status (status, updated_at),
  CONSTRAINT chk_binding_kind CHECK (binding_kind IN ('cloud_api','embedded_signup','bsp_hosted','onprem_gateway')),
  CONSTRAINT chk_binding_status CHECK (
    status IN ('pending','connected','degraded','disconnected','rejected','suspended')
  ),
  CONSTRAINT chk_binding_quality CHECK (
    quality_rating IS NULL OR quality_rating IN ('GREEN','YELLOW','RED')
  ),
  CONSTRAINT chk_binding_webhook CHECK (webhook_state IN ('unverified','verified','failing')),
  -- A binding that claims to be connected with nothing to send as is a UI artefact, not an account.
  CONSTRAINT chk_binding_connected_complete CHECK (
    status <> 'connected' OR (phone_e164 IS NOT NULL AND connected_at IS NOT NULL)
  ),
  CONSTRAINT chk_binding_phone_shape CHECK (
    phone_e164 IS NULL OR phone_e164 REGEXP '^[1-9][0-9]{7,14}$'
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 2. wa_template_mirror — the approval state of each message template, mirrored from the platform.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`wa_template_mirror` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  name     VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  language VARCHAR(16)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'en',
  category VARCHAR(24)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'marketing',
  status   VARCHAR(24)  CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'draft',
  rejection_reason VARCHAR(400) NULL,
  -- The variable count and order matter to the sender: a template with three placeholders sent with
  -- two arguments is either a failed send or a message with a hole in it, and neither should be
  -- discovered after the tap has been granted.
  variable_count TINYINT UNSIGNED NOT NULL DEFAULT 0,
  variables_json JSON NULL,
  -- sha256 over the canonical body. This is what the Tap Law binds a one-time approval to: the owner
  -- approves *this text*, and a later edit that changes the hash cannot be sent under the old tap.
  body_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  body_preview VARCHAR(700) NULL,
  remote_ref VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL,
  last_synced_at DATETIME(3) NULL,
  created_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_template (org_id, name, language),
  KEY idx_template_status (status, last_synced_at),
  CONSTRAINT chk_template_name CHECK (name REGEXP '^[a-z0-9_]{1,120}$'),
  CONSTRAINT chk_template_lang CHECK (language REGEXP '^[a-z]{2}(_[A-Z]{2})?$'),
  CONSTRAINT chk_template_category CHECK (category IN ('utility','marketing','authentication')),
  CONSTRAINT chk_template_status CHECK (
    status IN ('draft','pending','approved','rejected','paused','disabled')
  ),
  CONSTRAINT chk_template_vars_shape CHECK (variables_json IS NULL OR JSON_VALID(variables_json)),
  -- Rejected templates have to say why, or the client resubmits blind and the queue churns.
  CONSTRAINT chk_template_reject_reason CHECK (
    status <> 'rejected' OR CHAR_LENGTH(TRIM(COALESCE(rejection_reason,''))) > 0
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 3. contact_consents — the opt-in ledger, one row per (entity, channel) with its history appended.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`contact_consents` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  channel  VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'whatsapp',
  state    VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  -- How the consent was obtained, because "granted" from a form and "granted" from a bought list are
  -- not the same thing in front of a platform reviewer, and only the first survives a dispute.
  source   VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  proof_text VARCHAR(500) NULL,
  proof_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- The number or address the consent applies to, snapshotted at capture time. If the lead's phone
  -- later changes, a consent recorded against the old number must not silently authorise the new
  -- one, so the value is copied here rather than joined away.
  target_e164 VARCHAR(20) CHARACTER SET ascii COLLATE ascii_bin NULL,
  target_email_lc VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NULL,
  granted_at DATETIME(3) NULL,
  withdrawn_at DATETIME(3) NULL,
  captured_ip VARBINARY(16) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  -- One live consent decision per (entity, channel): the withdrawal updates this row and stamps
  -- withdrawn_at, so the send path reads one row and cannot lose a race between two states.
  UNIQUE KEY uq_consent (org_id, entity_id, channel),
  KEY idx_consent_state (state, updated_at),
  CONSTRAINT fk_consent_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES `{{SCHEMA}}`.`osint_entities` (org_id, id) ON DELETE CASCADE,
  CONSTRAINT chk_consent_state CHECK (state IN ('granted','declined','withdrawn','expired','unknown')),
  CONSTRAINT chk_consent_channel CHECK (channel IN ('whatsapp','email','sms','call')),
  CONSTRAINT chk_consent_source CHECK (
    source IN ('form','checkout','reply_in','qr','import_with_proof','manual_attest','platform_sync')
  ),
  -- A granted consent must be able to say when and from where. An undated grant is the row that
  -- cannot be defended, and 'manual_attest' with no text is exactly that shape.
  CONSTRAINT chk_consent_granted_complete CHECK (
    state <> 'granted'
    OR (granted_at IS NOT NULL AND (CHAR_LENGTH(TRIM(COALESCE(proof_text,''))) > 0 OR proof_hash IS NOT NULL))
  ),
  CONSTRAINT chk_consent_withdrawn_complete CHECK (
    state <> 'withdrawn' OR withdrawn_at IS NOT NULL
  )
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 4. conversations — the thread a rep actually works in. message_log (001) is the send ledger;
-- this is the inbox. Keeping them separate is what lets the ledger stay append-only while a thread
-- carries mutable state (unread, assigned, open/closed) that a rep changes twenty times an hour.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`conversations` (
  id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  channel  VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'whatsapp',
  binding_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  status   VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'open',
  -- Unread count is denormalised on purpose. The SSE feed and the sidebar both ask "is there
  -- something new here" hundreds of times an hour, and a COUNT(*) over message_log per poll is the
  -- slow road to a laggy inbox. Kept correct by two triggers below rather than trusted from the app.
  unread_count INT UNSIGNED NOT NULL DEFAULT 0,
  assigned_to CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  last_inbound_at DATETIME(3) NULL,
  last_outbound_at DATETIME(3) NULL,
  last_activity_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  closed_at DATETIME(3) NULL,
  -- The 24-hour customer-service window. Outside it, only an approved template may be sent, and the
  -- sender must know that before it queues -- otherwise the send fails at the platform and the rep
  -- sees an unexplained error. Stored as an absolute instant so no client computes the window in its
  -- own timezone.
  window_expires_at DATETIME(3) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (org_id, id),
  UNIQUE KEY uq_conversation (org_id, entity_id, channel),
  KEY idx_conversation_inbox (status, last_activity_at),
  KEY idx_conversation_assigned (assigned_to, status, last_activity_at),
  CONSTRAINT fk_conversation_entity FOREIGN KEY (org_id, entity_id)
    REFERENCES `{{SCHEMA}}`.`osint_entities` (org_id, id) ON DELETE CASCADE,
  CONSTRAINT fk_conversation_binding FOREIGN KEY (org_id, binding_id)
    REFERENCES `{{SCHEMA}}`.`wa_bindings` (org_id, id) ON DELETE SET NULL,
  CONSTRAINT chk_conversation_channel CHECK (channel IN ('whatsapp','email','call')),
  CONSTRAINT chk_conversation_status CHECK (status IN ('open','pending_human','bot','closed','archived')),
  CONSTRAINT chk_conversation_closed CHECK (status <> 'closed' OR closed_at IS NOT NULL)
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 5. message_events — delivery receipts and inbound replies, the feed that makes the inbox live.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `{{SCHEMA}}`.`message_events` (
  id       BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  org_id   CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  message_id BIGINT UNSIGNED NULL,
  conversation_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
  -- The platform's own message id. Idempotency for a webhook that fires twice is what keeps one
  -- delivered receipt from rendering three ticks and doubling the counters.
  provider_message_id VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NULL,
  event_type VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  occurred_at DATETIME(3) NOT NULL,
  received_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  -- Statuses arrive out of order (a `read` before the `delivered` webhook is retried), so the row
  -- records what it saw and the conversation keeps the furthest-along state separately.
  sequence SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  detail_json JSON NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_event_once (org_id, provider_message_id, event_type, occurred_at),
  KEY idx_event_conversation (conversation_id, occurred_at),
  KEY idx_event_message (message_id),
  CONSTRAINT chk_event_type CHECK (
    event_type IN ('sent','delivered','read','failed','received','reaction','deleted','opt_out','template_approved')
  ),
  -- Receipts cannot predate their own ingestion. A future occurred_at is a clock or a parsing bug,
  -- and it silently breaks ordering in the thread view, which is the one thing a chat must get right.
  CONSTRAINT chk_event_time CHECK (occurred_at <= DATE_ADD(received_at, INTERVAL 5 MINUTE)),
  CONSTRAINT chk_event_detail_shape CHECK (detail_json IS NULL OR JSON_VALID(detail_json))
) ENGINE=InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8
  DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- ---------------------------------------------------------------------
-- 6. Ledger joins the thread, and the thread learns what was actually sent.
-- ---------------------------------------------------------------------
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS conversation_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER campaign_id;
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS direction VARCHAR(8) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'out' AFTER channel;
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS binding_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER campaign_id;
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS template_name VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER to_preview;
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS body_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER template_name;
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS tapped_by CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER tap_id;
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD COLUMN IF NOT EXISTS tap_body_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL AFTER tapped_by;

ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD CONSTRAINT chk_message_direction CHECK (direction IN ('out','in'));
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD KEY idx_message_conversation (conversation_id, queued_at);

-- A send against a template must record the text that was approved, not merely the template's name:
-- the difference is what a dispute is settled with. Enforced here so the app cannot forget it.
ALTER TABLE `{{SCHEMA}}`.`message_log`
  ADD CONSTRAINT chk_message_template_hash CHECK (
    template_name IS NULL OR body_hash IS NOT NULL
  );

-- ---------------------------------------------------------------------
-- 7. Unread counter maintenance. Two triggers rather than application arithmetic, because the
-- counter is read by a screen the client stares at all day and every writer of a message is a
-- different code path (worker, webhook, bulk sender) that would each have to get it right.
-- ---------------------------------------------------------------------
DROP TRIGGER IF EXISTS `{{SCHEMA}}`.`trg_message_log_inbound_unread`;
-- DELIMITER is a client command, not SQL, and the body below carries its own semicolons: without the
-- switch the mariadb CLI ends the statement at the UPDATE on line 300 and the tenant build dies
-- halfway. Same convention as the trigger blocks in 001-control.sql.
DELIMITER $$
CREATE DEFINER = CURRENT_USER TRIGGER `{{SCHEMA}}`.`trg_message_log_inbound_unread`
AFTER INSERT ON `{{SCHEMA}}`.`message_log`
FOR EACH ROW
BEGIN
  IF NEW.direction = 'in' AND NEW.conversation_id IS NOT NULL THEN
    UPDATE `{{SCHEMA}}`.`conversations`
       SET unread_count = unread_count + 1,
           last_inbound_at = COALESCE(NEW.sent_at, NEW.queued_at),
           last_activity_at = GREATEST(last_activity_at, COALESCE(NEW.sent_at, NEW.queued_at))
     WHERE org_id = NEW.org_id AND id = NEW.conversation_id;
  ELSEIF NEW.direction = 'out' AND NEW.conversation_id IS NOT NULL THEN
    UPDATE `{{SCHEMA}}`.`conversations`
       SET last_outbound_at = COALESCE(NEW.sent_at, NEW.queued_at),
           last_activity_at = GREATEST(last_activity_at, COALESCE(NEW.sent_at, NEW.queued_at))
     WHERE org_id = NEW.org_id AND id = NEW.conversation_id;
  END IF;
END$$
DELIMITER ;

DROP TRIGGER IF EXISTS `{{SCHEMA}}`.`trg_conversation_read_clears_unread`;
DELIMITER $$
CREATE DEFINER = CURRENT_USER TRIGGER `{{SCHEMA}}`.`trg_conversation_read_clears_unread`
BEFORE UPDATE ON `{{SCHEMA}}`.`conversations`
FOR EACH ROW
BEGIN
  -- Any explicit write to the counter wins; a status change to closed clears the badge, because a
  -- closed thread with a red dot is the kind of small wrongness that makes people stop trusting the
  -- number next to it.
  IF NEW.unread_count = OLD.unread_count AND NEW.status = 'closed' AND OLD.status <> 'closed' THEN
    SET NEW.unread_count = 0;
  END IF;
END$$
DELIMITER ;
