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
    conn.executescript(_ATS_DDL + _WORKDAY_DDL + _META_DDL)
    for table in (ATS_TABLE, WORKDAY_TABLE):
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN etag TEXT DEFAULT NULL")
        except sqlite3.OperationalError:
            pass  # column already exists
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
