-- =============================================================
-- kalki-os tenant seed 002 — Zealer's industry pack, signal playbooks and CRM field set
-- =============================================================
-- Applied to ONE tenant schema ({{SCHEMA}}) by scripts/kalki-provision.mjs after 001/002/003 of
-- db/tenant/. {{ORG_ID}} is the Zealer org id, which the script derives from db/seed/001 ids.
--
-- WHAT THIS SEED IS ALLOWED TO CONTAIN. Configuration only: what a lead looks like in this vertical,
-- which surfaces are worth watching, how often, what the CRM calls each column. It contains no leads,
-- no competitors, no numbers -- CONTRACT §8.6 forbids synthetic tenant data in a production schema,
-- and a seeded "example rival" is indistinguishable from a real one six months later. The client
-- enters their own competitors in the console; that creates footprint_targets rows, and the
-- playbooks above then know what to capture about them.
--
-- Zealer is a marketplace, so the interesting signal is on the SUPPLY side: a practitioner who
-- already takes paid consultations elsewhere, at a price, with reviews. That reframing is the whole
-- reason signal_playbooks is data rather than a constant in the collector -- a D2C client turns these
-- off and turns demand-side kinds on, in the same screen, without us shipping anything.
--
-- Ids are literal and stable: re-running this file converges on the same rows through the unique
-- keys (uq_pack_code, uq_playbook, uq_field_code), so a duplicate id is impossible and an edited
-- label survives. Nothing here is derived from anything a client typed.

-- ---------------------------------------------------------------------
-- 1. the pack
-- ---------------------------------------------------------------------
USE `{{SCHEMA}}`;

INSERT INTO industry_packs
  (id, org_id, code, label, family, icp_json, weights_json, lexicon_json, is_default, enabled, notes)
VALUES
  ('0f000000-0000-4000-8000-000000000e01', '{{ORG_ID}}', 'astro_wellness_marketplace',
   'Astrology, therapy and wellness consultations', 'services_marketplace',
   '{"geography":"IN","unit":"consultant","supply":"practitioner","buyer":"end client",
     "practitioner_types":["astrologer","tarot reader","vastu consultant","numerologist","psychic reader","relationship counsellor","therapist","reiki healer"],
     "languages":["hi","en","ta","te","bn","mr","gu","kn","ml","pa"],
     "qualified_when":["takes paid consultations already","reachable on WhatsApp","active on at least one social surface","rating above 4.0 somewhere"],
     "disqualifiers":["institution or temple body","sells courses only","no published availability","matrimony biodata service"]}',
   '{"consultant_on_other_marketplace":26,"top_rater_unclaimed":20,"price_change":18,
     "service_complaint":16,"payout_complaint":14,"listing_quality_drop":12,
     "competitor_offer_launch":12,"festival_demand_surge":10,"app_review_signal":10,
     "hiring_signal":10,"funding_event":12,"demand_intent":12,"audience_overlap":8}',
   '{"include":["kundli","horoscope","jan patrika","tarot reading","vastu","numerology","lalm kitab",
               "gemology","rake kalp","muhurat","kundli matching","birth chart","astro consultation",
               "jyotish","tantra","remedy","upay","life coach","relationship counsellor","therapy session"],
     "exclude":["course","training institute","payal","job vacancy","matrimony biodata"],
     "demand_events":["makar sankranti","shivratri","navratri","dhanteras","diwali","gudi padwa","akash ekadashi"]}',
   1, 1,
   'Bootstrap pack. Weights are the opening hypothesis; the yield counters on each playbook are what argues with them.')
ON DUPLICATE KEY UPDATE label = label;

-- ---------------------------------------------------------------------
-- 2. playbooks — the switches a client actually operates.
-- Cadence is per-surface rather than uniform on purpose: a listing page changes over days, a price
-- over hours, festival demand seasonally. Polling all thirteen at the floor rate is the fastest way
-- to spend a 2-core box's whole budget on a wall of 429s and come away with nothing.
-- ---------------------------------------------------------------------
INSERT INTO signal_playbooks
  (id, org_id, pack_id, platform, signal_kind, selector_text, params_json, tier_policy,
   enabled, weight, poll_interval_minutes, daily_entity_cap, created_by)
