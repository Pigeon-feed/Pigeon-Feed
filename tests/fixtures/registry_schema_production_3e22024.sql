-- Registry schema exactly as shipped on origin/production (3e22024, 2026-08-28).
-- Used to prove the current bootstrap upgrades a live production registry.db.

-- _ATS_DDL
CREATE TABLE IF NOT EXISTS ats_boards (
  id            TEXT PRIMARY KEY,
  ats           TEXT NOT NULL,
  slug          TEXT NOT NULL,
  company_name  TEXT,
  board_url     TEXT,
  total_count   INTEGER DEFAULT 0,
  india_count   INTEGER DEFAULT 0,
  has_india     INTEGER DEFAULT 0,
  is_blocked    INTEGER DEFAULT 0,
  is_active     INTEGER DEFAULT 1,
  last_india_seen      INTEGER,
  last_checked_at      INTEGER,
  last_status          TEXT,
  consecutive_failures INTEGER DEFAULT 0,
  probation_checks     INTEGER DEFAULT 0,
  poll_tier     TEXT DEFAULT 'new',
  etag          TEXT DEFAULT NULL,
  next_poll_at  INTEGER NOT NULL DEFAULT 0,
  added_at      INTEGER,
  source        TEXT
);
CREATE INDEX IF NOT EXISTS ix_ats_due ON ats_boards (is_active, next_poll_at);

-- _WORKDAY_DDL
CREATE TABLE IF NOT EXISTS workday_boards (
  id            TEXT PRIMARY KEY,
  host          TEXT NOT NULL,
  tenant        TEXT NOT NULL,
  site          TEXT NOT NULL,
  company_name  TEXT,
  total_count   INTEGER DEFAULT 0,
  india_count   INTEGER DEFAULT 0,
  has_india     INTEGER DEFAULT 0,
  is_blocked    INTEGER DEFAULT 0,
  is_active     INTEGER DEFAULT 1,
  last_india_seen      INTEGER,
  last_checked_at      INTEGER,
  last_status          TEXT,
  consecutive_failures INTEGER DEFAULT 0,
  probation_checks     INTEGER DEFAULT 0,
  poll_tier     TEXT DEFAULT 'new',
  etag          TEXT DEFAULT NULL,
  next_poll_at  INTEGER NOT NULL DEFAULT 0,
  added_at      INTEGER,
  source        TEXT
);
CREATE INDEX IF NOT EXISTS ix_wd_due ON workday_boards (is_active, next_poll_at);

-- _META_DDL
CREATE TABLE IF NOT EXISTS registry_meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- _LISTING_TARGETS_DDL
CREATE TABLE IF NOT EXISTS listing_targets (
  id            TEXT PRIMARY KEY,
  source        TEXT NOT NULL,
  kind          TEXT NOT NULL,
  slug          TEXT NOT NULL DEFAULT '',
  page          INTEGER NOT NULL DEFAULT 1,
  poll_tier     TEXT NOT NULL DEFAULT 'fast',
  -- The slowest queue this target may ever decay to. Set at seed time from whether the
  -- source is recency-ORDERED: an unsorted index puts new jobs on any page, so every page
  -- of it must keep sweeping at the freshness target ('fast'), while a recency-ordered
  -- listing may let its deep pages fall to 'floor'. See listing_tiers.py.
  floor_tier    TEXT NOT NULL DEFAULT 'floor',
  next_poll_at  INTEGER NOT NULL DEFAULT 0,
  last_checked_at      INTEGER,
  last_status          TEXT,
  consecutive_failures INTEGER DEFAULT 0,
  is_active     INTEGER DEFAULT 1,
  rows_seen     INTEGER DEFAULT 0,
  new_rows      INTEGER DEFAULT 0,
  total_new     INTEGER DEFAULT 0,
  visits        INTEGER DEFAULT 0,
  added_at      INTEGER
);
CREATE INDEX IF NOT EXISTS ix_listing_due ON listing_targets (is_active, next_poll_at);
CREATE INDEX IF NOT EXISTS ix_listing_src ON listing_targets (source, kind, slug, page);

-- _SEEN_LISTINGS_DDL
-- `attempts` exists because a row can be un-resolvable rather than merely unlucky, and the
-- two look identical from one fetch. A delisted Cutshort job does NOT 404: the site redirects
-- /job/<id> to a /jobs/<category> listing page and answers 200, which has no date on it. Such
-- a row would retry forever -- and since the queue is ordered oldest-first, a handful of them
-- sit permanently at the head and consume the entire per-tick detail budget, so no NEW job
-- ever gets dated and the source silently stops delivering. Counting attempts (and ordering by
-- them) means a stuck row can never starve live work.
CREATE TABLE IF NOT EXISTS seen_listings (
  url_hash    TEXT PRIMARY KEY,
  source      TEXT NOT NULL,
  url         TEXT,
  first_seen  INTEGER NOT NULL,
  last_seen   INTEGER NOT NULL,
  resolved    INTEGER DEFAULT 1,
  payload     TEXT,
  attempts    INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_seen_last ON seen_listings (last_seen);
CREATE INDEX IF NOT EXISTS ix_seen_unresolved
  ON seen_listings (source, resolved, attempts, first_seen);
