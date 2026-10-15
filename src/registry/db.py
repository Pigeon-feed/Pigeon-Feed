"""SQLite connection + schema for the board registry.

stdlib `sqlite3`, WAL mode, one cached connection. SQLite is single-writer, so a
process-wide RLock serializes ALL access (reads too) — the registry is touched only
by the scheduler's board ticks (get_due_boards before a fetch pool, record_board_results
after), so contention is nil. The pool's fetch threads do NETWORK I/O, never DB.

Timestamps are Unix epoch seconds (INTEGER) so `next_poll_at <= :now` is a plain,
indexable comparison.
"""
import os
import sqlite3
import threading
import time

from src.config import Config, logger

ATS_TABLE = "ats_boards"
WORKDAY_TABLE = "workday_boards"

_conn = None
_lock = threading.RLock()   # reentrant: connect() re-enters under callers that hold it

_ATS_DDL = """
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
  fetch_outcome TEXT,
  failure_kind  TEXT,
  health_state  TEXT NOT NULL DEFAULT 'closed',
  last_success_at INTEGER,
  retry_after_at INTEGER,
  validator_scope TEXT,
  classification_version TEXT,
  snapshot_fingerprint TEXT,
  recovery_pending INTEGER NOT NULL DEFAULT 0,
  first_observed_at INTEGER,
  lease_owner   TEXT,
  lease_until   INTEGER,
  zappy_frontier_ms INTEGER,
  zappy_frontier_id TEXT,
  next_poll_at  INTEGER NOT NULL DEFAULT 0,
  added_at      INTEGER,
  source        TEXT
);
CREATE INDEX IF NOT EXISTS ix_ats_due ON ats_boards (is_active, next_poll_at);
"""

_WORKDAY_DDL = """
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
  fetch_outcome TEXT,
  failure_kind  TEXT,
  health_state  TEXT NOT NULL DEFAULT 'closed',
  last_success_at INTEGER,
  retry_after_at INTEGER,
  validator_scope TEXT,
  classification_version TEXT,
  snapshot_fingerprint TEXT,
  recovery_pending INTEGER NOT NULL DEFAULT 0,
  first_observed_at INTEGER,
  lease_owner   TEXT,
  lease_until   INTEGER,
  next_poll_at  INTEGER NOT NULL DEFAULT 0,
  added_at      INTEGER,
  source        TEXT
);
CREATE INDEX IF NOT EXISTS ix_wd_due ON workday_boards (is_active, next_poll_at);
"""

# Small key/value store for registry housekeeping (e.g. the last-reconciled catalog
# fingerprint, so reconcile can skip the heavy diff when Mongo is unchanged).
_META_DDL = """
CREATE TABLE IF NOT EXISTS registry_meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);
"""

_MAINTENANCE_DDL = """
CREATE TABLE IF NOT EXISTS maintenance_tasks (
  task_name TEXT PRIMARY KEY,
  schedule_version TEXT NOT NULL,
  interval_seconds INTEGER NOT NULL,
  priority INTEGER NOT NULL DEFAULT 100,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_success_at INTEGER,
  last_scheduled_due_at INTEGER,
  next_due_at INTEGER NOT NULL,
  last_started_at INTEGER,
  last_finished_at INTEGER,
  last_outcome TEXT,
  last_error_code TEXT,
  retry_not_before INTEGER,
  failure_count INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_token TEXT,
  lease_until INTEGER,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_maintenance_due
  ON maintenance_tasks(enabled,next_due_at,retry_not_before,priority);
"""