VALUES
 ('0f000000-0000-4000-8000-000000000e11', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'web', 'price_change',
  'Per-minute and per-session rate cards on each watched rival marketplace, diffed per consultant category.',
  '{"watch":["/pricing","/how-it-works","/consultant/{id}"],"diff":"numeric","notify_on":["increase","decrease"]}',
  'prefer_t1', 1, 18, 240, 60, NULL),

 ('0f000000-0000-4000-8000-000000000e12', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'instagram', 'competitor_offer_launch',
  'Reels and posts from rivals announcing first-session-free or discounted consultations.',
  '{"accounts_from":"footprint_targets","window_days":7,"media_kinds":["reel","post"]}',
  'prefer_t1', 1, 12, 240, 120, NULL),

 ('0f000000-0000-4000-8000-000000000e13', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'news', 'funding_event',
  'Funding, acquisition or city expansion by a named rival -- their raise is our timing on their consultants.',
  '{"query":"{name} funding OR acquisition OR series India","lookback_days":120}',
  'prefer_t0', 1, 12, 1440, 25, NULL),

 ('0f000000-0000-4000-8000-000000000e14', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'jobs', 'hiring_signal',
  'Rivals hiring consultants in a city we are thin in: an intent signal about supply, not about them.',
  '{"roles":["astrologer","tarot reader","relationship counsellor","telecaller astro"],"cities":"all"}',
  'prefer_t1', 1, 10, 1440, 40, NULL),

 ('0f000000-0000-4000-8000-000000000e15', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'instagram', 'consultant_on_other_marketplace',
  'Public practitioner profiles carrying a booking CTA and a WhatsApp or phone link above the follower floor.',
  '{"min_followers":800,"requires":["contact_cta"],"hashtag_seeds":["kundlionline","tarotreadingindia","janpatrika","janmkundli"]}',
  'auto', 1, 26, 720, 300, NULL),

 ('0f000000-0000-4000-8000-000000000e16', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'youtube', 'top_rater_unclaimed',
  'Channels publishing readings with strong engagement and no booking link in the description.',
  '{"min_avg_views":5000,"window_days":90,"booking_link_absent":true}',
  'prefer_t0', 1, 20, 720, 200, NULL),

 ('0f000000-0000-4000-8000-000000000e17', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'telegram', 'audience_overlap',
  'Public channels and groups where the same audience already gathers, captured as an outreach surface.',
  '{"min_members":1500,"seeds_from":"footprint_targets","capture":"metadata_only"}',
  'prefer_t0', 1, 8, 1440, 120, NULL),

 ('0f000000-0000-4000-8000-000000000e18', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'search_trends', 'festival_demand_surge',
  'Rising queries against the festival calendar in the pack lexicon -- the calendar consultation volume follows.',
  '{"geo":"IN","events_from":"pack.lexicon.demand_events","lead_days":10}',
  'prefer_t0', 1, 10, 1440, 20, NULL),

 ('0f000000-0000-4000-8000-000000000e19', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'google_reviews', 'service_complaint',
  'One and two-star reviews of a rival naming payout, refund or unresponsive-consultant problems.',
  '{"rating_max":2,"themes":["payout","refund","no response","cancelled session"]}',
  'prefer_t1', 1, 16, 720, 150, NULL),

 ('0f000000-0000-4000-8000-000000000e1a', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'reddit', 'payout_complaint',
  'Threads where practitioners describe a rival marketplace deducting or delaying their earnings.',
  '{"subreddits":["astrology","smallbusiness","India","rawseller"],"query":"marketplace payout consultant deducted"}',
  'prefer_t0', 1, 14, 720, 80, NULL),

 ('0f000000-0000-4000-8000-000000000e1b', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'web', 'listing_quality_drop',
  'A consultant high on a rival ranking whose visible rating or response time just fell off -- reachable, and reachable now.',
  '{"watch_from":"footprint_targets.top_listings","delta":{"rating":-0.4,"response_hours":12}}',
  'auto', 1, 12, 720, 100, NULL),

 ('0f000000-0000-4000-8000-000000000e1c', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'app_store', 'app_review_signal',
  'New low-star reviews on a rival app naming a broken booking or payment flow -- the moment a user switches.',
  '{"stores":["android","ios"],"rating_max":3,"window_days":14}',
  'prefer_t0', 1, 10, 1440, 60, NULL),

 ('0f000000-0000-4000-8000-000000000e1d', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'whatsapp_channel', 'competitor_offer_launch',
  'Public WhatsApp channels where rivals announce offers before any other surface.',
  '{"capture":"announcements_only","window_days":7}',
  'prefer_t1', 0, 8, 240, 60, NULL),

 ('0f000000-0000-4000-8000-000000000e1e', '{{ORG_ID}}', '0f000000-0000-4000-8000-000000000e01', 'x', 'demand_intent',
  'Public posts asking for a specific reading or remedy -- a person already inside the buying moment.',
  '{"query":"need kundli OR who can tell OR kundli banwana","lang":"hi","window_hours":24}',
  'auto', 1, 12, 240, 200, NULL)
