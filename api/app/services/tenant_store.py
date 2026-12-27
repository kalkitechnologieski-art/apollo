"""Tenant repository. Runs on a connection whose MySQL *user* is `kt_<org8>`.

Every statement still carries `org_id = %s` where the table's leading PK column is org_id: the
predicate is belt-and-braces for a self-describing dump, never the actual boundary. The boundary
is the grant — a missed predicate here fails with ER_TABLEACCESS_DENIED from the other side.

Two conventions the DDL imposes and this file obeys everywhere:

* **One table per statement.** `scripts/verify-schema-drift.py` checks a multi-column select list
  against the first table's columns and knows only that table's alias, so a join's second table is
  unreadable to it. Reads that need a second table (provenance tier, org slug) are two statements
  merged here, in Python, where a wrong key is a visible mistake.
* **`DATETIME(3)`, never an epoch int.** Binds are datetimes from `core/db.py::utcnow()` or the
  column's own `CURRENT_TIMESTAMP(3)` default; rows leave this file with epoch *seconds* in the
  time keys, because that is the JSON shape `schemas/` validates. Where the DDL names a column
  differently from the wire (`signal_kind` vs `kind`, `occurred_at` vs `detected_at`, `notes` vs
  `watch_reason`), the rename happens here, in one `_row_*` function per table, and the docstrings
  in `services/ports.py` record it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Sequence

from app.core.db import Db, epoch_to_dt, to_epoch, utcnow
from app.core.db import to_epoch
from app.core.errors import ApiError, ErrorCode
from app.services.contactable_map_gate import sql_contactable_clause

# `suppression_reason` is read here because it is the only thing that explains a blacklisted row:
# `messaging_store.assess` refuses a send on the strength of this column, so a console that could not
# read it would show a lead that refuses to send for a reason nobody can see.
ENTITY_COLUMNS = ("id, name, entity_role, consumer_score, enrichment_stage, crm_stage, espo_lead_id, phone, "
                  "email, company, pin_code, lat, lng, notes, suppression_reason, updated_at")

SELECT_SEARCH = f"SELECT {ENTITY_COLUMNS} FROM osint_entities WHERE org_id = %s"
COUNT_SEARCH = "SELECT COUNT(*) FROM osint_entities WHERE org_id = %s"
SELECT_GET = f"SELECT {ENTITY_COLUMNS} FROM osint_entities WHERE org_id = %s AND id = %s"
# Tier and confidence are provenance facts, never entity facts — that is the whole point of
# `osint_provenance`. Newest row wins, and `retrieved_at` is the column that records when the
# upstream value was actually fetched (`created_at` is when we wrote it).
SELECT_PROVENANCE = "SELECT source_tier, confidence, source_url FROM osint_provenance WHERE org_id = %s " \
                    "AND entity_id = %s ORDER BY retrieved_at DESC"
SELECT_IDENTIFIERS = "SELECT id_type, platform, id_value, verified, last_seen_at FROM osint_identifiers " \
                     "WHERE org_id = %s AND entity_id = %s"

SIGNAL_SELECT = "SELECT id, platform, entity_id, source_url, signal_kind, headline, body, occurred_at, " \
                "collected_at, rule_id FROM osint_signals WHERE org_id = %s"
# The feed's window is on occurred_at (when the outside world said it), matching list_signals'
# ordering; `collected_at` is when we wrote it and would reorder a backfilled poll.
SIGNAL_RECENT = SIGNAL_SELECT + " AND occurred_at >= %s ORDER BY occurred_at DESC, id DESC LIMIT %s"
# `uq_signal_origin (platform, entity_id, source_url(191))` is the idempotency key a collector
# re-polling depends on, and `chk_signal_occurred` requires occurred_at <= collected_at, so the
# refresh keeps the original first sighting and never moves it forward past the collection time.
MAP_SIGNALS_BASE = (
    "SELECT s.id, s.entity_id, s.platform, s.signal_kind, s.signal_type, s.source_url, s.headline, s.body, "
    "s.occurred_at, s.collected_at, s.rating_stars, s.job_title, s.salary_band, "
    "e.name, e.entity_role, e.consumer_score, e.crm_stage, e.espo_lead_id, e.phone, e.phone_e164, "
    "e.whatsapp_e164, e.email, e.company, e.pin_code, e.city, e.state, e.lat, e.lng, "
    "e.custom_fields, e.enrichment_stage "
    "FROM osint_signals s JOIN osint_entities e ON e.org_id = s.org_id AND e.id = s.entity_id "
    "WHERE s.org_id = %s AND s.collected_at >= %s AND e.entity_role = 'consumer' "
    "AND e.lat IS NOT NULL AND e.lng IS NOT NULL "
    "AND {contact_guard} "
    "AND (%s IS NULL OR s.platform = %s) AND (%s IS NULL OR s.signal_type = %s) "
    "AND (%s IS NULL OR e.consumer_score >= %s) AND (%s IS NULL OR e.pin_code = %s) "
    "ORDER BY "
    "(CASE WHEN s.signal_kind IN ('youtube_comment', 'reddit_ask', 'telegram_demand', 'ats_hiring', "
    "'gbp_pain_review', 'osm_construction', 'rera_project', 'company_launch', 'buyer_intent_rss', 'enriched_consumer') "
    "THEN 0 WHEN s.signal_kind = 'gbp_listing' THEN 2 ELSE 1 END), "
    "(CASE WHEN e.email IS NOT NULL AND e.email LIKE '%%_@_%%.__%%' "
    "AND COALESCE(e.whatsapp_e164, e.phone_e164) IS NOT NULL THEN 0 ELSE 1 END), "
    "e.consumer_score DESC, s.collected_at DESC LIMIT %s"
)
MAP_SIGNALS = MAP_SIGNALS_BASE.format(contact_guard=sql_contactable_clause(strict_both=False, alias="e"))
MAP_SIGNALS_STRICT = MAP_SIGNALS_BASE.format(contact_guard=sql_contactable_clause(strict_both=True, alias="e"))
SIGNAL_INSERT = "INSERT INTO osint_signals (id, org_id, entity_id, platform, signal_kind, source_url, headline, " \
                "body, occurred_at, collected_at, rule_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) " \
                "ON DUPLICATE KEY UPDATE headline = VALUES(headline), body = VALUES(body), " \
                "signal_kind = VALUES(signal_kind), rule_id = VALUES(rule_id)"
SIGNAL_DELETE = "DELETE FROM osint_signals WHERE org_id = %s AND id = %s"

# `competitor_watchlist` has no watch_reason: `notes` is the free-text column the DDL gives it, and
# `watch_kind` is the NOT NULL discriminator the wire's `domain`/`handle` imply.
COMPETITOR_SELECT = "SELECT id, name, domain, handle, watch_kind, notes, active, last_seen_at, created_at " \
                    "FROM competitor_watchlist WHERE org_id = %s ORDER BY created_at DESC"
COMPETITOR_INSERT = "INSERT INTO competitor_watchlist (id, org_id, name, domain, platform, handle, watch_kind, " \
                    "notes, active) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) " \
                    "ON DUPLICATE KEY UPDATE notes = VALUES(notes), active = VALUES(active)"
COMPETITOR_DELETE = "DELETE FROM competitor_watchlist WHERE org_id = %s AND id = %s"

# One table holds lists, views and suppressions (`chk_segment_kind`), the predicate lives in
# `criteria` as JSON (`chk_segment_criteria_shape` demands JSON_VALID), and the size the wire calls
# `size` is `member_count`. A sub-kind the DDL has no column for (`segment` vs `campaign`,
# `table` vs `map` vs `board`) rides inside `criteria`, so the round trip is lossless without
# inventing a column.
LIST_SELECT = "SELECT id, kind, name, description, criteria, member_count, enforce, created_at " \
              "FROM lists_views_suppression WHERE org_id = %s AND kind IN ('list','suppression') " \
              "ORDER BY created_at DESC"
VIEW_SELECT = "SELECT id, kind, name, description, criteria, member_count, shared, created_at " \
              "FROM lists_views_suppression WHERE org_id = %s AND kind = 'view' ORDER BY created_at DESC"
ROW_INSERT = "INSERT INTO lists_views_suppression (id, org_id, kind, name, description, criteria, member_count, " \
             "owner_user_id, shared, enforce) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) " \
             "ON DUPLICATE KEY UPDATE criteria = VALUES(criteria), description = VALUES(description)"

SESSION_SELECT = "SELECT id, platform, account_label, status, proxy_sticky_hash, sticky_until, last_ok_at, " \
                 "last_error, fail_count, novnc_running, updated_at FROM browser_sessions WHERE org_id = %s " \
                 "ORDER BY last_ok_at DESC"
SESSION_GET = "SELECT id, platform, account_label, status, proxy_iv, proxy_blob, proxy_tag, proxy_version, " \
              "sticky_until, last_ok_at, last_error, fail_count, novnc_running, updated_at FROM browser_sessions " \
              "WHERE org_id = %s AND id = %s"
# `status` is the column (`chk_browser_session_status`), and moving out of a live state clears
# `novnc_running` so a paused profile is never reported as having a viewer attached.
SESSION_SET_STATE = "UPDATE browser_sessions SET status = %s, novnc_running = 0, last_ok_at = %s " \
                    "WHERE org_id = %s AND id = %s"

# A staged tap keeps `body_sha256` and nothing else: the body lives in Redis under the capability
# digest with a 60 s TTL (db/redis-keyspace.md §7), so a stolen dump cannot be replayed and the
# replay guard `uq_tap_replay (org_id, body_sha256, operation)` still has its input. `lane` has no
# column — `operation` is the closest thing ("what will happen"), and the wire's lane is derived
# from it. Statuses are the DDL's: staged -> approved -> consumed|expired|rejected.
TAP_INSERT = "INSERT INTO taps (id, org_id, operation, method, path, body_sha256, capability_hash, staged_at, " \
             "expires_at, status, recipient_preview, entity_id, campaign_id) " \
             "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'staged', %s, %s, %s)"
TAP_COLUMNS = "id, operation, method, path, body_sha256, capability_hash, staged_at, expires_at, consumed_at, " \
              "rejected_at, approved_by, status, recipient_preview, entity_id, campaign_id, result_ref, " \
              "reject_reason"
TAP_GET = f"SELECT {TAP_COLUMNS} FROM taps WHERE org_id = %s AND id = %s"
TAP_LIST = f"SELECT {TAP_COLUMNS} FROM taps WHERE org_id = %s AND (%s IS NULL OR status = %s) " \
           "ORDER BY staged_at DESC LIMIT %s"
TAP_SET = "UPDATE taps SET status = %s, approved_by = %s, capability_hash = %s, expires_at = %s, " \
          "rejected_at = %s, reject_reason = %s WHERE org_id = %s AND id = %s AND status = %s"
# The claim *is* the lock: one UPDATE that only fires while the row is still approved. There is no
# `claim_token` column, and none is needed — the status transition is the single-use guarantee.
TAP_CLAIM = "UPDATE taps SET status = 'consumed', consumed_at = %s WHERE org_id = %s AND id = %s " \
            "AND status = 'approved' AND consumed_at IS NULL"
TAP_ENTITY = "UPDATE osint_entities SET enrichment_stage = %s, last_enriched_at = %s WHERE org_id = %s AND id = %s"

# `daily_counters` is (org_id, counter_date, channel): the IST day is computed in the app (the
# column is a plain DATE and the DDL header says why) and `lane` is `channel`. `cap` is NOT NULL
# because the row is the cap as well as the counter.
COUNTER_SELECT = "SELECT channel, sent, failed, cap, last_at FROM daily_counters WHERE org_id = %s " \
                 "AND counter_date = %s"
COUNTER_UPSERT = "INSERT INTO daily_counters (org_id, counter_date, channel, sent, failed, cap, last_at) " \
                 "VALUES (%s, %s, %s, %s, 0, %s, %s) ON DUPLICATE KEY UPDATE sent = sent + VALUES(sent), " \
                 "cap = VALUES(cap), last_at = VALUES(last_at)"

# The console's daily funnel, one table per statement (the drift gate reconciles a select list
# against exactly one relation). Every stored timestamp is naive UTC, so an IST day is the
# timestamp shifted by 330 minutes before DATE(); `daily_counters.counter_date` is already an IST
# date and must not be shifted a second time. `expires_at` is the approval clock for an approved
# tap: the capability is minted with a 60 s life, so the row's expiry is its approval time plus
# one minute. `verified` reads `osint_identifiers.verified`; that table has no verified_at, so the
# identifier's first sighting is the only timestamp an honest daily count can use.


DEMAND_FUNNEL = "SELECT 'captured' AS k, COUNT(*) AS n FROM osint_signals WHERE org_id = %s AND collected_at >= %s " \
                "UNION ALL SELECT 'geocoded', COUNT(*) FROM osint_signals WHERE org_id = %s AND collected_at >= %s AND lat IS NOT NULL " \
                "UNION ALL SELECT 'enriched', COUNT(*) FROM osint_entities WHERE org_id = %s AND first_seen_at >= %s AND last_enriched_at IS NOT NULL " \
                "UNION ALL SELECT 'contactable', COUNT(*) FROM osint_entities WHERE org_id = %s AND first_seen_at >= %s AND (COALESCE(email,'') <> '' OR COALESCE(phone_e164,'') <> '' OR COALESCE(whatsapp_e164,'') <> '') " \
                "UNION ALL SELECT 'hot', COUNT(*) FROM osint_entities WHERE org_id = %s AND first_seen_at >= %s AND consumer_score >= 70"
DEMAND_VELOCITY = "SELECT SUM(collected_at >= %s) AS recent_n, SUM(collected_at >= %s AND collected_at < %s) AS prior_n " \
                  "FROM osint_signals WHERE org_id = %s AND collected_at >= %s"


STATUS_FACTS = "SELECT 'leads_today' AS k, COUNT(*) AS n FROM osint_entities WHERE org_id = %s AND DATE(first_seen_at + INTERVAL 330 MINUTE) = DATE(NOW() + INTERVAL 330 MINUTE) " \
                "UNION ALL SELECT 'enriched_today', COUNT(*) FROM osint_entities WHERE org_id = %s AND last_enriched_at IS NOT NULL AND DATE(last_enriched_at + INTERVAL 330 MINUTE) = DATE(NOW() + INTERVAL 330 MINUTE) " \
                "UNION ALL SELECT 'verified_contacts', COUNT(DISTINCT entity_id) FROM osint_identifiers WHERE org_id = %s AND verified = 1 " \
                "UNION ALL SELECT 'hot_leads', COUNT(*) FROM osint_entities WHERE org_id = %s AND consumer_score >= 70 " \
                "UNION ALL SELECT 'pending_taps', COUNT(*) FROM taps WHERE org_id = %s AND status = 'staged' " \
                "UNION ALL SELECT 'jobs_running', COUNT(*) FROM enrichment_jobs WHERE org_id = %s AND status = 'running' " \
                "UNION ALL SELECT 'jobs_queued', COUNT(*) FROM enrichment_jobs WHERE org_id = %s AND status = 'queued' " \
                "UNION ALL SELECT 'jobs_failed_24h', COUNT(*) FROM enrichment_jobs WHERE org_id = %s AND status = 'failed' AND created_at >= NOW() - INTERVAL 24 HOUR " \
                "UNION ALL SELECT 'dual_channel', COUNT(*) FROM osint_entities WHERE org_id = %s AND COALESCE(email,'') <> '' AND COALESCE(whatsapp_e164,'') <> ''"
STATUS_TOP_CITY = "SELECT e.city AS k, COUNT(*) AS n FROM osint_signals s JOIN osint_entities e ON e.id = s.entity_id " \
                  "WHERE s.org_id = %s AND e.city IS NOT NULL AND e.city <> '' GROUP BY e.city ORDER BY n DESC LIMIT 1"
NOTIF_INSERT = "INSERT INTO notifications (id, org_id, kind, title_hi, body_hi, prime, dedupe_key) VALUES (%s, %s, %s, %s, %s, %s, %s)"
NOTIF_RECENT_DEDUPE = "SELECT id, title_hi, body_hi, prime FROM notifications WHERE org_id = %s AND dedupe_key = %s AND created_at >= NOW() - INTERVAL 5 MINUTE ORDER BY created_at DESC LIMIT 1"
NOTIF_LIST = "SELECT id, kind, title_hi, body_hi, prime, read_at, created_at FROM notifications " \
             "WHERE org_id = %s ORDER BY created_at DESC LIMIT %s"
NOTIF_UNREAD = "SELECT COUNT(*) AS n FROM notifications WHERE org_id = %s AND read_at IS NULL"
NOTIF_MARK_ALL = "UPDATE notifications SET read_at = NOW(3) WHERE org_id = %s AND read_at IS NULL"
MAP_AGGREGATE_CITIES = "SELECT e.city AS k, e.state AS s, AVG(e.lat) AS la, AVG(e.lng) AS ln, COUNT(*) AS n, MAX(s.collected_at) AS latest " \
                       "FROM osint_signals s JOIN osint_entities e ON e.id = s.entity_id " \
                       "WHERE s.org_id = %s AND s.collected_at >= %s AND e.city IS NOT NULL AND e.city <> '' AND e.lat IS NOT NULL " \
                       "GROUP BY e.city, e.state ORDER BY n DESC LIMIT 100"
MAP_AGGREGATE_KINDS = "SELECT e.city AS k, s.signal_kind AS kk, COUNT(*) AS n FROM osint_signals s JOIN osint_entities e ON e.id = s.entity_id " \
                      "WHERE s.org_id = %s AND s.collected_at >= %s AND e.city IS NOT NULL AND e.city <> '' " \
                      "GROUP BY e.city, s.signal_kind ORDER BY n DESC LIMIT 500"
DEMAND_TOTALS = "SELECT 'signals_n' AS k, COUNT(*) AS n FROM osint_signals WHERE org_id = %s AND collected_at >= %s " \
                "UNION ALL SELECT 'entities_n', COUNT(*) FROM osint_entities WHERE org_id = %s AND first_seen_at >= %s"
DEMAND_BY_KIND = "SELECT signal_kind AS k, COUNT(*) AS n FROM osint_signals WHERE org_id = %s AND collected_at >= %s " \
                 "GROUP BY signal_kind ORDER BY n DESC LIMIT 15"
DEMAND_BY_PLATFORM = "SELECT platform AS k, COUNT(*) AS n FROM osint_signals WHERE org_id = %s AND collected_at >= %s " \
                     "GROUP BY platform ORDER BY n DESC LIMIT 12"
DEMAND_BY_CITY = "SELECT e.city AS k, COUNT(*) AS n FROM osint_signals s JOIN osint_entities e ON e.id = s.entity_id " \
                 "WHERE s.org_id = %s AND s.collected_at >= %s AND e.city IS NOT NULL AND e.city <> '' " \
                 "GROUP BY e.city ORDER BY n DESC LIMIT 12"
DEMAND_BY_CITY_PREV = "SELECT e.city AS k, COUNT(*) AS n FROM osint_signals s JOIN osint_entities e ON e.id = s.entity_id " \
                      "WHERE s.org_id = %s AND s.collected_at >= %s AND s.collected_at < %s AND e.city IS NOT NULL AND e.city <> '' " \
                      "GROUP BY e.city ORDER BY n DESC LIMIT 12"
DEMAND_INTENT = "SELECT SUM(CASE WHEN CONCAT_WS(' ', s.headline, s.body) REGEXP '(?i)looking for|need|require|want to buy|booking|price|cost|quote|whatsapp|call me' THEN 1 ELSE 0 END) AS explicit_buy, " \
                "SUM(CASE WHEN CONCAT_WS(' ', s.headline, s.body) REGEXP '(?i)recommend|suggest|best|good|top|review' THEN 1 ELSE 0 END) AS advise_seek, " \
                "SUM(CASE WHEN CONCAT_WS(' ', s.headline, s.body) REGEXP '(?i)problem|issue|delay|complaint|worst|help' THEN 1 ELSE 0 END) AS pain, " \
                "SUM(CASE WHEN CONCAT_WS(' ', s.headline, s.body) REGEXP '(?i)looking for|need|require|want to buy|booking|price|cost|quote|whatsapp|call me|recommend|suggest|best|good|top|review|problem|issue|delay|complaint|worst|help' THEN 1 ELSE 0 END) AS union_n, " \
                "COUNT(*) AS total FROM osint_signals s WHERE s.org_id = %s AND s.collected_at >= %s"
DEMAND_PREV_SIGNALS = "SELECT COUNT(*) AS n FROM osint_signals WHERE org_id = %s AND collected_at >= %s AND collected_at < %s"
DEMAND_CONTACTABILITY = "SELECT COUNT(*) AS total, SUM(email IS NOT NULL AND email <> '') AS email_n, " \
                        "SUM(phone_e164 IS NOT NULL AND phone_e164 <> '') AS phone_n, " \
                        "SUM(whatsapp_e164 IS NOT NULL AND whatsapp_e164 <> '') AS whatsapp_n, " \
                        "SUM(email IS NOT NULL AND email <> '' AND whatsapp_e164 IS NOT NULL AND whatsapp_e164 <> '') AS dual_n " \
                        "FROM osint_entities WHERE org_id = %s"
DEMAND_QUALITY = "SELECT 'signals_total' AS k, COUNT(*) AS n FROM osint_signals WHERE org_id = %s " \
                 "UNION ALL SELECT 'signals_geo', COUNT(*) FROM osint_signals WHERE org_id = %s AND lat IS NOT NULL " \
                 "UNION ALL SELECT 'entities_enriched', COUNT(*) FROM osint_entities WHERE org_id = %s AND last_enriched_at IS NOT NULL " \
                 "UNION ALL SELECT 'entities_hot', COUNT(*) FROM osint_entities WHERE org_id = %s AND consumer_score >= 70"


ACTIVITY_LEADS = "SELECT DATE(first_seen_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM osint_entities " \
                 "WHERE org_id = %s AND first_seen_at >= %s GROUP BY d"
ACTIVITY_HOT = "SELECT DATE(first_seen_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM osint_entities " \
               "WHERE org_id = %s AND first_seen_at >= %s AND entity_role = 'consumer' " \
               "AND consumer_score >= 70 GROUP BY d"
ACTIVITY_ENRICHED = "SELECT DATE(finished_at + INTERVAL 330 MINUTE) AS d, COUNT(DISTINCT entity_id) AS n " \
                    "FROM enrichment_jobs WHERE org_id = %s AND finished_at >= %s AND status = 'done' GROUP BY d"
ACTIVITY_ENRICHED_ENTITIES = "SELECT DATE(last_enriched_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM osint_entities " \
                    "WHERE org_id = %s AND last_enriched_at >= %s GROUP BY d"
ACTIVITY_VERIFIED = "SELECT DATE(first_seen_at + INTERVAL 330 MINUTE) AS d, COUNT(DISTINCT entity_id) AS n " \
                    "FROM osint_identifiers WHERE org_id = %s AND first_seen_at >= %s AND verified = 1 GROUP BY d"
ACTIVITY_TAPS_STAGED = "SELECT DATE(staged_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM taps " \
                       "WHERE org_id = %s AND staged_at >= %s GROUP BY d"
ACTIVITY_TAPS_APPROVED = "SELECT DATE(expires_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM taps " \
                        "WHERE org_id = %s AND expires_at >= %s AND approved_by IS NOT NULL GROUP BY d"
ACTIVITY_SENT = "SELECT counter_date AS d, SUM(sent) AS n FROM daily_counters " \
                "WHERE org_id = %s AND counter_date >= %s GROUP BY counter_date"
ACTIVITY_CRM = "SELECT DATE(synced_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM crm_mirror " \
               "WHERE org_id = %s AND synced_at >= %s GROUP BY d"
ACTIVITY_REPLIES = "SELECT DATE(occurred_at + INTERVAL 330 MINUTE) AS d, COUNT(*) AS n FROM message_events " \
                   "WHERE org_id = %s AND occurred_at >= %s AND event_type = 'received' GROUP BY d"
APPROVALS_PENDING = "SELECT COUNT(*) AS n FROM taps WHERE org_id = %s AND status = 'staged'"

# `enrichment_jobs` has no `detail` and no `updated_at`; `result_ref` is the JSON the worker leaves
# behind and `finished_at` is the terminal timestamp the CHECKs require alongside a terminal status.
JOB_SELECT = "SELECT id, entity_id, job_kind, status, ram_peak_mb, attempt, max_attempts, started_at, finished_at, " \
             "error_code, error_text, result_ref, created_at FROM enrichment_jobs WHERE org_id = %s AND id = %s"
# Keyset, never OFFSET: a worker finishing a job between two pages would shift every later row and
# the console would show one job twice and skip another. `(created_at, id)` is the total order and
# the cursor carries both, so a page boundary is a row, not an index.
JOB_LIST = "SELECT id, entity_id, status, ram_peak_mb, hop, started_at, finished_at, error_text, created_at " \
           "FROM enrichment_jobs WHERE org_id = %s AND (%s IS NULL OR (created_at, id) < (%s, %s)) " \
           "ORDER BY created_at DESC, id DESC LIMIT %s"
MIRROR_INSERT = "INSERT INTO crm_mirror (id, org_id, entity_type, external_id, entity_id, content_hash, payload, " \
                "direction, synced_at, stale, conflict) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
ENTITY_UPDATE = "UPDATE osint_entities SET {sets} WHERE org_id = %s AND id = %s"
# `source_tier`/`confidence` are NOT entity columns (see `osint_provenance`), which is why the CRM
# upsert writes the entity here and its provenance in the same call.
ENTITY_INSERT = "INSERT INTO osint_entities (id, org_id, name, entity_role, consumer_score, enrichment_stage, " \
                "crm_stage, espo_lead_id, phone, email, company, pin_code, lat, lng, notes, source_platform, " \
                "dedupe_hash, first_seen_at, last_seen_at, last_enriched_at) " \
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
ENTITY_STAGE = "INSERT INTO osint_entities (id, org_id, name, entity_role, phone, email, company, pin_code, notes, " \
               "source_platform, dedupe_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) " \
               "ON DUPLICATE KEY UPDATE last_seen_at = CURRENT_TIMESTAMP(3)"
ENTITY_DUPLICATE = "SELECT id FROM osint_entities WHERE org_id = %s AND (phone = %s OR (email IS NOT NULL AND " \
                   "email = %s))"
# No `AS` in the list: the gate reads an alias as a column of the table, and the map to the wire
# keys happens in `pin_counts` where it can be tested.
PIN_COUNTS = "SELECT pin_code, COUNT(*) FROM osint_entities WHERE org_id = %s AND pin_code IS NOT NULL " \
             "AND entity_role = 'consumer' GROUP BY pin_code ORDER BY 2 DESC"
MARK_COMPETITOR = "UPDATE osint_entities SET entity_role = 'competitor', updated_at = %s WHERE org_id = %s " \
                  "AND id = %s AND entity_role <> 'suppressed'"
# `field_name`/`retrieved_at`/`collector` are NOT NULL: an unattributed provenance row is the
# absence of a source, and the DDL refuses it for exactly that reason.
PROVENANCE_INSERT = "INSERT INTO osint_provenance (id, org_id, entity_id, signal_id, field_name, value_hash, " \
                    "source_tier, source_url, source_label, retrieved_at, collector, confidence) " \
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"

# --------------------------------------------------------------------------------------
# industry layer (db/tenant/002-signals-industry.sql)
#
# The chain this table group describes is one-directional: pack -> playbook -> rule -> signal. An
# operator edits the first two here; the worker reads the third. Nothing below writes a signal row,
# and nothing below needs to: an edit to a playbook changes what will be collected, never what was.
# --------------------------------------------------------------------------------------

PACK_COLUMNS = ("id, code, label, family, icp_json, weights_json, lexicon_json, is_default, enabled, notes, "
                "created_at, updated_at")
PACK_SELECT = f"SELECT {PACK_COLUMNS} FROM industry_packs WHERE org_id = %s"
PACK_GET_BY_ID = f"{PACK_SELECT} AND id = %s"
# `uq_pack_code (org_id, code)` is what a `PATCH /org/packs` addresses: the code is the key the
# console uses, the id is the key the schema uses, and both are org-scoped by the same predicate.
PACK_GET_BY_CODE = f"{PACK_SELECT} AND code = %s"
PACK_INSERT = "INSERT INTO industry_packs (id, org_id, code, label, family, icp_json, weights_json, " \
              "lexicon_json, is_default, enabled, notes) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
PACK_UPDATE = "UPDATE industry_packs SET {sets} WHERE org_id = %s AND id = %s"

PLAYBOOK_COLUMNS = ("id, pack_id, platform, signal_kind, selector_text, params_json, tier_policy, enabled, rule_id, "
                    "weight, poll_interval_minutes, daily_entity_cap, yield_7d, last_yield_at, review_state, "
                    "created_at, updated_at")
PLAYBOOK_SELECT = f"SELECT {PLAYBOOK_COLUMNS} FROM signal_playbooks WHERE org_id = %s"
PLAYBOOK_GET = f"{PLAYBOOK_SELECT} AND id = %s"
PLAYBOOK_INSERT = "INSERT INTO signal_playbooks (id, org_id, pack_id, platform, signal_kind, selector_text, " \
                  "params_json, tier_policy, enabled, weight, poll_interval_minutes, daily_entity_cap, " \
                  "review_state, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
PLAYBOOK_UPDATE = "UPDATE signal_playbooks SET {sets} WHERE org_id = %s AND id = %s"
# The pairing is the proof the reconcile ran, so it is its own statement: it must be written the
# moment the rule exists, and never as a side effect of an operator's edit to the switch itself.
PLAYBOOK_SET_RULE = "UPDATE signal_playbooks SET rule_id = %s WHERE org_id = %s AND id = %s"

FIELD_COLUMNS = ("id, code, label, value_type, options_json, section, required_for_stage, searchable, position, "
                 "enabled, created_at, updated_at")
FIELD_SELECT = f"SELECT {FIELD_COLUMNS} FROM entity_field_defs WHERE org_id = %s"
FIELD_GET_BY_CODE = f"{FIELD_SELECT} AND code = %s"
FIELD_GET_BY_ID = f"{FIELD_SELECT} AND id = %s"
FIELD_INSERT = "INSERT INTO entity_field_defs (id, org_id, code, label, value_type, options_json, section, " \
               "required_for_stage, searchable, position, enabled) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, " \
               "%s, %s)"
FIELD_UPDATE = "UPDATE entity_field_defs SET {sets} WHERE org_id = %s AND id = %s"

# `handle_hash` is GENERATED ALWAYS and is deliberately absent from every write below: it is the
# index, not the data, and MariaDB refuses a write to it.
TARGET_COLUMNS = ("id, entity_id, platform, handle, profile_url, display_name, target_kind, capture_tier, "
                  "watch_state, priority, last_status, last_error_code, last_captured_at, next_capture_at, "
                  "consecutive_failures, created_at, updated_at")
TARGET_SELECT = f"SELECT {TARGET_COLUMNS} FROM footprint_targets WHERE org_id = %s"
TARGET_GET = f"{TARGET_SELECT} AND id = %s"
TARGET_INSERT = "INSERT INTO footprint_targets (id, org_id, entity_id, platform, handle, profile_url, " \
                "display_name, target_kind, capture_tier, watch_state, priority, next_capture_at, added_by) " \
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
TARGET_UPDATE = "UPDATE footprint_targets SET {sets} WHERE org_id = %s AND id = %s"
TARGET_DELETE = "DELETE FROM footprint_targets WHERE org_id = %s AND id = %s"

# The only series `footprint_metrics` can honestly answer with is its own rows plus the daily signal
# count attributed to the target. Both are keyed on the target, both are org-predicated, neither is
# invented: an empty result is the real state of a target nobody has captured yet.
METRIC_SERIES = "SELECT metric, value_num, value_str, unit, bucket_at, captured_at, source_tier, confidence " \
                "FROM footprint_metrics WHERE org_id = %s AND target_id = %s AND bucket_at >= %s " \
                "ORDER BY metric, bucket_at"
SIGNAL_DAYS = "SELECT DATE(collected_at) AS day_bucket, COUNT(*) AS hits FROM osint_signals " \
              "WHERE org_id = %s AND target_id = %s AND collected_at >= %s GROUP BY DATE(collected_at)"

RULE_COLUMNS = "id, name, platform, signal_kind, query_text, criteria, enabled, poll_interval_minutes, last_run_at"
RULE_SELECT = f"SELECT {RULE_COLUMNS} FROM signal_rules WHERE org_id = %s"
RULE_GET = f"{RULE_SELECT} AND id = %s"
RULE_INSERT = "INSERT INTO signal_rules (id, org_id, name, platform, signal_kind, query_text, criteria, enabled, " \
              "poll_interval_minutes, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
RULE_UPDATE = "UPDATE signal_rules SET {sets} WHERE org_id = %s AND id = %s"
# One count per pack, joined in Python rather than in SQL: `verify-schema-drift.py` can only read a
# select list against the first table of a statement, so the house rule is one table per statement.
PACK_PLAYBOOK_COUNT = "SELECT pack_id, COUNT(*) AS n FROM signal_playbooks WHERE org_id = %s GROUP BY pack_id"
PACK_PLAYBOOK_COUNT_ONE = "SELECT COUNT(*) AS n FROM signal_playbooks WHERE org_id = %s AND pack_id = %s"
PACK_CODES = "SELECT id, code FROM industry_packs WHERE org_id = %s"

# wire key -> DDL column, for the patches whose model speaks the console's names (`icp`, not
# `icp_json`). Everything not listed is passed through, and the allowlist below is what refuses the
# rest: a key that reaches here but is not in the table's set is dropped, never interpolated.
_PACK_KEYS = {"icp": "icp_json", "weights": "weights_json", "lexicon": "lexicon_json"}
_PLAYBOOK_KEYS = {"params": "params_json"}
_FIELD_KEYS = {"options": "options_json"}

_UPDATABLE_PACK = frozenset({"label", "family", "icp_json", "weights_json", "lexicon_json", "is_default",
                             "enabled", "notes"})
_UPDATABLE_PLAYBOOK = frozenset({"selector_text", "params_json", "tier_policy", "enabled", "weight",
                                 "poll_interval_minutes", "daily_entity_cap", "review_state"})
_UPDATABLE_FIELD = frozenset({"label", "value_type", "options_json", "section", "required_for_stage",
                              "searchable", "position", "enabled"})
_UPDATABLE_TARGET = frozenset({"entity_id", "profile_url", "display_name", "target_kind", "capture_tier",
                               "watch_state", "priority", "next_capture_at"})
_UPDATABLE_RULE = frozenset({"name", "platform", "signal_kind", "query_text", "criteria", "enabled",
                             "poll_interval_minutes"})
# Columns whose DDL type is JSON: they are bound as text, because the driver would otherwise be
# deciding how a python dict becomes a SQL literal.
_JSON_COLUMNS = frozenset({"icp_json", "weights_json", "lexicon_json", "params_json", "options_json", "criteria"})

_UPDATABLE_ENTITY = {"entity_role", "consumer_score", "crm_stage", "notes", "phone", "email", "company",
                     "pin_code", "enrichment_stage", "suppression_reason"}

# wire `kind` (schemas/leads.py) -> `lists_views_suppression.kind`
_SEGMENT_KIND = {"segment": "list", "campaign": "list", "suppression": "suppression", "list": "list",
                 "view": "view"}
_VIEW_KIND = {"table": "view", "map": "view", "board": "view"}
# wire `state` (routers/sessions.py) -> `browser_sessions.status`
_SESSION_STATE = {"idle": "pending", "live": "active", "paused": "paused", "closed": "revoked",
                  "expired": "expired", "pending": "pending", "active": "active", "revoked": "revoked",
                  "error": "error"}
_SESSION_STATES = ("pending", "active", "paused", "expired", "revoked", "error")
# wire `status` for a tap: the console says "pending" for the state the DDL calls "staged".
_TAP_STATUS = {"pending": "staged", "staged": "staged", "approved": "approved", "consumed": "consumed",
               "expired": "expired", "rejected": "rejected"}
_TIERS = ("official_gov", "platform_primary", "cross_match", "inferred")


class TenantStore:
    def __init__(self, db: Db, org_id: str, org8: str) -> None:
        self._db = db
        self.org_id = org_id
        self.org8 = org8
        self._clock = time.time

    # -- leads ------------------------------------------------------------------------

    async def search_entities(self, filters: dict[str, Any], limit: int, offset: int) -> list[dict[str, Any]]:
        sql, params = _entity_filters(filters, [self.org_id])
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
        return [_row_entity(r) for r in await self._db.fetch(sql, params)]

    async def count_entities(self, filters: dict[str, Any]) -> int:
        sql, params = _entity_filters(filters, [self.org_id], count=True)
        row = await self._db.fetch_one(sql, params)
        return int(list(row.values())[0]) if row else 0

    async def get_entity(self, entity_id: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(SELECT_GET, (self.org_id, entity_id))
        if row is None:
            return None
        out = _row_entity(row)
        provenance = await self._db.fetch_one(SELECT_PROVENANCE, (self.org_id, entity_id))
        if provenance:
            out["source_tier"] = provenance.get("source_tier")
            out["confidence"] = provenance.get("confidence")
            out["source_url"] = provenance.get("source_url")
        out["identifiers"] = await self.list_identifiers(entity_id)
        return out

    async def map_signals(self, *, platform: str | None = None, signal_type: str | None = None,
                          hours: int = 24, min_score: int | None = None, pin_code: str | None = None,
                          strict_both: bool = False, limit: int = 600) -> list[dict[str, Any]]:
        """Live Signal Map snapshot: this org's geocoded contactable signals, newest first.

        Every filter is a bound parameter and the statement is org-predicated on both sides of the
        join (`e.org_id = s.org_id`) so a stray entity_id can never pull a foreign row onto the map.
        Enforces the Contactable-Only Map Gate SQL guard so `HANDLE_ONLY` rows are excluded at query
        time; `strict_both=True` further requires both valid email and phone/WhatsApp.
        """
        since = epoch_to_dt(int(time.time()) - int(hours) * 3600)
        sql = MAP_SIGNALS_STRICT if strict_both else MAP_SIGNALS
        rows = await self._db.fetch(sql, (
            self.org_id, since,
            platform, platform,
            signal_type, signal_type,
            min_score, min_score,
            pin_code, pin_code,
            min(limit, 2000)))
        return [dict(r) for r in rows]

    async def update_entity(self, entity_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        columns = [c for c in patch if c in _UPDATABLE_ENTITY]
        if not columns:
            return await self.get_entity(entity_id)
        sets = ", ".join(f"{c} = %s" for c in columns)
        await self._db.execute(ENTITY_UPDATE.replace("{sets}", sets),
                               [patch[c] for c in columns] + [self.org_id, entity_id])
        return await self.get_entity(entity_id)

    async def promote_to_competitor(self, entity_id: str, note: str) -> dict[str, Any] | None:
        changed = await self._db.execute(MARK_COMPETITOR, (utcnow(), self.org_id, entity_id))
        if not changed:
            return None
        row = await self.get_entity(entity_id)
        if row and note:
            # An operator's own mark is `cross_match` at best: `chk_provenance_inferred_ceiling`
            # caps an inferred row at 60, and inventing 100% confidence for a manual click is how a
            # score stops meaning anything.
            await self.add_provenance({"entity_id": entity_id, "field_name": "entity_role",
                                       "source_tier": "cross_match", "confidence": 60,
                                       "collector": "api:mark_competitor",
                                       "source_url": f"manual:competitor-mark:{note[:120]}"})
        return row

    async def stage_entities(self, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        inserted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in rows:
            clash = await self._db.fetch_one(ENTITY_DUPLICATE, (self.org_id, row.get("phone") or "",
                                                               row.get("email") or ""))
            if clash:
                skipped.append({**row, "id": clash["id"], "reason": "duplicate"})
                continue
            await self._db.execute(ENTITY_STAGE, (row["id"], self.org_id, str(row["name"])[:180],
                                                  _role(row.get("entity_role")), row.get("phone"),
                                                  row.get("email"), row.get("company"), row.get("pin_code"),
                                                  (row.get("notes") or "")[:4000] or None,
                                                  str(row.get("source_platform") or row.get("platform")
                                                      or "manual")[:40], _dedupe(row)))
            await self.add_provenance({"entity_id": row["id"], "field_name": "identity",
                                       "source_tier": row.get("source_tier", "inferred"),
                                       "confidence": int(row.get("confidence", 40)),
                                       "source_url": row.get("source_url", ""),
                                       "collector": row.get("collector", "api:bulk_stage")})
            inserted.append(row)
        return inserted, skipped

    async def set_enrichment_stage(self, entity_ids: Sequence[str], stage: int) -> int:
        now = utcnow()
        done = 0
        for entity_id in entity_ids[:500]:
            done += await self._db.execute(TAP_ENTITY, (max(0, min(4, int(stage))), now, self.org_id, entity_id))
        return done

    async def pin_counts(self) -> list[dict[str, Any]]:
        return [{"pin": str(r["pin_code"]), "leads": int(list(r.values())[1])}
                for r in await self._db.fetch(PIN_COUNTS, (self.org_id,))]

    async def list_identifiers(self, entity_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._db.fetch(SELECT_IDENTIFIERS, (self.org_id, entity_id))]

    async def add_provenance(self, row: dict[str, Any]) -> None:
        tier = str(row.get("source_tier") or "inferred")
        tier = tier if tier in _TIERS else "inferred"
        confidence = max(0, min(100, int(row.get("confidence") if row.get("confidence") is not None else 50)))
        url = str(row.get("source_url") or "")[:512]
        if tier == "inferred":
            confidence = min(confidence, 60)
        if tier == "official_gov" and len(url) < 12:
            # chk_provenance_official_needs_url: an "official" claim with nowhere to check it is
            # the row that gets a customer mailed on a bad number. Downgrade, do not fail the lead.
            tier = "cross_match"
        await self._db.execute(PROVENANCE_INSERT, (
            row.get("id") or _uid(), self.org_id, row["entity_id"], row.get("signal_id"),
            str(row.get("field_name") or "identity")[:64],
            hashlib.sha256(f"{row.get('field_name', 'identity')}|{url}".encode()).hexdigest()[:64],
            tier, url or None, str(row.get("source_label") or "")[:160] or None,
            epoch_to_dt(row.get("retrieved_at")) or utcnow(), str(row.get("collector") or "api")[:64],
            confidence))

    # -- signals ------------------------------------------------------------------------

    async def list_signals(self, filters: dict[str, Any], limit: int, offset: int) -> list[dict[str, Any]]:
        sql, params = SIGNAL_SELECT, [self.org_id]
        if filters.get("platform"):
            sql += " AND platform = %s"
            params.append(str(filters["platform"])[:40])
        if filters.get("entity_id"):
            sql += " AND entity_id = %s"
            params.append(str(filters["entity_id"]))
        sql += f" ORDER BY occurred_at DESC LIMIT {int(limit)} OFFSET {int(offset)}"
        return [_row_signal(r) for r in await self._db.fetch(sql, params)]

    async def recent_signals(self, hours: int, limit: int) -> list[dict[str, Any]]:
        """Newest-first signals inside the feed window; the org predicate is the schema grant's peer."""
        since = epoch_to_dt(int(time.time()) - int(hours) * 3600)
        rows = await self._db.fetch(SIGNAL_RECENT, (self.org_id, since, min(int(limit), 200)))
        return [_row_signal(r) for r in rows]

    async def insert_signal(self, row: dict[str, Any]) -> dict[str, Any] | None:
        entity_id = str(row.get("entity_id") or "")
        url = str(row.get("source_url") or "")[:512]
        if not entity_id or not url.startswith(("http://", "https://")):
            # `entity_id` is NOT NULL and `chk_signal_source_url` is the https? regex: an orphan or
            # unsourced signal is a row nothing can verify, so it is refused here rather than 4025
            # inside the caller's transaction.
            return None
        collected = utcnow()
        occurred = min(epoch_to_dt(row.get("detected_at")) or collected, collected)
        await self._db.execute(SIGNAL_INSERT, (row["id"], self.org_id, entity_id, str(row["platform"])[:40],
                                              str(row.get("kind") or "mention")[:32], url,
                                              str(row.get("headline") or "")[:300] or None,
                                              str(row.get("excerpt") or "")[:20000] or None, occurred, collected,
                                              str(row.get("rule_id") or "")[:64] or None))
        return _row_signal({**row, "entity_id": entity_id, "source_url": url, "occurred_at": occurred,
                            "collected_at": collected, "signal_kind": row.get("kind")})

    async def delete_signal(self, signal_id: str) -> bool:
        return bool(await self._db.execute(SIGNAL_DELETE, (self.org_id, signal_id)))

    # -- competitors -----------------------------------------------------------------------

    async def list_competitors(self) -> list[dict[str, Any]]:
        return [_row_competitor(r) for r in await self._db.fetch(COMPETITOR_SELECT, (self.org_id,))]

    async def add_competitor(self, row: dict[str, Any]) -> dict[str, Any]:
        domain = str(row.get("domain") or "").lower()[:253] or None
        handle = str(row.get("handle") or "").strip()[:120] or None
        await self._db.execute(COMPETITOR_INSERT, (row["id"], self.org_id, str(row["name"])[:180], domain,
                                                  str(row.get("platform") or "")[:40] or None, handle,
                                                  _watch_kind(row, domain, handle),
                                                  str(row.get("watch_reason") or row.get("notes") or "")[:1000] or None,
                                                  1))
        return _row_competitor({**row, "domain": domain, "handle": handle,
                                "watch_kind": _watch_kind(row, domain, handle),
                                "notes": row.get("watch_reason")})

    async def remove_competitor(self, watch_id: str) -> bool:
        return bool(await self._db.execute(COMPETITOR_DELETE, (self.org_id, watch_id)))

    # -- lists / views -----------------------------------------------------------------------

    async def list_lists(self) -> list[dict[str, Any]]:
        return [_row_segment(r) for r in await self._db.fetch(LIST_SELECT, (self.org_id,))]

    async def create_list(self, row: dict[str, Any]) -> dict[str, Any]:
        kind = _SEGMENT_KIND.get(str(row.get("kind") or "segment"), "list")
        criteria = {"kind": str(row.get("kind") or "segment")}
        await self._db.execute(ROW_INSERT, (row["id"], self.org_id, kind, str(row["name"])[:120].strip(),
                                            (row.get("description") or "")[:500] or None,
                                            json.dumps(criteria, separators=(",", ":")),
                                            int(row.get("size") or 0), row.get("owner_user_id"),
                                            1 if row.get("shared") else 0,
                                            # An empty suppression list must not be enforce-live
                                            # (`chk_segment_suppression_not_empty`), so a fresh one
                                            # starts inert and becomes live with its first member.
                                            0 if kind == "suppression" and not int(row.get("size") or 0) else 1))
        return _row_segment({**row, "kind": kind, "criteria": criteria, "member_count": row.get("size")})

    async def list_views(self, kind: str | None) -> list[dict[str, Any]]:
        rows = [_row_segment(r) for r in await self._db.fetch(VIEW_SELECT, (self.org_id,))]
        if not kind:
            return rows
        return [r for r in rows if r.get("kind") == kind]

    async def create_view(self, row: dict[str, Any]) -> dict[str, Any]:
        sub = str(row.get("kind") or "table")
        criteria = {"kind": sub, "columns": list(row.get("columns") or [])[:40],
                    "filters": dict(list((row.get("filters") or {}).items())[:20])}
        await self._db.execute(ROW_INSERT, (row["id"], self.org_id, _VIEW_KIND.get(sub, "view"),
                                            str(row["name"])[:120].strip(), None,
                                            json.dumps(criteria, separators=(",", ":")), 0,
                                            row.get("owner_user_id"), 1 if row.get("shared") else 0, 0))
        out = {**row, "kind": sub, "criteria": criteria}
        out["columns"] = criteria["columns"]
        out["filters"] = criteria["filters"]
        return out

    # -- browser sessions -----------------------------------------------------------------------

    async def list_browser_sessions(self) -> list[dict[str, Any]]:
        return [_row_session(r) for r in await self._db.fetch(SESSION_SELECT, (self.org_id,))]

    async def get_browser_session(self, session_id: str) -> dict[str, Any] | None:
        return _row_session(await self._db.fetch_one(SESSION_GET, (self.org_id, session_id)))

    async def set_browser_session_state(self, session_id: str, state: str) -> dict[str, Any] | None:
        mapped = _SESSION_STATE.get(str(state or "").lower(), "")
        if mapped not in _SESSION_STATES:
            raise ValueError(f"browser_sessions.status has no value {state!r}")
        changed = await self._db.execute(SESSION_SET_STATE, (mapped, utcnow(), self.org_id, session_id))
        return await self.get_browser_session(session_id) if changed else None

    # -- taps -------------------------------------------------------------------------------------

    async def create_tap(self, row: dict[str, Any]) -> dict[str, Any]:
        """`body` is never written here: the row keeps `body_sha256` and the plaintext body lives in
        Redis under the capability digest for the length of the tap TTL.
        """
        await self._db.execute(TAP_INSERT, (
            row["id"], self.org_id, _operation(row), _tap_method(row.get("method")), str(row["path"])[:280],
            _digest(row.get("body_hash") or row.get("body_sha256") or _body_of(row)),
            str(row.get("capability_hash") or "")[:64] or None,
            epoch_to_dt(row.get("created_at") or row.get("staged_at")) or utcnow(),
            epoch_to_dt(row.get("expires_at")) or (utcnow() + timedelta(seconds=60)),
            (row.get("recipient_preview") or row.get("note") or "")[:180] or None,
            row.get("entity_id") or None, row.get("campaign_id") or None))
        return _row_tap({**row, "operation": _operation(row), "body_sha256": _digest(
            row.get("body_hash") or row.get("body_sha256") or _body_of(row)), "staged_at": row.get("created_at"),
            "status": "staged"})

    async def get_tap(self, tap_id: str) -> dict[str, Any] | None:
        return _row_tap(await self._db.fetch_one(TAP_GET, (self.org_id, tap_id)))

    async def list_taps(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        wanted = _TAP_STATUS.get(str(status)) if status else None
        return [_row_tap(r) for r in await self._db.fetch(TAP_LIST, (self.org_id, wanted, wanted, int(limit)))]

    async def set_tap(self, tap_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        status = _TAP_STATUS.get(str(patch.get("status") or ""), "")
        from_status = _TAP_STATUS.get(str(patch.get("from_status") or "pending"), "staged")
        if status not in ("approved", "rejected", "expired", "consumed"):
            raise ValueError(f"taps.status has no value {patch.get('status')!r}")
        changed = await self._db.execute(TAP_SET, (
            status, patch.get("decided_by") or patch.get("approved_by") or None,
            str(patch.get("capability_hash") or "")[:64] or None,
            epoch_to_dt(patch.get("expires_at")) if status == "approved" else None,
            utcnow() if status == "rejected" else None,
            (str(patch.get("reason") or "")[:280] or None) if status == "rejected" else None,
            self.org_id, tap_id, from_status))
        return await self.get_tap(tap_id) if changed else None

    async def claim_tap(self, tap_id: str, claim_token: str = "") -> bool:
        """Single use is the status transition; `claim_token` is accepted and ignored because the
        DDL has no such column and `uq_tap_replay` plus `status = 'approved'` is the whole guard.
        """
        return bool(await self._db.execute(TAP_CLAIM, (utcnow(), self.org_id, tap_id)))

    async def counters(self, day: str) -> dict[str, int]:
        rows = await self._db.fetch(COUNTER_SELECT, (self.org_id, _date(day)))
        return {str(r["channel"]): int(r.get("sent") or 0) + int(r.get("failed") or 0) for r in rows}

    async def bump_counter(self, day: str, lane: str, amount: int, cap: int = 100) -> dict[str, int]:
        channel = "whatsapp" if str(lane or "").lower().startswith(("wa", "whats")) else "email"
        # `chk_counter_sent_le_cap` is (sent + failed <= cap) and `cap` is BETWEEN 1 AND 100: a
        # bump that would cross it is refused here so the caller sees a budget answer, not a 4025.
        await self._db.execute(COUNTER_UPSERT, (self.org_id, _date(day), channel, max(0, int(amount)),
                                                max(1, min(100, int(cap))), utcnow()))
        return await self.counters(day)

    async def ops_counters(self, since: datetime) -> list[dict[str, Any]]:
        """Per-IST-day funnel rows, only for days that have a fact.

        The console fills the empty days; this method's honesty is that it never invents one. Every
        statement is org-scoped, and the two names for the same number (`leads`/`consumers_found`)
        are written together here so a change cannot make them disagree.
        """
        days: dict[str, dict[str, int]] = {}

        def add(rows: list[dict[str, Any]], key: str, alias: str | None = None) -> None:
            for row in rows:
                day = _day_key(row.get("d"))
                if not day:
                    continue
                bucket = days.setdefault(day, {})
                value = int(row.get("n") or 0)
                bucket[key] = bucket.get(key, 0) + value
                if alias:
                    bucket[alias] = bucket.get(alias, 0) + value

        add(await self._db.fetch(ACTIVITY_LEADS, (self.org_id, since)), "leads", alias="consumers_found")
        add(await self._db.fetch(ACTIVITY_HOT, (self.org_id, since)), "hot")
        # Enriched = entities whose enrichment landed (last_enriched_at is the
        # fact both the queued worker path and the host smart-enrich runner
        # stamp); enrichment_jobs alone read zero whenever the host runner
        # did the work. One fact source, no double counting.
        add(await self._db.fetch(ACTIVITY_ENRICHED_ENTITIES, (self.org_id, since)), "enriched")
        add(await self._db.fetch(ACTIVITY_VERIFIED, (self.org_id, since)), "verified")
        add(await self._db.fetch(ACTIVITY_TAPS_STAGED, (self.org_id, since)), "taps_staged")
        add(await self._db.fetch(ACTIVITY_TAPS_APPROVED, (self.org_id, since)), "taps_approved")
        add(await self._db.fetch(ACTIVITY_SENT, (self.org_id, since.date())), "sent")
        add(await self._db.fetch(ACTIVITY_CRM, (self.org_id, since)), "crm_written")
        add(await self._db.fetch(ACTIVITY_REPLIES, (self.org_id, since)), "replies")
        return [{"day": day, **values} for day, values in sorted(days.items())]

    async def map_aggregate(self, since: datetime) -> list[dict[str, Any]]:
        """City buckets for the map: centroid, volume, freshest signal, kind mix."""
        cities = await self._db.fetch(MAP_AGGREGATE_CITIES, (self.org_id, since))
        kinds: dict[str, dict[str, int]] = {}
        for r in await self._db.fetch(MAP_AGGREGATE_KINDS, (self.org_id, since)):
            kinds.setdefault(str(r.get("k") or ""), {})[str(r.get("kk") or "")] = int(r.get("n") or 0)
        out: list[dict[str, Any]] = []
        for r in cities:
            city = str(r.get("k") or "")
            out.append({
                "city": city,
                "state": (str(r["s"]) if r.get("s") else None),
                "lat": float(r["la"]) if r.get("la") is not None else None,
                "lng": float(r["ln"]) if r.get("ln") is not None else None,
                "count": int(r.get("n") or 0),
                "latest_at": r.get("latest"),
                "by_kind": kinds.get(city, {}),
            })
        return out

    async def list_notifications(self, limit: int = 20) -> dict[str, Any]:
        rows = await self._db.fetch(NOTIF_LIST, (self.org_id, max(1, min(limit, 50))))
        unread_row = await self._db.fetch_one(NOTIF_UNREAD, (self.org_id,)) or {}
        items = [{
            "id": str(r.get("id") or ""),
            "kind": str(r.get("kind") or "digest"),
            "title_hi": str(r.get("title_hi") or ""),
            "body_hi": str(r.get("body_hi") or ""),
            "prime": bool(r.get("prime")),
            "read": r.get("read_at") is not None,
            "created_at": to_epoch(r.get("created_at")) or 0,
        } for r in rows]
        return {"items": items, "unread": int(unread_row.get("n") or 0)}

    async def mark_notifications_read(self, ids: list[str] | None) -> int:
        if ids:
            clean = [i for i in ids if i][:100]
            if not clean:
                return 0
            ph = ",".join(["%s"] * len(clean))
            res = await self._db.execute(
                f"UPDATE notifications SET read_at = NOW(3) WHERE org_id = %s AND read_at IS NULL AND id IN ({ph})",
                (self.org_id, *clean))
            return int(res or 0)
        res = await self._db.execute(NOTIF_MARK_ALL, (self.org_id,))
        return int(res or 0)

    async def status_facts(self) -> dict[str, Any]:
        """Exact counters behind the AI-status notification (no estimates)."""
        rows = await self._db.fetch(STATUS_FACTS, (self.org_id,) * 9)
        facts: dict[str, Any] = {str(r.get("k") or ""): int(r.get("n") or 0) for r in rows}
        top = await self._db.fetch_one(STATUS_TOP_CITY, (self.org_id,)) or {}
        facts["top_city_name"] = str(top.get("k") or "")
        facts["top_city_count"] = int(top.get("n") or 0)
        return facts

    async def insert_notification(self, kind: str, title_hi: str, body_hi: str,
                                  prime: bool, dedupe_key: str) -> str:
        import uuid as _uuid

        nid = str(_uuid.uuid4())
        await self._db.execute(
            NOTIF_INSERT, (nid, self.org_id, kind, title_hi, body_hi, int(prime), dedupe_key))
        return nid

    async def find_recent_notification(self, dedupe_key: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(NOTIF_RECENT_DEDUPE, (self.org_id, dedupe_key))
        return dict(row) if row else None

    async def demand_analytics(self, since: datetime, prev_since: datetime) -> dict[str, Any]:
        """Windowed demand picture for the console: volume, mix, intent tiers,
        contactability and capture quality ? all computed from tenant facts,
        nothing estimated. Intent tiers are deterministic keyword buckets over
        headline+body (overlapping by design); `info` is the unmatched rest."""
        def _pct(n: int, d: int) -> float:
            return round(100.0 * n / d, 1) if d else 0.0

        def _buckets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{"key": str(r.get("k") or ""), "count": int(r.get("n") or 0)} for r in rows]

        totals = {str(r.get("k") or ""): int(r.get("n") or 0) for r in await self._db.fetch(
            DEMAND_TOTALS, (self.org_id, since, self.org_id, since))}
        intent = await self._db.fetch_one(DEMAND_INTENT, (self.org_id, since)) or {}
        intent_total = int(intent.get("total") or 0)
        intent_union = int(intent.get("union_n") or 0)
        contact = await self._db.fetch_one(DEMAND_CONTACTABILITY, (self.org_id,)) or {}
        c_total = int(contact.get("total") or 0)
        c_email = int(contact.get("email_n") or 0)
        c_phone = int(contact.get("phone_n") or 0)
        c_wa = int(contact.get("whatsapp_n") or 0)
        c_dual = int(contact.get("dual_n") or 0)
        quality = {str(r.get("k") or ""): int(r.get("n") or 0) for r in await self._db.fetch(
            DEMAND_QUALITY, (self.org_id, self.org_id, self.org_id, self.org_id))}
        q_signals = int(quality.get("signals_total") or 0)
        q_geo = int(quality.get("signals_geo") or 0)
        q_enriched = int(quality.get("entities_enriched") or 0)
        q_hot = int(quality.get("entities_hot") or 0)
        prev = await self._db.fetch_one(
            DEMAND_PREV_SIGNALS, (self.org_id, prev_since, since)) or {}
        prev_n = int(prev.get("n") or 0)
        cur_n = int(totals.get("signals_n") or 0)
        # Funnel + velocity (Wave-10): stage conversions and recent momentum,
        # computed inline so the API stays self-contained (no collectors import).
        import math as _math
        from datetime import timezone as _tz

        funnel_row = {str(r.get("k") or ""): int(r.get("n") or 0) for r in await self._db.fetch(
            DEMAND_FUNNEL, (self.org_id, since, self.org_id, since,
                            self.org_id, since, self.org_id, since,
                            self.org_id, since))}
        _stages = [
            ("captured", cur_n),
            ("geocoded", int(funnel_row.get("geocoded") or 0)),
            ("enriched", int(funnel_row.get("enriched") or 0)),
            ("contactable", int(funnel_row.get("contactable") or 0)),
            ("dual_channel", c_dual),
            ("hot", int(funnel_row.get("hot") or 0)),
        ]
        funnel: list[dict[str, Any]] = []
        _prev_stage: int | None = None
        for _name, _count in _stages:
            funnel.append({
                "stage": _name,
                "count": int(_count),
                "pct_of_first": _pct(int(_count), cur_n),
                "conv_from_prev_pct": _pct(int(_count), _prev_stage or 0),
            })
            _prev_stage = int(_count)
        _now = datetime.now(_tz.utc).replace(tzinfo=None)
        _h6 = _now - timedelta(hours=6)
        _h12 = _now - timedelta(hours=12)
        vel = await self._db.fetch_one(
            DEMAND_VELOCITY, (_h6, _h12, _h6, self.org_id, _h12)) or {}
        _recent = int(vel.get("recent_n") or 0)
        _prior = int(vel.get("prior_n") or 0)
        _z = round((_recent - _prior) / _math.sqrt(_prior), 2) if _prior > 0 else 0.0
        velocity = {
            "recent_6h": _recent,
            "prior_6h": _prior,
            "per_hour": round(_recent / 6.0, 3),
            "delta_pct": _pct(_recent - _prior, _prior) if _prior else (100.0 if _recent else 0.0),
            "spike_z": _z,
        }
        _prev_city = {str(r.get("k") or ""): int(r.get("n") or 0)
                      for r in await self._db.fetch(DEMAND_BY_CITY_PREV, (self.org_id, prev_since, since))}
        city_buckets: list[dict[str, Any]] = []
        for _r in await self._db.fetch(DEMAND_BY_CITY, (self.org_id, since)):
            _city = str(_r.get("k") or "")
            _n = int(_r.get("n") or 0)
            _pn = _prev_city.get(_city, 0)
            city_buckets.append({
                "key": _city,
                "count": _n,
                "prev_count": _pn,
                "delta_pct": _pct(_n - _pn, _pn) if _pn else (100.0 if _n else 0.0),
            })
        return {
            "signals_total": cur_n,
            "entities_total": int(totals.get("entities_n") or 0),
            "by_kind": _buckets(await self._db.fetch(DEMAND_BY_KIND, (self.org_id, since))),
            "by_platform": _buckets(await self._db.fetch(DEMAND_BY_PLATFORM, (self.org_id, since))),
            "by_city": city_buckets,
            "intent_tiers": {
                "explicit_buy": int(intent.get("explicit_buy") or 0),
                "advise_seek": int(intent.get("advise_seek") or 0),
                "pain": int(intent.get("pain") or 0),
                "info": max(0, intent_total - intent_union),
            },
            "contactability": {
                "entities_total": c_total,
                "email": c_email,
                "phone": c_phone,
                "whatsapp": c_wa,
                "dual": c_dual,
                "email_pct": _pct(c_email, c_total),
                "phone_pct": _pct(c_phone, c_total),
                "whatsapp_pct": _pct(c_wa, c_total),
                "dual_pct": _pct(c_dual, c_total),
            },
            "quality": {
                "signals_geocoded_pct": _pct(q_geo, q_signals),
                "entities_enriched_pct": _pct(q_enriched, c_total),
                "entities_hot": q_hot,
            },
            "trend": {
                "previous_signals": prev_n,
                "delta_pct": round(100.0 * (cur_n - prev_n) / prev_n, 1) if prev_n else 0.0,
            },
            "funnel": funnel,
            "velocity": velocity,
        }

    async def pending_approvals(self) -> int:
        row = await self._db.fetch_one(APPROVALS_PENDING, (self.org_id,))
        return int((row or {}).get("n") or 0)

    # -- jobs / mirror -------------------------------------------------------------------------------

    async def get_enrichment_job(self, job_id: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(JOB_SELECT, (self.org_id, job_id))
        if not row:
            return None
        out = dict(row)
        detail = out.get("result_ref")
        if isinstance(detail, (bytes, bytearray)):
            detail = detail.decode("utf-8", "replace")
        try:
            parsed = json.loads(detail) if isinstance(detail, str) and detail.strip().startswith(("{", "[")) else {}
        except json.JSONDecodeError:
            parsed = {}
        return {
            "job_id": str(out.get("id") or ""),
            "state": str(out.get("status") or ""),
            "status": str(out.get("status") or ""),
            "ram_peak_mb": out.get("ram_peak_mb"),
            "attempt": out.get("attempt"),
            "error_code": out.get("error_code"),
            "detail": parsed,
            "created_at": to_epoch(out.get("created_at")),
            "updated_at": to_epoch(out.get("finished_at") or out.get("created_at")),
        }

    async def list_enrichment_jobs(self, limit: int, cursor: str | None = None
                                   ) -> tuple[list[dict[str, Any]], str | None]:
        """One keyset page of this org's jobs, newest first.

        A cursor this endpoint did not issue is a 422, never a silently-ignored start: the console
        polls with the last cursor it saw, and replaying page one forever would look like a queue
        that never drains.
        """
        key = None
        if cursor:
            key = _decode_job_cursor(cursor)
            if key is None:
                raise ApiError(422, ErrorCode.INVALID_BODY, "cursor is not one this endpoint issued.")
        rows = await self._db.fetch(JOB_LIST, (self.org_id, key[0] if key else None,
                                              key[0] if key else None, key[1] if key else None,
                                              int(limit) + 1))
        page = rows[:int(limit)]
        next_cursor = _encode_job_cursor(page[-1]) if len(rows) > int(limit) and page else None
        return [_row_enrichment_job(r) for r in page], next_cursor

    async def record_crm_mirror(self, row: dict[str, Any]) -> bool:
        payload = json.dumps(row.get("payload") or {}, separators=(",", ":"), default=str)
        external = str(row.get("espo_lead_id") or row.get("external_id") or "")[:64]
        await self._db.execute(MIRROR_INSERT, (
            row.get("id") or _uid(), self.org_id, str(row.get("entity_type") or "Lead")[:32], external,
            row.get("entity_id"), hashlib.sha256(payload.encode("utf-8")).hexdigest(), payload,
            str(row.get("direction") or "inbound")[:16],
            epoch_to_dt(row.get("synced_at")) or utcnow(), 1 if row.get("stale") else 0,
            1 if row.get("conflict") else 0))
        return True

    async def upsert_entity_from_crm(self, row: dict[str, Any]) -> str:
        existing = await self._db.fetch_one("SELECT id FROM osint_entities WHERE org_id = %s AND espo_lead_id = %s",
                                            (self.org_id, row.get("espo_lead_id")))
        if existing:
            await self._db.execute("UPDATE osint_entities SET crm_stage = %s, last_seen_at = %s "
                                   "WHERE org_id = %s AND id = %s",
                                   (str(row.get("crm_stage", ""))[:40], utcnow(), self.org_id, existing["id"]))
            return str(existing["id"])
        entity_id = row.get("id") or _uid()
        payload = row.get("payload") or {}
        await self._db.execute(ENTITY_INSERT, (
            entity_id, self.org_id, str(row.get("name", ""))[:180] or "Unnamed contact", "consumer", None, 1,
            str(row.get("crm_stage", ""))[:40] or None, row.get("espo_lead_id"), row.get("phone"),
            row.get("email"), row.get("company"), row.get("pin_code"), None, None,
            json.dumps(payload, separators=(",", ":"), default=str)[:4000], "crm",
            _dedupe({**row, "id": entity_id}), utcnow(), utcnow(), None))
        await self.add_provenance({"entity_id": entity_id, "field_name": "crm_stage",
                                   "source_tier": "platform_primary", "confidence": 70,
                                   "collector": "api:crm_upsert", "source_url": ""})
        return entity_id

    # -- industry: packs ---------------------------------------------------------------------------

    async def list_packs(self) -> list[dict[str, Any]]:
        rows = await self._db.fetch(f"{PACK_SELECT} ORDER BY is_default DESC, code", (self.org_id,))
        counts = {str(r["pack_id"]): int(r["n"]) for r in
                  await self._db.fetch(PACK_PLAYBOOK_COUNT, (self.org_id,))}
        out = []
        for row in rows:
            pack = _row_pack(row)
            pack["playbook_count"] = counts.get(str(pack["id"]), 0)
            out.append(pack)
        return out

    async def get_pack(self, code: str) -> dict[str, Any] | None:
        """Read by `code`, because that is the key the console and the seed both use. A code from
        another tenant resolves to nothing here, so the router answers 404 and never confirms it."""
        stored = await self._db.fetch_one(PACK_GET_BY_CODE, (self.org_id, str(code)[:48]))
        if stored is None:
            return None
        pack = _row_pack(stored)
        counted = await self._db.fetch_one(PACK_PLAYBOOK_COUNT_ONE, (self.org_id, pack["id"]))
        pack["playbook_count"] = int((counted or {}).get("n") or 0)
        return pack

    async def insert_pack(self, row: dict[str, Any]) -> dict[str, Any]:
        pack_id = row.get("id") or _uid()
        try:
            await self._db.execute(PACK_INSERT, (
                pack_id, self.org_id, str(row["code"])[:48], str(row["label"])[:120],
                str(row["family"])[:32], _bind("icp_json", row.get("icp")),
                _bind("weights_json", row.get("weights")), _bind("lexicon_json", row.get("lexicon")),
                1 if row.get("is_default") else 0, 1 if row.get("enabled", True) else 0,
                (str(row["notes"])[:500] if row.get("notes") is not None else None)))
        except Exception as exc:
            # `uq_pack_code` and `uq_pack_default` are the two refusals left once the body validated:
            # a code this tenant already uses, and a second pack marked default.
            raise _ddl_refusal(exc, field="code", constraint="uq_pack_code / uq_pack_default",
                               hint="a tenant cannot hold two packs with the same code, or two defaults") from exc
        return await self._pack_by_id(pack_id) or _row_pack({**row, "id": pack_id})

    async def update_pack(self, pack_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        try:
            changed = await self._write_patch(PACK_UPDATE, patch, _PACK_KEYS, _UPDATABLE_PACK, pack_id)
        except Exception as exc:
            raise _ddl_refusal(exc, field="is_default", constraint="uq_pack_default",
                               hint="a tenant has exactly one enabled default pack") from exc
        if not changed:
            return None
        return await self._pack_by_id(pack_id)

    async def _pack_by_id(self, pack_id: str) -> dict[str, Any] | None:
        stored = await self._db.fetch_one(PACK_GET_BY_ID, (self.org_id, pack_id))
        return _row_pack(stored) if stored else None

    # -- industry: playbooks ------------------------------------------------------------------------

    async def list_playbooks(self, pack_id: str | None = None) -> list[dict[str, Any]]:
        sql, params = PLAYBOOK_SELECT, [self.org_id]
        if pack_id:
            sql += " AND pack_id = %s"
            params.append(pack_id)
        sql += " ORDER BY pack_id, platform, signal_kind"
        rows = await self._db.fetch(sql, params)
        codes = {str(r["id"]): str(r["code"]) for r in await self._db.fetch(PACK_CODES, (self.org_id,))}
        return [{**_row_playbook(r), "pack_code": codes.get(str(r["pack_id"]), "")} for r in rows]

    async def get_playbook(self, playbook_id: str) -> dict[str, Any] | None:
        stored = await self._db.fetch_one(PLAYBOOK_GET, (self.org_id, playbook_id))
        if stored is None:
            return None
        pack = await self._db.fetch_one(PACK_GET_BY_ID, (self.org_id, stored["pack_id"]))
        return {**_row_playbook(stored), "pack_code": str((pack or {}).get("code") or "")}

    async def insert_playbook(self, row: dict[str, Any]) -> dict[str, Any]:
        playbook_id = row.get("id") or _uid()
        try:
            await self._db.execute(PLAYBOOK_INSERT, (
                playbook_id, self.org_id, row["pack_id"], str(row["platform"])[:32],
                str(row["signal_kind"])[:48],
                (str(row["selector_text"])[:4000] if row.get("selector_text") is not None else None),
                _bind("params_json", row.get("params")), str(row.get("tier_policy") or "auto")[:8],
                1 if row.get("enabled", True) else 0, int(row.get("weight", 10)),
                int(row.get("poll_interval_minutes", 240)), int(row.get("daily_entity_cap", 200)),
                str(row.get("review_state") or "active")[:16], row.get("created_by") or None))
        except Exception as exc:
            # A 1452 here means the pack id is not this tenant's. The router resolves the pack through
            # `get_pack(code)` first, so this fires only against a pack deleted mid-request.
            raise _ddl_refusal(exc, field="pack_code", constraint="uq_playbook / fk_playbook_pack",
                               hint="one playbook per (pack, platform, signal_kind)") from exc
        return await self.get_playbook(playbook_id) or _row_playbook({**row, "id": playbook_id})

    async def update_playbook(self, playbook_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        """Writes `signal_playbooks`, and nothing else.

        This is the endpoint CONTRACT §5 pins to a promise — *"changes collection, never history"*.
        History lives in `osint_signals`, keyed by `rule_id`, and no statement reachable from here
        names that table: an edit retunes what the next poll will do and leaves every signal already
        collected exactly where it was.
        """
        changed = await self._write_patch(PLAYBOOK_UPDATE, patch, _PLAYBOOK_KEYS, _UPDATABLE_PLAYBOOK, playbook_id)
        if not changed:
            return None
        return await self.get_playbook(playbook_id)

    async def set_playbook_rule(self, playbook_id: str, rule_id: str) -> None:
        """The pairing write, kept separate from `update_playbook` so that an operator editing a
        switch can never move a rule pointer, and a reconcile can always prove it did."""
        await self._db.execute(PLAYBOOK_SET_RULE, (str(rule_id)[:36], self.org_id, playbook_id))

    # -- industry: derived rules ---------------------------------------------------------------------

    async def list_rules(self) -> list[dict[str, Any]]:
        return [_row_rule(r) for r in await self._db.fetch(f"{RULE_SELECT} ORDER BY name", (self.org_id,))]

    async def insert_rule(self, row: dict[str, Any]) -> dict[str, Any]:
        rule_id = row.get("id") or _uid()
        try:
            await self._db.execute(RULE_INSERT, (
                rule_id, self.org_id, str(row["name"])[:120], str(row["platform"])[:32],
                str(row["signal_kind"])[:48],
                (str(row["query_text"])[:4000] if row.get("query_text") is not None else None),
                _bind("criteria", row.get("criteria")), 1 if row.get("enabled", True) else 0,
                int(row.get("poll_interval_minutes", 240)), row.get("created_by") or None))
        except Exception as exc:
            raise _ddl_refusal(exc, field="name", constraint="uq_rule_name",
                               hint="a derived rule name is unique per tenant") from exc
        stored = await self._db.fetch_one(RULE_GET, (self.org_id, rule_id))
        return _row_rule(stored) if stored else _row_rule({**row, "id": rule_id})

    async def update_rule(self, rule_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        changed = await self._write_patch(RULE_UPDATE, patch, {}, _UPDATABLE_RULE, rule_id)
        if not changed:
            return None
        stored = await self._db.fetch_one(RULE_GET, (self.org_id, rule_id))
        return _row_rule(stored) if stored else None

    # -- crm field definitions (entity_field_defs) ------------------------------------------------------

    async def list_field_defs(self) -> list[dict[str, Any]]:
        return [_row_field(r) for r in
                await self._db.fetch(f"{FIELD_SELECT} ORDER BY position, code", (self.org_id,))]

    async def get_field_def(self, code: str) -> dict[str, Any] | None:
        stored = await self._db.fetch_one(FIELD_GET_BY_CODE, (self.org_id, str(code)[:48]))
        return _row_field(stored) if stored else None

    async def insert_field_def(self, row: dict[str, Any]) -> dict[str, Any]:
        field_id = row.get("id") or _uid()
        try:
            await self._db.execute(FIELD_INSERT, (
                field_id, self.org_id, str(row["code"])[:48], str(row["label"])[:120],
                str(row.get("value_type") or "text")[:16], _bind("options_json", row.get("options")),
                str(row.get("section") or "general")[:64],
                (str(row["required_for_stage"])[:32] if row.get("required_for_stage") else None),
                1 if row.get("searchable") else 0, int(row.get("position", 100)),
                1 if row.get("enabled", True) else 0))
        except Exception as exc:
            raise _ddl_refusal(exc, field="options", constraint="chk_field_options_shape",
                               hint="enum and multi_enum need an options list; other types must not carry one") from exc
        stored = await self._db.fetch_one(FIELD_GET_BY_CODE, (self.org_id, str(row["code"])[:48]))
        return _row_field(stored) if stored else _row_field({**row, "id": field_id})

    async def update_field_def(self, field_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        try:
            changed = await self._write_patch(FIELD_UPDATE, patch, _FIELD_KEYS, _UPDATABLE_FIELD, field_id)
        except Exception as exc:
            raise _ddl_refusal(exc, field="options", constraint="chk_field_options_shape",
                               hint="enum and multi_enum need an options list") from exc
        if not changed:
            return None
        stored = await self._db.fetch_one(FIELD_GET_BY_ID, (self.org_id, field_id))
        return _row_field(stored) if stored else None

    # -- footprint targets ------------------------------------------------------------------------

    async def list_footprints(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        sql, params = _target_filters(filters, [self.org_id])
        return [_row_target(r) for r in await self._db.fetch(sql, params)]

    async def get_footprint(self, target_id: str) -> dict[str, Any] | None:
        stored = await self._db.fetch_one(TARGET_GET, (self.org_id, target_id))
        return _row_target(stored) if stored else None

    async def insert_footprint(self, row: dict[str, Any]) -> dict[str, Any]:
        target_id = row.get("id") or _uid()
        try:
            await self._db.execute(TARGET_INSERT, (
                target_id, self.org_id, row.get("entity_id") or None, str(row["platform"])[:32],
                str(row["handle"])[:191],
                (str(row["profile_url"])[:600] if row.get("profile_url") is not None else None),
                (str(row["display_name"])[:200] if row.get("display_name") is not None else None),
                str(row.get("target_kind") or "competitor")[:16], str(row.get("capture_tier") or "t1")[:4],
                str(row.get("watch_state") or "watching")[:16], int(row.get("priority", 5)),
                epoch_to_dt(row.get("next_capture_at")) or utcnow(), row.get("added_by") or None))
        except Exception as exc:
            # `uq_target_handle` is (org_id, platform, handle_hash) and `handle_hash` is generated
            # from LOWER(TRIM(handle)) + platform, so this refusal is case-insensitive by construction:
            # the same account on the same platform cannot be watched twice — while the same rival on
            # three platforms is three rows, which is the point of §6.
            raise _ddl_refusal(exc, field="handle", constraint="uq_target_handle / fk_target_entity",
                               hint="this account is already watched on that platform") from exc
        stored = await self._db.fetch_one(TARGET_GET, (self.org_id, target_id))
        return _row_target(stored) if stored else _row_target({**row, "id": target_id})

    async def update_footprint(self, target_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        """The watch state machine, and only the half of it an operator owns.

        `last_status`, `last_error_code`, `last_captured_at` and `consecutive_failures` are the
        collector's record of what it actually read. They are absent from `_UPDATABLE_TARGET` on
        purpose: an operator who could set them could edit a blocked account back to looking healthy.
        """
        changed = await self._write_patch(TARGET_UPDATE, patch, {}, _UPDATABLE_TARGET, target_id)
        if not changed:
            return None
        return await self.get_footprint(target_id)

    async def delete_footprint(self, target_id: str) -> bool:
        return bool(await self._db.execute(TARGET_DELETE, (self.org_id, target_id)))

    async def metric_points(self, target_id: str, since: int) -> list[dict[str, Any]]:
        rows = await self._db.fetch(METRIC_SERIES, (self.org_id, target_id, epoch_to_dt(since) or utcnow()))
        out = []
        for r in rows:
            value = r.get("value_num")
            out.append({
                "metric": str(r.get("metric") or ""),
                "value": float(value) if value is not None else None,
                "text": (str(r["value_str"])[:500] if r.get("value_str") is not None else None),
                "unit": r.get("unit") or None,
                "at": to_epoch(r.get("bucket_at")),
                "source_tier": str(r.get("source_tier") or "platform_primary"),
                "confidence": int(r.get("confidence") or 0),
            })
        return out

    async def signal_days(self, target_id: str, since: int) -> list[dict[str, Any]]:
        """Signals attributed to this target per UTC day — the by-product series, from the column the
        worker owns (`osint_signals.target_id`) and nothing else."""
        rows = await self._db.fetch(SIGNAL_DAYS, (self.org_id, target_id, epoch_to_dt(since) or utcnow()))
        return [{"at": _day_epoch(r.get("day_bucket")), "hits": int(r.get("hits") or 0)} for r in rows]

    # -- shared write plumbing -----------------------------------------------------------------------

    async def _write_patch(self, template: str, patch: dict[str, Any], aliases: dict[str, str],
                           allowed: frozenset[str], row_id: str) -> int:
        """`SET` built from an allowlist of this file's own column names, never from a client string —
        which is what makes splicing it into a statement safe.

        The splice is `"{sets}".replace(...)`, not `template % sets`: these constants carry three `%s`
        (the set clause, `org_id`, `id`), so feeding `%` one argument raised
        "not enough arguments for format string" on every PATCH, and a marker cannot collide with the
        placeholders the driver still has to fill.
        """
        picked: list[tuple[str, Any]] = []
        taken: set[str] = set()
        for key, value in patch.items():
            column = aliases.get(key, key)
            if column in allowed and column not in taken:
                taken.add(column)
                picked.append((column, value))
        if not picked:
            return 0
        sets = ", ".join(f"{column} = %s" for column, _ in picked)
        return await self._db.execute(template.replace("{sets}", sets),
                                      [_bind(column, value) for column, value in picked] + [self.org_id, row_id])


# ---- row shaping ----------------------------------------------------------------------------


def _row_entity(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    out["updated_at"] = to_epoch(out.get("updated_at"))
    return out


def _row_signal(row: dict[str, Any] | None) -> dict[str, Any]:
    """DDL columns -> the wire keys `schemas/ops.py::SignalOut` carries."""
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    out["kind"] = out.get("signal_kind") or out.get("kind") or ""
    out["excerpt"] = out.get("body") or out.get("excerpt") or ""
    out["detected_at"] = to_epoch(out.get("occurred_at"))
    out["collected_at"] = to_epoch(out.get("collected_at"))
    return out


def _row_competitor(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    out["watch_reason"] = out.get("notes")
    out["created_at"] = to_epoch(out.get("created_at"))
    out["last_seen_at"] = to_epoch(out.get("last_seen_at"))
    return out


def _row_segment(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    criteria = out.get("criteria")
    if isinstance(criteria, (bytes, bytearray)):
        criteria = criteria.decode("utf-8", "replace")
    try:
        parsed = json.loads(criteria) if isinstance(criteria, str) and criteria else {}
    except json.JSONDecodeError:
        parsed = {}
    parsed = parsed if isinstance(parsed, dict) else {}
    out["columns"] = parsed.get("columns") or []
    out["filters"] = parsed.get("filters") or {}
    # The wire's own sub-kind wins over the column's coarse one, so a `campaign` list still reads
    # back as a campaign and a `map` view as a map.
    out["kind"] = str(parsed.get("kind") or out.get("kind") or "")
    out["size"] = int(out.get("member_count") or 0)
    out["created_at"] = to_epoch(out.get("created_at"))
    return out


def _row_session(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    out["state"] = out.get("status")
    out["profile_label"] = out.get("account_label")
    out["proxy_bound"] = bool(out.get("proxy_iv") or out.get("proxy_blob") or out.get("proxy_sticky_hash"))
    out["last_used_at"] = to_epoch(out.get("last_ok_at"))
    out["sticky_until"] = to_epoch(out.get("sticky_until"))
    out["updated_at"] = to_epoch(out.get("updated_at"))
    sealed = out.pop("proxy_iv", None)
    ct = out.pop("proxy_blob", None)
    tag = out.pop("proxy_tag", None)
    out["sealed"] = ({"v": "1", "iv": _b64(sealed), "data": _b64(ct), "tag": _b64(tag)}
                     if sealed and ct and tag else {})
    return out


def _row_tap(row: dict[str, Any] | None) -> dict[str, Any]:
    """The wire keeps `action`/`lane`/`body_hash`; the DDL has `operation`/`body_sha256` and no
    lane, body, size, note or requester column at all (SCHEMA GAPS in the report).

    `status` is passed through unchanged on purpose: the DDL's `chk_tap_status` vocabulary
    (`staged|approved|consumed|expired|rejected`) is the wire vocabulary `TapOut` declares, and
    every other lane in the codebase compares a tap row against those words. The `pending` alias
    exists only on the *query parameter* of the list route, where `_TAP_STATUS` maps it.
    """
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    operation = str(out.get("operation") or "")
    out["action"] = operation
    out["lane"] = operation.split(".", 1)[0] if operation else ""
    out["body_hash"] = out.get("body_sha256")
    out["status"] = out.get("status")
    out["decided_by"] = out.get("approved_by")
    out["requested_by"] = out.get("requested_by") or ""
    out["note"] = out.get("recipient_preview") or ""
    out["size"] = int(out.get("size") or 0)
    out["created_at"] = to_epoch(out.get("staged_at"))
    out["staged_at"] = out["created_at"]
    for column in ("expires_at", "consumed_at", "rejected_at"):
        out[column] = to_epoch(out.get(column))
    return out


def _row_enrichment_job(row: dict[str, Any]) -> dict[str, Any]:
    """`enrichment_jobs` -> the console row. `hop` is 1-based in the DDL and `EnrichmentStage` is
    0-based on the wire, so the ladder position is `hop - 1`, clamped to the four stages the
    console types."""
    return {
        "job_id": str(row.get("id") or ""),
        "entity_id": (str(row["entity_id"]) if row.get("entity_id") else None),
        "status": str(row.get("status") or "queued"),
        "stage": max(0, min(4, int(row.get("hop") or 1) - 1)),
        "ram_peak_mb": (int(row["ram_peak_mb"]) if row.get("ram_peak_mb") is not None else None),
        "started_at": to_epoch(row.get("started_at")),
        "finished_at": to_epoch(row.get("finished_at")),
        "error": (str(row["error_text"])[:280] if row.get("error_text") else None),
    }


def _encode_job_cursor(row: dict[str, Any]) -> str:
    """Opaque keyset cursor: millisecond timestamp + id, because a second-resolution cursor
    would skip every row in the same second that sorts after the page boundary."""
    stamp = _to_ms(row.get("created_at"))
    return base64.urlsafe_b64encode(f"{stamp}:{row.get('id')}".encode("utf-8")).decode("ascii").rstrip("=")


def _decode_job_cursor(cursor: str) -> tuple[datetime, str] | None:
    """Total: a malformed cursor is None (the caller answers 422), never an exception."""
    text = str(cursor or "")
    if not text or len(text) > 120:
        return None
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("ascii")
        stamp, sep, job_id = raw.partition(":")
        if not sep or not job_id or len(job_id) > 64:
            return None
        moment = epoch_to_dt(int(stamp))
        return (moment, job_id) if moment is not None else None
    except (ValueError, UnicodeDecodeError):
        return None


def _to_ms(value: Any) -> int:
    """Row timestamp -> epoch milliseconds without the second truncation `to_epoch` does."""
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(moment.timestamp() * 1000)
    return to_epoch(value) * 1000


def _day_key(value: Any) -> str:
    """A grouped DATE() value -> `YYYY-MM-DD`, or "" for a row with no day."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "")
    return text[:10] if len(text) >= 10 else ""


def _row_pack(row: dict[str, Any] | None) -> dict[str, Any]:
    """`industry_packs` -> the wire. The three JSON columns lose their `_json` suffix on the way out,
    because `icp` / `weights` / `lexicon` are what the console renders, and a row built from a request
    body (before the database has read it back) already carries those keys — hence the fallbacks."""
    if row is None:
        return None  # type: ignore[return-value]
    return {
        "id": str(row.get("id") or ""),
        "code": str(row.get("code") or ""),
        "label": str(row.get("label") or ""),
        "family": str(row.get("family") or "other"),
        "icp": _json_value(row.get("icp_json", row.get("icp"))),
        "weights": _json_weights(row.get("weights_json", row.get("weights"))),
        "lexicon": _json_value(row.get("lexicon_json", row.get("lexicon"))),
        "is_default": bool(row.get("is_default")),
        "enabled": bool(row.get("enabled", 1)),
        "notes": _text(row.get("notes")),
        "playbook_count": int(row.get("playbook_count") or 0),
        "created_at": to_epoch(row.get("created_at")),
        "updated_at": to_epoch(row.get("updated_at")),
    }


def _row_playbook(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    return {
        "id": str(row.get("id") or ""),
        "pack_id": str(row.get("pack_id") or ""),
        "pack_code": str(row.get("pack_code") or ""),
        "platform": str(row.get("platform") or ""),
        "signal_kind": str(row.get("signal_kind") or row.get("kind") or ""),
        "selector_text": _text(row.get("selector_text")),
        "params": _json_value(row.get("params_json", row.get("params"))),
        "tier_policy": str(row.get("tier_policy") or "auto"),
        "enabled": bool(row.get("enabled", 1)),
        "weight": int(row.get("weight") or 0),
        "poll_interval_minutes": int(row.get("poll_interval_minutes") or 0),
        "daily_entity_cap": int(row.get("daily_entity_cap") or 0),
        "yield_7d": int(row.get("yield_7d") or 0),
        "last_yield_at": to_epoch(row.get("last_yield_at")),
        "review_state": str(row.get("review_state") or "active"),
        # NULL is the honest answer and the useful one: the switch exists but has never been
        # materialised into `signal_rules`, so nothing is collecting on it yet.
        "rule_id": str(row["rule_id"]) if row.get("rule_id") else None,
        "created_at": to_epoch(row.get("created_at")),
        "updated_at": to_epoch(row.get("updated_at")),
    }


def _row_rule(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    criteria = _json_value(row.get("criteria"))
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "platform": str(row.get("platform") or ""),
        "signal_kind": str(row.get("signal_kind") or ""),
        "query_text": _text(row.get("query_text")),
        "criteria": criteria if isinstance(criteria, dict) else None,
        "enabled": bool(row.get("enabled", 1)),
        "poll_interval_minutes": int(row.get("poll_interval_minutes") or 0),
        "last_run_at": to_epoch(row.get("last_run_at")),
    }


def _row_field(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    return {
        "id": str(row.get("id") or ""),
        "code": str(row.get("code") or ""),
        "label": str(row.get("label") or ""),
        "value_type": str(row.get("value_type") or "text"),
        "options": _json_list(row.get("options_json", row.get("options"))),
        "section": str(row.get("section") or "general"),
        "required_for_stage": str(row["required_for_stage"]) if row.get("required_for_stage") else None,
        "searchable": bool(row.get("searchable")),
        "position": int(row.get("position") or 0),
        "enabled": bool(row.get("enabled", 1)),
        "created_at": to_epoch(row.get("created_at")),
        "updated_at": to_epoch(row.get("updated_at")),
    }


def _row_target(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return None  # type: ignore[return-value]
    return {
        "id": str(row.get("id") or ""),
        "platform": str(row.get("platform") or ""),
        "handle": str(row.get("handle") or ""),
        "entity_id": str(row["entity_id"]) if row.get("entity_id") else None,
        "profile_url": str(row["profile_url"]) if row.get("profile_url") else None,
        "display_name": _text(row.get("display_name")),
        "target_kind": str(row.get("target_kind") or "competitor"),
        "capture_tier": str(row.get("capture_tier") or "t1"),
        "watch_state": str(row.get("watch_state") or "watching"),
        "priority": int(row.get("priority") or 0),
        # The four keys below are the collector's own telemetry, read-only on every path in this lane.
        "last_status": str(row["last_status"]) if row.get("last_status") else None,
        "last_error_code": str(row["last_error_code"]) if row.get("last_error_code") else None,
        "last_captured_at": to_epoch(row.get("last_captured_at")),
        "next_capture_at": to_epoch(row.get("next_capture_at")),
        "consecutive_failures": int(row.get("consecutive_failures") or 0),
        "created_at": to_epoch(row.get("created_at")),
        "updated_at": to_epoch(row.get("updated_at")),
    }


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _json_value(value: Any) -> Any:
    """A JSON column back to python. The driver hands these over as text, and a column MariaDB
    accepted is JSON_VALID by CHECK, so a parse failure here means a row older than the constraint —
    which is reported as absent rather than half-read."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None
    return value


def _json_list(value: Any) -> list[str] | None:
    data = _json_value(value)
    if data is None:
        return None
    if not isinstance(data, list):
        return [str(x) for x in data] if isinstance(data, dict) else None
    return [str(x) for x in data]


def _json_weights(value: Any) -> dict[str, int] | None:
    """`weights_json` is `{signal_kind: points}` and the response model says `dict[str, int]`. A row
    seeded with a non-numeric weight must not turn a read into a 500, so that pair is dropped and the
    rest of the pack still renders."""
    data = _json_value(value)
    if not isinstance(data, dict):
        return None
    out: dict[str, int] = {}
    for key, raw in data.items():
        if isinstance(raw, bool):
            continue
        if isinstance(raw, int):
            out[str(key)] = raw
            continue
        if isinstance(raw, float):
            if raw.is_integer():
                out[str(key)] = int(raw)
            continue
        try:
            out[str(key)] = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
    return out


def _bind(column: str, value: Any) -> Any:
    """A python value to a bind value for one known column: JSON goes out as text, bool as 0/1, so
    the driver is never left guessing how a dict or a `True` becomes a SQL literal."""
    if isinstance(value, bool):
        return int(value)
    if column in _JSON_COLUMNS and value is not None and not isinstance(value, (str, bytes, bytearray)):
        return json.dumps(value, separators=(",", ":"), default=str)
    return value


def _day_epoch(value: Any) -> int:
    """A `DATE()` result to the epoch of its UTC midnight. `to_epoch` handles datetimes, and a DATE
    column is a `datetime.date`, which is not one — so a plain day is converted here rather than
    silently reported as 0."""
    if isinstance(value, datetime):
        return to_epoch(value)
    if isinstance(value, date):
        return int(datetime(value.year, value.month, value.day, tzinfo=timezone.utc).timestamp())
    text = str(value or "")[:10]
    try:
        return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return to_epoch(value)


# `chk_*` and friends reach the client as error 4025 (MariaDB) or 3819 (MySQL) inside an OperationalError,
# which is a 500 unless something translates it. The bounds in `schemas/industry.py` already reproduce
# every CHECK, so this is the second lock — for the refusals a body cannot express: a unique key that
# collided with a row created between two requests, a foreign key to something just deleted, a value
# that only becomes invalid when combined with the stored one.
_CHECK_REFUSALS = frozenset({3819, 4025})
_DUPLICATE_REFUSALS = frozenset({1062})
_FOREIGN_REFUSALS = frozenset({1452, 1451})
_VALUE_REFUSALS = frozenset({1366, 1406, 1048, 1264, 1265})


def _ddl_refusal(exc: BaseException, *, field: str, constraint: str, hint: str) -> ApiError:
    """Return the 4xx that names the offending field, or re-raise: an outage is not a validation error."""
    code = _errno(exc)
    details = {"field": field, "constraint": constraint}
    if code in _CHECK_REFUSALS:
        return ApiError(422, ErrorCode.INVALID_BODY, f"{field} is not acceptable: {hint}", details=details)
    if code in _DUPLICATE_REFUSALS:
        return ApiError(409, ErrorCode.CONFLICT, f"{field} is already there: {hint}", details=details)
    if code in _FOREIGN_REFUSALS:
        return ApiError(422, ErrorCode.INVALID_BODY, f"{field} points at nothing in this workspace: {hint}",
                        details=details)
    if code in _VALUE_REFUSALS:
        return ApiError(422, ErrorCode.INVALID_BODY, f"{field} cannot be stored as given: {hint}",
                        details=details)
    raise exc


def _errno(exc: BaseException) -> int:
    args = getattr(exc, "args", ())
    return int(args[0]) if args and isinstance(args[0], int) else 0


def _b64(value: Any) -> str:
    import base64

    raw = bytes(value) if isinstance(value, (bytes, bytearray)) else str(value).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def _role(value: Any) -> str:
    text = str(value or "consumer")
    return text if text in ("consumer", "competitor", "bot", "suppressed") else "consumer"


def _watch_kind(row: dict[str, Any], domain: str | None, handle: str | None) -> str:
    kind = str(row.get("watch_kind") or row.get("kind") or "").lower()
    if kind in ("domain", "handle", "profile", "hashtag"):
        return kind
    return "domain" if domain else ("handle" if handle else "name")


def _dedupe(row: dict[str, Any]) -> str:
    seed = "|".join(str(row.get(k) or "").strip().lower() for k in ("name", "phone", "email", "company"))
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _body_of(row: dict[str, Any]) -> str:
    body = row.get("body")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body).decode("utf-8", "replace")
    if isinstance(body, str):
        return body
    return json.dumps(body if body is not None else {}, separators=(",", ":"), default=str, sort_keys=True)


def _digest(value: Any) -> str:
    """`taps.body_sha256` is CHAR(64): a caller that already hashed gets its digest, a caller that
    handed us the body gets the digest of exactly the bytes the executor will re-check."""
    text = str(value or "")
    if len(text) == 64 and all(c in "0123456789abcdefABCDEF" for c in text):
        return text.lower()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _operation(row: dict[str, Any]) -> str:
    """`taps.operation` is the one column that says what will happen; the wire's `action` and the
    `lane` the console filters on are both folded into it (`email.send` reads back as lane
    `email`, action `email.send`)."""
    action = str(row.get("action") or row.get("operation") or "operation.perform")[:64]
    if "." in action:
        return action
    lane = str(row.get("lane") or "").strip().lower()
    return f"{lane}.{action}"[:64] if lane else action


def _tap_method(value: Any) -> str:
    """`chk_taps_method` is POST/PATCH/PUT/DELETE — a tap is a mutation, so a GET can never be
    staged and then executed. Anything else is refused rather than defaulted, because defaulting a
    read to a write is how a tap ends up sending something nobody approved."""
    text = str(value or "POST").upper()
    if text not in ("POST", "PATCH", "PUT", "DELETE"):
        raise ValueError(f"taps.method has no value {value!r}")
    return text


def _date(value: Any) -> str:
    """`daily_counters.counter_date` is a DATE and a PK member: the app computes the IST day and
    binds it as a plain `YYYY-MM-DD`, never as an instant."""
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    text = str(value or "")[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return datetime.now().strftime("%Y-%m-%d")


def _loads(text: str) -> Any:
    return json.loads(text)


def _uid() -> str:
    from app.core.security import new_id

    return new_id()


def _entity_filters(filters: dict[str, Any], params: list[Any], *, count: bool = False) -> tuple[str, list[Any]]:
    if count:
        sql, out = COUNT_SEARCH, list(params)
    else:
        sql, out = SELECT_SEARCH, list(params)
    if filters.get("entity_role"):
        sql += " AND entity_role = %s"
        out.append(str(filters["entity_role"])[:20])
    if filters.get("min_score") is not None:
        sql += " AND consumer_score >= %s"
        out.append(int(filters["min_score"]))
    if filters.get("enrichment_stage") is not None:
        sql += " AND enrichment_stage = %s"
        out.append(int(filters["enrichment_stage"]))
    if filters.get("crm_stage"):
        sql += " AND crm_stage = %s"
        out.append(str(filters["crm_stage"])[:40])
    if filters.get("pin"):
        sql += " AND pin_code = %s"
        out.append(str(filters["pin"])[:6])
    term = str(filters.get("q") or "").strip()
    if term:
        # Fulltext on name/notes is the blueprint's index; LIKE is the fallback for short terms
        # that MATCH refuses. The pattern is built here, the value is bound.
        if len(term) >= 3:
            sql += " AND MATCH(name, notes) AGAINST (%s IN NATURAL LANGUAGE MODE)"
            out.append(term[:80])
        else:
            sql += " AND name LIKE %s"
            out.append("%" + term[:80].replace("%", "").replace("_", "") + "%")
    if count:
        return sql, out
    sql += " ORDER BY updated_at DESC"
    return sql, out


def _target_filters(filters: dict[str, Any], params: list[Any]) -> tuple[str, list[Any]]:
    """`footprint_targets` has no fulltext index, so the free-text half is a LIKE on the two
    human-readable columns. Both the columns and the ordering below are this file's constants — the
    only thing from the request is the bound value."""
    sql, out = TARGET_SELECT, list(params)
    if filters.get("platform"):
        sql += " AND platform = %s"
        out.append(str(filters["platform"])[:32])
    if filters.get("watch_state"):
        sql += " AND watch_state = %s"
        out.append(str(filters["watch_state"])[:16])
    if filters.get("target_kind"):
        sql += " AND target_kind = %s"
        out.append(str(filters["target_kind"])[:16])
    if filters.get("entity_id"):
        sql += " AND entity_id = %s"
        out.append(str(filters["entity_id"])[:36])
    # `handle` is an ascii column, so a non-ascii term is dropped rather than bound: it could not
    # match any stored handle, and letting it through risks a charset refusal in place of a list.
    term = "".join(c for c in str(filters.get("q") or "").strip()[:80] if c.isascii() and not c.isspace())
    if term:
        like = term.replace("%", "").replace("_", "")
        sql += " AND (handle LIKE %s OR display_name LIKE %s)"
        out.append("%" + like + "%")
        out.append("%" + like + "%")
    limit = max(1, min(int(filters.get("limit") or 200), 500))
    offset = max(0, int(filters.get("offset") or 0))
    sql += f" ORDER BY priority DESC, platform, handle LIMIT {limit} OFFSET {offset}"
    return sql, out