# ---------------------------------------------------------------------------
# Listing sources (aggregators): a work QUEUE + a seen-URL CACHE.
#
# These two tables are deliberately SOURCE-AGNOSTIC. An aggregator has the same shape
# whatever the platform: some fetch (a listing page, a search query, a skill slug) returns a
# set of job URLs, and most of those URLs are ones we already processed on the last pass.
# Niche (Unstop/Cutshort/Internshala) is the first adopter, but JobSpy (work unit = one
# term x location query) and other paginated sources (work unit = one listing page) fit
# without a schema change -- adopting one is seeding rows, not a migration.
#
# Why this exists at all: the previous design walked every listing to exhaustion on a 2h
# tick, re-parsed ~35k cards it had already seen, and re-upserted them into Atlas where
# `$setOnInsert` made every write a no-op. Measured: 115.6 ms to fully parse a 50-card page
# vs 3.1 ms to pull just its URLs -- 86 seconds of CPU per sweep, in a burst, on a 3-worker
# pool shared with delivery. The cache turns that into "parse only what is new"; the queue
# turns the burst into a flat trickle.
# ---------------------------------------------------------------------------

# One row per unit of work. `next_poll_at` is the durable schedule, exactly as it is for
# boards -- so a dropped scheduler tick costs nothing, the unit is simply picked up by the
# next one. `poll_tier` is EARNED from `new_rows` (see listing_tiers.py), not configured:
# a page that keeps producing unseen URLs is promoted, a dead page decays to the floor.
_LISTING_TARGETS_DDL = """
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
  added_at      INTEGER,
  vocabulary_version TEXT,
  target_state  TEXT NOT NULL DEFAULT 'established',
  query_kind    TEXT,
  canonical_role_id TEXT
  ,provider      TEXT
  ,fetch_outcome TEXT
  ,failure_kind  TEXT
  ,health_state  TEXT NOT NULL DEFAULT 'closed'
  ,last_success_at INTEGER
  ,coverage_watermark_at INTEGER
  ,retry_after_at INTEGER
  ,catalog_generation INTEGER NOT NULL DEFAULT 0
  ,delivery_enabled INTEGER NOT NULL DEFAULT 1
  ,lease_owner TEXT
  ,lease_until INTEGER
);
CREATE INDEX IF NOT EXISTS ix_listing_due ON listing_targets (is_active, next_poll_at);
CREATE INDEX IF NOT EXISTS ix_listing_src ON listing_targets (source, kind, slug, page);
"""

_HEALTH_DDL = """
CREATE TABLE IF NOT EXISTS health_scopes (
  scope_type TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'closed',
  cooldown_until INTEGER,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  half_open_lease_until INTEGER,
  token_balance REAL,
  token_refill_at INTEGER,
  last_request_start_at INTEGER,
  reason_code TEXT,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (scope_type, scope_id)
);
CREATE INDEX IF NOT EXISTS ix_health_cooldown
  ON health_scopes (scope_type, state, cooldown_until);

-- A token balance alone cannot enforce an exact rolling-hour request contract: a full bucket
-- at process start can spend one hour of allowance immediately and then refill another hour's
-- allowance during the same window.  This compact ledger is used only for scopes which declare
-- a hard rolling cap (phones and per-phone provider routes).  At most a few hundred rows exist
-- per scope and expired rows are deleted during the next claim.
CREATE TABLE IF NOT EXISTS rate_start_events (
  scope_type TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  started_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_rate_start_events_scope
  ON rate_start_events(scope_type,scope_id,started_at);

-- Provider verdicts arrive one durable work unit at a time.  Keep the latest bounded observation
-- per target so the provider breaker can evaluate distinct targets across dispatcher commits
-- instead of requiring several targets to finish in the same Python call.
CREATE TABLE IF NOT EXISTS provider_observations (
  provider TEXT NOT NULL,
  target_id TEXT NOT NULL,
  outcome TEXT NOT NULL,
  failure_kind TEXT,
  retry_after_at INTEGER,
  observed_at INTEGER NOT NULL,
  PRIMARY KEY(provider,target_id)
);
CREATE INDEX IF NOT EXISTS ix_provider_observations_recent
  ON provider_observations(provider,observed_at);

CREATE TABLE IF NOT EXISTS provider_catalogs (
  provider TEXT PRIMARY KEY,
  version TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  target_count INTEGER NOT NULL,
  generation INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active',
  rejection_reason TEXT,
  updated_at INTEGER NOT NULL
);
"""

