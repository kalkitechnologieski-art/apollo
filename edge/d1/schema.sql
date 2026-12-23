-- kalki-edge D1 schema
-- Apply with: npx wrangler d1 execute EDGE_DB --remote --file=./d1/schema.sql
-- (add --local for the wrangler dev database)

-- /go/<code> shortlinks ------------------------------------------------------
CREATE TABLE IF NOT EXISTS shortlinks (
  code          TEXT PRIMARY KEY,          -- [A-Za-z0-9_-]{4,32}, validated in the worker
  target_url    TEXT NOT NULL,             -- http(s) only
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at    TEXT,                     -- ISO datetime or NULL = never
  clicks        INTEGER NOT NULL DEFAULT 0,
  last_click_at TEXT,
  note          TEXT
);

CREATE INDEX IF NOT EXISTS idx_shortlinks_expires_at
  ON shortlinks (expires_at)
  WHERE expires_at IS NOT NULL;

-- Capture intake staging -----------------------------------------------------
-- Every Queue message lands here before the VPS ingest, so a VPS outage never
-- loses a submission. payload_json holds PII: purge rows on the retention job.
CREATE TABLE IF NOT EXISTS capture_staging (
  id           TEXT PRIMARY KEY,          -- submission id (UUID), dedupes at-least-once delivery
  form_id      TEXT NOT NULL,
  received_at  TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'forwarded', 'dry_run', 'failed', 'dead')),
  attempts     INTEGER NOT NULL DEFAULT 0,
  last_error   TEXT,                     -- HTTP status or reason, never response bodies
  forwarded_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_capture_staging_status_received
  ON capture_staging (status, received_at);

CREATE INDEX IF NOT EXISTS idx_capture_staging_form_received
  ON capture_staging (form_id, received_at);

