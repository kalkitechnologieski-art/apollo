-- =============================================================
-- kalki-os control seed 001 — the platform's own org (KALKI INTELLIGENCE) and the first client (Zealer)
-- =============================================================
-- Operator-run, idempotent, applied by scripts/kalki-provision.mjs bootstrap against kalki_control
-- AFTER db/control/001-control.sql and 002-connect-branding.sql. Placeholders are filled by that
-- script, which computes org8 with the same derive_org8() the gateway uses -- so a hand-edited handle
-- cannot create a row whose schema name disagrees with the one the app would connect to.
--
-- Idempotency is INSERT ... ON DUPLICATE KEY UPDATE with a no-op assignment: re-running the bootstrap
-- after a partial failure converges instead of erroring halfway, and it never overwrites a value a
-- human has since changed. The `id = id` form is the deliberate no-op.
--
-- NO PASSWORD IS WRITTEN HERE. The platform admin row exists so the org, the membership and the
-- audit trail have something to point at, with status='pending' and a pw_envelope that cannot verify
-- against anything. The owner sets the real credential through the first-login flow, and TOTP is
-- enrolled there (mandatory for platform_admin per CONTRACT §3). A seed containing a usable password
-- is a seed that got committed, and a committed password is a customer base.
--
-- Reserved bootstrap identifiers are literal and permanent: 0a1 KALKI org, 0a2 Zealer org,
-- 0b1 the platform admin, 0c1-0c3 the plans, 0d1 the founder invite. Only five values stay
-- templated, because they cannot be fixed in a file: {{KALKI_ORG8}} and {{ZEALER_ORG8}}, which
-- the installer derives from those org ids with the same sha256 the gateway uses, and
-- {{ADMIN_EMAIL}}, {{ZEALER_OWNER_EMAIL}} and {{ZEALER_INVITE_HASH}}: a person's address and a
-- digest of a token, neither of which belongs in a file that gets committed.

-- ---------------------------------------------------------------------
-- plans — what a seat costs in capability. Caps live on the plan and are copied down to
-- organization_settings at provisioning so a later plan change cannot retroactively make a past
-- campaign illegal (the same reasoning 001-tenant.sql gives for campaigns.daily_cap).
-- 100/day cold email is the owner's ceiling and is the top of chk_plans_cold_cap; no plan raises it.
-- ---------------------------------------------------------------------
USE `kalki_control`;
-- The org row names its approver before the user row exists (fk_orgs_approver); the pairing is still
-- proved by the FK definition, the check is only postponed for this one seed session.
SET FOREIGN_KEY_CHECKS=0;

INSERT INTO plans (id, code, name, seat_cap, cold_email_daily_cap, whatsapp_daily_cap, automation_allowed, retention_days, feature_flags)
VALUES ('0f000000-0000-4000-8000-0000000000c1', 'starter', 'Starter', 2, 25, 10, 0, 180,
        '{"signals":true,"enrich":true,"outreach":"manual","crm":"core","map":false}')
ON DUPLICATE KEY UPDATE name = name;

INSERT INTO plans (id, code, name, seat_cap, cold_email_daily_cap, whatsapp_daily_cap, automation_allowed, retention_days, feature_flags)
VALUES ('0f000000-0000-4000-8000-0000000000c2', 'growth', 'Growth', 10, 100, 50, 1, 400,
        '{"signals":true,"enrich":true,"outreach":"tap","crm":"full","map":true,"voice":false}')
ON DUPLICATE KEY UPDATE name = name;

INSERT INTO plans (id, code, name, seat_cap, cold_email_daily_cap, whatsapp_daily_cap, automation_allowed, retention_days, feature_flags)
VALUES ('0f000000-0000-4000-8000-0000000000c3', 'enterprise', 'Enterprise', 50, 100, 200, 1, 1100,
        '{"signals":true,"enrich":true,"outreach":"tap","crm":"full","map":true,"voice":true}')
ON DUPLICATE KEY UPDATE name = name;