_DETAIL_WORK_DDL = """
CREATE TABLE IF NOT EXISTS detail_work (
  work_key TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  source_listing_key TEXT NOT NULL,
  content_fingerprint TEXT NOT NULL,
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at INTEGER NOT NULL DEFAULT 0,
  lease_until INTEGER,
  last_error TEXT,
  last_retry_error TEXT,
  late_alerted_at INTEGER,
  completed_at INTEGER,
  deliverable_until_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_detail_work_due
  ON detail_work (provider, state, next_attempt_at, created_at);
CREATE TABLE IF NOT EXISTS detail_flow_samples (
  sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
  provider TEXT NOT NULL,
  recorded_at INTEGER NOT NULL,
  debts_created INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_detail_flow_recent
  ON detail_flow_samples (provider, recorded_at);
"""

_SCAN_DDL = """
CREATE TABLE IF NOT EXISTS scan_generations (
  generation_id TEXT PRIMARY KEY,
  root_target_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  scheduled_at INTEGER NOT NULL,
  deadline_at INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'active',
  pages_completed INTEGER NOT NULL DEFAULT 0,
  rows_seen INTEGER NOT NULL DEFAULT 0,
  new_rows INTEGER NOT NULL DEFAULT 0,
  terminal_reason TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_scan_active_root
  ON scan_generations(root_target_id) WHERE state='active';
CREATE INDEX IF NOT EXISTS ix_scan_generation_provider
  ON scan_generations(provider,state,scheduled_at);
CREATE INDEX IF NOT EXISTS ix_scan_generation_terminal_age
  ON scan_generations(state,updated_at);

CREATE TABLE IF NOT EXISTS scan_work (
  work_id TEXT PRIMARY KEY,
  generation_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  page_index INTEGER NOT NULL,
  continuation TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_until INTEGER,
  last_outcome TEXT,
  last_error TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(generation_id,page_index)
);
CREATE INDEX IF NOT EXISTS ix_scan_work_due
  ON scan_work(provider,state,next_attempt_at,created_at);
CREATE INDEX IF NOT EXISTS ix_scan_work_terminal_age
  ON scan_work(state,updated_at);
"""

_BOARD_SCAN_DDL = """
CREATE TABLE IF NOT EXISTS board_scan_generations (
  scan_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  board_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  board_payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active',
  scheduled_at INTEGER NOT NULL,
  deadline_at INTEGER NOT NULL,
  pages_completed INTEGER NOT NULL DEFAULT 0,
  rows_seen INTEGER NOT NULL DEFAULT 0,
  india_count INTEGER NOT NULL DEFAULT 0,
  total_reported INTEGER NOT NULL DEFAULT 0,
  newest_published INTEGER,
  snapshot_xor TEXT NOT NULL DEFAULT '0',
  terminal_reason TEXT,
  terminal_result TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_board_scan_active
  ON board_scan_generations(kind,board_id) WHERE state='active';
CREATE INDEX IF NOT EXISTS ix_board_scan_state
  ON board_scan_generations(kind,state,deadline_at);
CREATE INDEX IF NOT EXISTS ix_board_scan_terminal_age
  ON board_scan_generations(state,updated_at);

CREATE TABLE IF NOT EXISTS board_page_work (
  work_id TEXT PRIMARY KEY,
  scan_id TEXT NOT NULL,
  page_index INTEGER NOT NULL,
  continuation TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at INTEGER NOT NULL,
  lease_owner TEXT,
  lease_until INTEGER,
  last_outcome TEXT,
  last_error TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(scan_id,page_index)
);
CREATE INDEX IF NOT EXISTS ix_board_page_due
  ON board_page_work(state,next_attempt_at,created_at);
CREATE INDEX IF NOT EXISTS ix_board_page_terminal_age
  ON board_page_work(state,updated_at);
"""