ON DUPLICATE KEY UPDATE selector_text = selector_text;

-- ---------------------------------------------------------------------
-- 3. entity_field_defs — what a lead row means in this vertical.
-- `code` is stable because custom_fields keys are written with it; `label` is what the client may
-- rename tomorrow without touching a byte of stored data.
-- ---------------------------------------------------------------------
INSERT INTO entity_field_defs
  (id, org_id, code, label, value_type, options_json, section, required_for_stage, searchable, position, enabled)
VALUES
 ('0f000000-0000-4000-8000-000000000f01', '{{ORG_ID}}', 'practice', 'Practice', 'enum',
  '["Astrology","Tarot","Vastu","Numerology","Relationship counselling","Therapy","Reiki / energy healing","Other"]',
  'profile', 'qualified', 1, 10, 1),
 ('0f000000-0000-4000-8000-000000000f02', '{{ORG_ID}}', 'languages', 'Languages offered', 'multi_enum',
  '["Hindi","English","Tamil","Telugu","Bengali","Marathi","Gujarati","Kannada","Malayalam","Punjabi"]',
  'profile', NULL, 1, 20, 1),
 ('0f000000-0000-4000-8000-000000000f03', '{{ORG_ID}}', 'primary_channel', 'Where they take consultations', 'enum',
  '["Own website","Another marketplace","Instagram DM","WhatsApp only","YouTube","Offline / walk-in","Unknown"]',
  'intel', NULL, 1, 30, 1),
 ('0f000000-0000-4000-8000-000000000f04', '{{ORG_ID}}', 'avg_ticket', 'Average session value', 'currency',
  NULL, 'commercial', NULL, 0, 40, 1),
 ('0f000000-0000-4000-8000-000000000f05', '{{ORG_ID}}', 'sessions_90d', 'Sessions in last 90 days', 'number',
  NULL, 'commercial', NULL, 0, 50, 1),
 ('0f000000-0000-4000-8000-000000000f06', '{{ORG_ID}}', 'rating_elsewhere', 'Rating on another platform', 'number',
  NULL, 'intel', NULL, 0, 60, 1),
 ('0f000000-0000-4000-8000-000000000f07', '{{ORG_ID}}', 'audience_size', 'Audience size', 'number',
  NULL, 'intel', NULL, 0, 70, 1),
 ('0f000000-0000-4000-8000-000000000f08', '{{ORG_ID}}', 'availability', 'Availability', 'enum',
  '["Evenings","Weekends","Daily","Festival windows only","Unconfirmed"]',
  'scheduling', NULL, 0, 80, 1),
 ('0f000000-0000-4000-8000-000000000f09', '{{ORG_ID}}', 'city_tier', 'City tier', 'enum',
  '["Metro","Tier 2","Tier 3","Rural / not stated"]',
  'profile', NULL, 1, 90, 1),
 ('0f000000-0000-4000-8000-000000000f0a', '{{ORG_ID}}', 'next_demand_event', 'Next demand event', 'date',
  NULL, 'timing', NULL, 0, 100, 1),
 ('0f000000-0000-4000-8000-000000000f0b', '{{ORG_ID}}', 'switch_reason', 'Why they would move', 'longtext',
  NULL, 'intel', 'won', 1, 110, 1)
ON DUPLICATE KEY UPDATE label = label;