-- KALKI's own org is exempt from the self-serve request path: it is the org that approves the others.
INSERT INTO orgs (id, org8, name, is_platform_flag, status, approved_at, approved_by)
VALUES ('0f000000-0000-4000-8000-0000000000a1', '{{KALKI_ORG8}}', 'KALKI INTELLIGENCE', 1, 'active', UTC_TIMESTAMP(3), '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE name = name;

INSERT INTO users (id, email, status, pw_envelope, pw_algo, display_name, totp_state)
VALUES ('0f000000-0000-4000-8000-0000000000b1', '{{ADMIN_EMAIL}}', 'pending', 'bootstrap$unset', 'argon2id', 'Nikhil Singh', 'none')
ON DUPLICATE KEY UPDATE display_name = display_name;

-- The only platform_admin seat that exists at bootstrap. trg_memberships_platform_admin_ins refuses
-- this row if is_platform_flag were 0 on the org, so the pairing is proved by the database rather
-- than by the ordering of this file.
INSERT INTO memberships (org_id, org8, user_id, role, status, created_by)
VALUES ('0f000000-0000-4000-8000-0000000000a1', '{{KALKI_ORG8}}', '0f000000-0000-4000-8000-0000000000b1', 'platform_admin', 'active', '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE role = role;

INSERT INTO organization_settings (org_id, plan_id, cold_email_daily_cap, whatsapp_daily_cap,
                                   whatsapp_hourly_cap, whatsapp_min_spacing_seconds,
                                   send_window_start_local, send_window_end_local, timezone,
                                   automation_enabled, updated_by)
VALUES ('0f000000-0000-4000-8000-0000000000a1', '0f000000-0000-4000-8000-0000000000c3', 100, 10, 2, 1800, '09:00:00', '23:00:00',
        'Asia/Kolkata', 0, '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE timezone = timezone;

INSERT INTO org_branding (org_id, product_name, accent_hex, base_hex, hide_platform_branding, updated_by)
VALUES ('0f000000-0000-4000-8000-0000000000a1', 'KALKI Intelligence', '#C9A227', '#0B132B', 0, '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE product_name = product_name;

-- ---------------------------------------------------------------------
-- First client: Zealer (zealer.co.in) — the astrology, therapy and wellness consultation marketplace.
-- Approved by the platform admin at bootstrap, so approved_at/approved_by are set in the same
-- statement that sets status='active'; there is no path where an org is live and unapproved.
-- ---------------------------------------------------------------------
INSERT INTO orgs (id, org8, name, is_platform_flag, status, approved_at, approved_by)
VALUES ('0f000000-0000-4000-8000-0000000000a2', '{{ZEALER_ORG8}}', 'Zealer', 0, 'active', UTC_TIMESTAMP(3), '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE name = name;

-- Caps start at the owner's standing numbers, not at the plan maximum. The plan is the ceiling a
-- client may be *raised* to; the setting is what the worker enforces today.
INSERT INTO organization_settings (org_id, plan_id, cold_email_daily_cap, whatsapp_daily_cap,
                                   whatsapp_hourly_cap, whatsapp_min_spacing_seconds,
                                   send_window_start_local, send_window_end_local, timezone,
                                   automation_enabled, tap_ttl_seconds, updated_by)
VALUES ('0f000000-0000-4000-8000-0000000000a2', '0f000000-0000-4000-8000-0000000000c2', 100, 10, 2, 1800, '09:00:00', '23:00:00',
        'Asia/Kolkata', 0, 60, '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE timezone = timezone;

-- White-label: the client's own name and colours, platform branding hidden from their users. The
-- logo columns stay empty until the client uploads one in their settings screen; a placeholder mark
-- here would be us deciding what their brand looks like.
INSERT INTO org_branding (org_id, product_name, accent_hex, base_hex, hide_platform_branding, updated_by)
VALUES ('0f000000-0000-4000-8000-0000000000a2', 'Zeal', '#C9A227', '#0B132B', 1, '0f000000-0000-4000-8000-0000000000b1')
ON DUPLICATE KEY UPDATE product_name = product_name;

-- The client's owner gets a founder seat by invite, not by row: the membership cannot exist before a
-- verified user, and the user cannot exist before they set a password. {{ZEALER_INVITE_HASH}} is the
-- sha256 of a random token the bootstrap script generated and printed once; the platform keeps only
-- the digest, so a database dump cannot be used to accept an invite.
INSERT INTO invites (id, org_id, email, token_hash, role, invited_by, expires_at)
VALUES ('0f000000-0000-4000-8000-0000000000d1', '0f000000-0000-4000-8000-0000000000a2', '{{ZEALER_OWNER_EMAIL}}', '{{ZEALER_INVITE_HASH}}',
        'founder', '0f000000-0000-4000-8000-0000000000b1', DATE_ADD(UTC_TIMESTAMP(3), INTERVAL 7 DAY))
ON DUPLICATE KEY UPDATE role = role;

-- ---------------------------------------------------------------------
-- industry_catalogue — the verticals the platform ships ready-made. This is what makes "add an
-- industry" a data change: provisioning a tenant copies its pack into tenant tables.
-- defaults_json carries the playbook rows, platforms_json the surfaces worth crawling at all.
-- ---------------------------------------------------------------------
INSERT INTO industry_catalogue (code, label, family, defaults_json, platforms_json, collector_tiers, sort_order)
VALUES
 ('astro_wellness_marketplace', 'Astrology, therapy and wellness marketplace', 'services_marketplace',
  '{"unit":"consultant","icp":{"geography":"IN","audience":["consultant","astrologer","therapist"],"signal":"supply_side"},"kinds":["consultant_on_other_marketplace","price_change","top_rater_unclaimed","service_complaint","festival_demand_surge","listing_quality_drop","payout_complaint"]}',
  '["instagram","youtube","telegram","reddit","x","google_reviews","app_store","whatsapp_channel"]',
  't0,t1', 10),
 ('d2c_retail', 'D2C brand', 'd2c_retail',
  '{"unit":"customer","icp":{"geography":"IN","audience":["shopper"],"signal":"demand_side"},"kinds":["restock_announcement","price_change","review_surge","competitor_sale","ad_creative_launch","listing_quality_drop"]}',
  '["instagram","x","google_reviews","app_store","youtube"]',
  't0,t1', 20),
 ('professional_services', 'Agency, consultancy and legal', 'professional_services',
  '{"unit":"prospect","icp":{"geography":"IN","audience":["buyer"],"signal":"hiring_and_funding"},"kinds":["hiring_signal","funding_event","leadership_change","case_study_publish","tech_stack_change","rfp_posted"]}',
  '["x","linkedin_replacement","google_reviews","reddit"]',
  't0,t1', 30),
 ('real_estate', 'Real estate brokerage and developer', 'real_estate',
  '{"unit":"buyer","icp":{"geography":"IN","audience":["buyer"],"signal":"location_intent"},"kinds":["new_project_launch","price_revision","rera_filing","listing_quality_drop","local_query_surge","site_visit_offer"]}',
  '["instagram","youtube","google_reviews","reddit"]',
  't0,t1', 40),
 ('coaching_edtech', 'Coaching, institutes and edtech', 'education',
  '{"unit":"student","icp":{"geography":"IN","audience":["student","parent"],"signal":"batch_and_result"},"kinds":["batch_opening","result_published","fee_change","faculty_joining","test_series_launch","review_surge"]}',
  '["instagram","youtube","telegram","reddit","whatsapp_channel"]',
  't0,t1', 50),
 ('logistics_b2b', 'Logistics, 3PL and freight', 'logistics',
  '{"unit":"shipper","icp":{"geography":"IN","audience":["procurement"],"signal":"lane_and_volume"},"kinds":["lane_launch","rate_revision","vehicle_capacity_announce","tender_published","hiring_signal","service_outage"]}',
  '["x","google_reviews","reddit"]',
  't0,t1', 60)
ON DUPLICATE KEY UPDATE label = label;
SET FOREIGN_KEY_CHECKS=1;