# One row per job URL we have already processed. Keyed on md5(url) -- the SAME hash the
# pipeline uses for the Mongo `_id`, so the two agree by construction. URLs were verified
# stable across repeated fetches on all three platforms (identical sets, no query params,
# no session tokens), which is why a plain URL key beats hashing title+company: a field
# hash would require the full parse this cache exists to avoid.
#
# `resolved` + `payload` are for the TWO-STEP sources. Cutshort's listing carries no date at
# all -- it lives on the job's own page -- and a job with no date is permanently undeliverable
# (the freshness gate is `published_time >= cutoff`, which never matches null). Such a row is
# therefore held here, seen-but-unresolved, WITHOUT being ingested, until its detail GET lands.
#
# It has to be held rather than ingested-then-patched because `add_jobs` upserts with
# `$setOnInsert`: a document written with a null date would keep that null forever, so a date
# resolved on a later tick could never reach Mongo. `payload` is the parsed listing row,
# carried across ticks so the resolver can emit a complete job in one go without re-fetching
# the listing. Never mark resolved on failure, or a transient error writes the job off as
# undated permanently.
_SEEN_LISTINGS_DDL = """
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
"""


def _path():
    return getattr(Config, "REGISTRY_DB_PATH", "data/registry.db")


def connect():
    """Return the cached SQLite connection (opening + bootstrapping it on first use)."""
    global _conn
    with _lock:
        if _conn is None:
            path = _path()
            if path != ":memory:":
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
            _conn = sqlite3.connect(path, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA synchronous=NORMAL")
            _conn.execute("PRAGMA busy_timeout=5000")
            bootstrap_schema(_conn)
            logger.info("Registry SQLite ready", extra={
                "service": "Registry", "event_category": "initialization", "path": path})
        return _conn


def bootstrap_schema(conn=None):
    """Create the tables + indexes (idempotent) and migrate existing tables."""
    conn = conn or connect()
    conn.executescript(_ATS_DDL + _WORKDAY_DDL + _META_DDL + _MAINTENANCE_DDL
                       + _LISTING_TARGETS_DDL + _SEEN_LISTINGS_DDL + _HEALTH_DDL
                       + _DETAIL_WORK_DDL + _SCAN_DDL + _BOARD_SCAN_DDL)
    for table in (ATS_TABLE, WORKDAY_TABLE):
        for column, ddl in (
                ("etag", "TEXT DEFAULT NULL"),
                ("fetch_outcome", "TEXT"),
                ("failure_kind", "TEXT"),
                ("health_state", "TEXT NOT NULL DEFAULT 'closed'"),
                ("last_success_at", "INTEGER"),
                ("retry_after_at", "INTEGER"),
                ("validator_scope", "TEXT"),
                ("classification_version", "TEXT"),
                ("snapshot_fingerprint", "TEXT")):
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            except sqlite3.OperationalError:
                pass  # column already exists
    try:
        conn.execute("ALTER TABLE board_scan_generations ADD COLUMN terminal_result TEXT")
    except sqlite3.OperationalError:
        pass
    # Must run for BOTH board tables on every start.  becfa70 accidentally nested this loop
    # inside the `except` above, so an existing production registry never gained these
    # columns on ats_boards and the recovery query below failed at startup.
    for table in (ATS_TABLE, WORKDAY_TABLE):
        for column, ddl in (("recovery_pending", "INTEGER NOT NULL DEFAULT 0"),
                            ("first_observed_at", "INTEGER"),
                            ("lease_owner", "TEXT"),
                            ("lease_until", "INTEGER")):
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            except sqlite3.OperationalError:
                pass
        if table == ATS_TABLE:
            for column, ddl in (("zappy_frontier_ms", "INTEGER"),
                                ("zappy_frontier_id", "TEXT")):
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                except sqlite3.OperationalError:
                    pass
    # Added after seen_listings shipped, so an existing volume needs the column backfilled.
    try:
        conn.execute("ALTER TABLE seen_listings ADD COLUMN attempts INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute("ALTER TABLE detail_work ADD COLUMN deliverable_until_at INTEGER")
    except sqlite3.OperationalError:
        pass
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_detail_work_expiry "
        "ON detail_work(provider,state,deliverable_until_at) "
        "WHERE deliverable_until_at IS NOT NULL"
    )
    for column, ddl in (
            ("vocabulary_version", "TEXT"),
            ("target_state", "TEXT NOT NULL DEFAULT 'established'"),
            ("query_kind", "TEXT"),
            ("canonical_role_id", "TEXT"),
            ("provider", "TEXT"),
            ("fetch_outcome", "TEXT"),
            ("failure_kind", "TEXT"),
            ("health_state", "TEXT NOT NULL DEFAULT 'closed'"),
            ("last_success_at", "INTEGER"),
            ("coverage_watermark_at", "INTEGER"),
            ("retry_after_at", "INTEGER"),
            ("catalog_generation", "INTEGER NOT NULL DEFAULT 0"),
            ("delivery_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("lease_owner", "TEXT"),
            ("lease_until", "INTEGER")):
        try:
            conn.execute(f"ALTER TABLE listing_targets ADD COLUMN {column} {ddl}")
        except sqlite3.OperationalError:
            pass
    # Provider identity was implicit before this migration.  Backfill once without changing
    # cadence/history: JobSpy stores its platform in `kind`; native aggregators use `source`.
    conn.execute(
        "UPDATE listing_targets SET provider="
        "CASE WHEN source='jobspy' THEN kind ELSE source END "
        "WHERE provider IS NULL OR provider=''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_listing_provider_due "
        "ON listing_targets (provider, is_active, next_poll_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_listing_lease_due "
        "ON listing_targets (provider, is_active, lease_until, next_poll_at)"
    )
    # Old fetch failures were allowed to retire catalog members.  Catalog membership now owns
    # is_active; revive only those rows whose recorded reason was a fetch error.
    for table in (ATS_TABLE, WORKDAY_TABLE):
        conn.execute(
            f"UPDATE {table} SET is_active=1, health_state='open', "
            "fetch_outcome='failed', failure_kind=COALESCE(failure_kind,'transient') "
            "WHERE is_active=0 AND last_status='error'"
        )
    # A classification-contract change needs one real observation. Release those first visits
    # at exactly 1,800/hour (one every two seconds), not as an all-at-once startup wave.
    # Vendors (ATS) / hosts (Workday) are interleaved across the window, as in cold recovery:
    # `ORDER BY id` alone put every Ashby board first and made the other vendors wait hours.
    from src.registry.contracts import INDIA_CLASSIFICATION_VERSION
    recovery_now = int(time.time())
    for table, group_column in ((ATS_TABLE, "ats"), (WORKDAY_TABLE, "host")):
        pending = conn.execute(
            f"SELECT id, LOWER(COALESCE({group_column},'')) FROM {table} "
            "WHERE is_active=1 AND recovery_pending=0 "
            "AND COALESCE(classification_version,'')!=? ORDER BY id",
            (INDIA_CLASSIFICATION_VERSION,),
        ).fetchall()
        sizes = {}
        for _id, group in pending:
            sizes[group] = sizes.get(group, 0) + 1
        window = len(pending) * 2
        seen = {}
        for board_id, group in pending:
            position = seen.get(group, 0)
            seen[group] = position + 1
            conn.execute(
                f"UPDATE {table} SET recovery_pending=1, etag=NULL, validator_scope=NULL, "
                "next_poll_at=? WHERE id=?",
                (recovery_now + int(window * position / sizes[group]), board_id),
            )
    conn.commit()


def reset():
    """Test hook: close + drop the cached connection so the next connect() re-opens
    (e.g. after monkeypatching REGISTRY_DB_PATH to a temp file)."""
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
        _conn = None
