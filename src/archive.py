"""Listing archive: keep every job listing the feed fetches, as the source sent it.

The archive is a product of its own (founder, 2026-10-02): a complete corpus of job data for
later analytics and resale. So the rule is the opposite of the pipeline's: NOTHING is filtered
here. India or foreign, fresh or stale, blank fields or not -- whatever a source hands to our
code is archived. Cleaning happens later, when the data is used; that is not the feed's job.

ONE RULE, the same for every platform:

    hash = source + company + title + location + experience + description   (those present)
    stored in the last ARCHIVE_DEDUP_DAYS?  -> skip
    otherwise                               -> store the original item

That is all. There is no listing identity, no "changed" tracking and no "last seen" or "gone"
record: job ids and URLs are deliberately NOT part of the hash, because aggregators (LinkedIn,
Indeed, Naukri) re-list the same job under new ids and we could never keep such state accurate.
The source name is in the hash so the same text found on two platforms is kept twice (dedup
across platforms is cleaning). A list row or card without a description hashes on company +
title + location; when its detail page is fetched, the description makes a new hash, so the
fuller version is stored too.

One safety case: a row with no description and without both a company and a title (an RSS
entry is only a title and a link) has too little content to tell two jobs apart, and "Software
Engineer" from a hundred companies would be stored once. Such a row is hashed on the fallback
text its source gives (the link), or else on the whole item, so it is never discarded.

One cost case: on an HTML source, reading the fields off a card is the expensive part (measured
on Internshala: 115 ms for a 50-card page, against 3 ms for the links). Such a source passes the
link as the fallback and the item as a function; the function runs only for a card that is not
stored yet, so a page of known cards costs the 3 ms, not the 115.

Where rows come from: each source calls `batch(...)` at the point where it parses a response,
BEFORE any filter, and adds the vendor's original item (the JSON object, or the parsed card for
HTML sources). The pipeline's own verdict (new, stale, non-India) is not stored.

Flow (every step fail-open, guardrail 2 -- the archive can never cost the pipeline a job):

  1. `Batch.add` hashes the fields; every 50 rows, and when the batch closes, the hashes are
     checked against the SQLite `archive_hashes` table in one query.
  2. Rows not stored before are serialized ONCE and appended, as one gzip member, to
     `<ARCHIVE_DIR>/pending-v2/<date>/<hour>/<source>.jsonl.gz`, where <hour> is the first hour
     of the current file window (see below). Only after the write succeeds are their hashes
     remembered. Nothing waits in memory between calls, so a process crash cannot
     lose archived rows. If the write fails, the rows wait in a small retry buffer.
     If the hash table cannot be read, the rows are written anyway: a duplicate is better than
     a lost row.
  3. `upload_closed_files` (maintenance, every 5 minutes) uploads every file of a finished
     window to `<ARCHIVE_PREFIX>/dt=<date>/hour=<hour>/<source>.jsonl.gz` and deletes it
     locally. If uploads fail for hours an admin alert is sent; only above ARCHIVE_MAX_LOCAL_MB
     are the oldest finished files deleted, so the archive can never fill the disk.

File windows: a UTC day is cut into equal windows of ARCHIVE_FILE_HOURS (8: 00-08, 08-16,
16-24), and each source has ONE file per window -- three uploads per source per day instead of
24. Fewer, larger files compress better, are easier to read later, and use fewer of the free
tier's API requests. The cost is that rows wait on the server's disk for up to one window.

Concatenated gzip members are one valid gzip file, so a cut-short write damages at most the
last member. A window's file is only written while that window is current, and the window is
decided under the lock the uploader takes, so an uploaded file never gains rows afterwards.

Files left by archive version 1 (hourly, in `pending/`) are uploaded once under `archive/v1`,
so the two record formats never share a file or a prefix.

Record (version 2), one JSON line:
    {"v": 2, "fetched_at": ISO-8601, "source": board domain, "board": board id or null,
     "kind": "list" | "detail", "hash": content hash, "item": the item as the source sent it}

Reading it later needs no server, e.g. with DuckDB on a laptop:
    SELECT * FROM read_json('archive/v2/**/*.jsonl.gz', hive_partitioning = true)
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

from src.config import Config, logger

RECORD_VERSION = 2
_BATCH_ROWS = 50                    # rows per hash check / gzip member; bounds memory in streams

_write_lock = threading.Lock()      # one writer at a time; the uploader takes it too
_retry_lock = threading.Lock()
_retry: list = []                   # (source, [json lines], [hashes]) whose spool write failed
_retry_bytes = 0
_error_logged = False
_upload_failing_since = None
_upload_alerted_at = None


def enabled() -> bool:
    return bool(getattr(Config, "ARCHIVE_ENABLED", False))


# ---------------------------------------------------------------------------------- hashing
def content_hash(source, company, title, location, experience, description) -> bytes:
    """The one dedup key. Whitespace runs are collapsed so formatting noise is not a new job."""
    digest = hashlib.blake2b(digest_size=16)
    for tag, value in ((b"s", source), (b"c", company), (b"t", title), (b"l", location),
                       (b"e", experience), (b"d", description)):
        if value is None:
            continue
        text = " ".join(str(value).split())
        if not text:
            continue
        digest.update(tag)
        digest.update(text.encode("utf-8", "surrogatepass"))
        digest.update(b"\x1e")
    return digest.digest()


def _json_default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def _dumps(value) -> bytes:
    return json.dumps(value, default=_json_default, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8", "surrogatepass")


# ---------------------------------------------------------------------------------- recording
class _NoBatch:
    """Stand-in when the archive is off: every call is a no-op."""

    def add(self, item, **_fields):
        return None

    def flush(self):
        return None

    close = flush

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


_NO_BATCH = _NoBatch()


class Batch:
    """Rows of one fetched response. Use `with archive.batch(...) as b: b.add(item, ...)`."""

    def __init__(self, source, board, company, kind, now):
        self.source = str(source or "unknown")
        self.board = board
        self.company = company
        self.kind = kind
        self.now = now
        self.entries = []

    def add(self, item, *, title=None, company=None, location=None, experience=None,
            description=None, fallback=None):
        """Offer one fetched item with the fields that identify its content. Never raises.

        `item` may be a function returning the item; it is called only if the row is stored.
        """
        try:
            company = company or self.company
            if callable(item) and not (fallback or description or (title and company)):
                item = item()        # nothing else to hash: the item itself is needed now
            if description or (title and company):
                digest = content_hash(self.source, company, title, location, experience,
                                      description)
            else:
                # Too little content to tell two jobs apart (see the module doc): two different
                # weak rows must stay two rows, and neither is discarded.
                digest = hashlib.blake2b(
                    self.source.encode("utf-8", "surrogatepass") + b"\x1e"
                    + (str(fallback).encode("utf-8", "surrogatepass") if fallback
                       else _dumps(item)), digest_size=16).digest()
            self.entries.append((digest, item))
            if len(self.entries) >= _BATCH_ROWS:
                self.flush()
        except Exception as exc:
            _fail_open(self.kind, exc)

    def flush(self):
        entries, self.entries = self.entries, []
        if entries:
            _store(self, entries)

    close = flush

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.flush()                 # also after an error: keep what was fetched before it
        return False


def batch(source, *, board=None, company=None, kind="list", now=None):
    """Open a batch for the rows of one response. A no-op object when the archive is off."""
    if not enabled():
        return _NO_BATCH
    return Batch(source, board, company, kind, now or _utcnow())


def record(source, rows, *, fields=None, board=None, company=None, kind="list", now=None):
    """Archive the rows of one response. Never raises.

    The one call every source makes at the point where it parses a response, before any filter.
    `rows` yields the original items and `fields(item)` returns the content to hash (title,
    company, location, experience, description, fallback). If `fields` fails on an odd item,
    that item is still stored, hashed as a whole, and the rows after it are not lost.
    Without `fields`, `rows` yields (item, fields) pairs that the source built itself.
    """
    if not enabled():
        return
    try:
        with batch(source, board=board, company=company, kind=kind, now=now) as rows_batch:
            for row in rows:
                if fields is None:
                    item, values = row
                else:
                    item = row
                    try:
                        values = fields(item)
                    except Exception:
                        values = {}
                if item is not None:
                    rows_batch.add(item, **values)
    except Exception as exc:
        _fail_open(kind, exc)


def _count(stage, outcome, n=1):
    if n:
        try:
            from src import metrics
            metrics.archive_rows.labels(stage, outcome).inc(n)
        except Exception:
            pass


def _fail_open(stage, exc):
    global _error_logged
    _count(stage, "error")
    if not _error_logged:           # one stack trace per process; the metric counts the rest
        _error_logged = True
        logger.error("Listing archive failed (fail-open; pipeline unaffected)", exc_info=(
            type(exc), exc, exc.__traceback__), extra={
            "event": "archive_failed", "service": "Archive", "stage": stage,
            "error_type": type(exc).__name__})


def _listings():
    from src.database.db import Database
    return Database().listings


def _store(owner, entries):
    """Check, write, remember. Never raises."""
    started = time.thread_time()
    try:
        flush()                                          # earlier failed writes go first
        unique = {}
        for digest, item in entries:
            unique.setdefault(digest, item)              # same content twice in one page: once
        hashes = list(unique)
        try:
            unseen = _listings().archive_unseen(hashes, now=owner.now)
        except Exception as exc:
            _fail_open("check", exc)
            unseen = set(hashes)                         # cannot check: store, do not lose
        fresh = [digest for digest in hashes if digest in unseen]
        _count(owner.kind, "duplicate", len(entries) - len(fresh))
        if not fresh:
            return
        fetched_at = owner.now.isoformat()
        lines = [_dumps({"v": RECORD_VERSION, "fetched_at": fetched_at, "source": owner.source,
                         "board": owner.board, "kind": owner.kind, "hash": digest.hex(),
                         "item": unique[digest]() if callable(unique[digest])
                         else unique[digest]}) + b"\n" for digest in fresh]
        try:
            _write(owner.source, lines)
        except Exception as exc:
            _keep_for_retry(owner.source, lines, fresh)
            _fail_open("write", exc)
            return
        _remember(fresh, owner.now)
        _count(owner.kind, "written", len(fresh))
    except Exception as exc:
        _fail_open(owner.kind, exc)
    finally:
        try:
            from src import metrics
            metrics.archive_cpu_seconds.labels("record").inc(
                max(0.0, time.thread_time() - started))
        except Exception:
            pass


def _remember(hashes, now):
    try:
        _listings().archive_remember(hashes, now=now)
    except Exception as exc:
        _fail_open("remember", exc)     # worst case the rows are stored again: a duplicate


# ---------------------------------------------------------------------------------- spool
_WINDOW_HOURS = (1, 2, 3, 4, 6, 8, 12, 24)      # values that cut a day into equal windows
_V1_PREFIX = "archive/v1"


def _utcnow():
    return datetime.now(timezone.utc)


def _pending_root() -> Path:
    return Path(getattr(Config, "ARCHIVE_DIR", "data/archive")) / "pending-v2"


def _v1_root() -> Path:
    """Spool of archive version 1. Nothing writes here any more; it is emptied by one upload."""
    return Path(getattr(Config, "ARCHIVE_DIR", "data/archive")) / "pending"


def _window(now):
    """The file window `now` (UTC) falls in, as the folder names (date, first hour)."""
    hours = getattr(Config, "ARCHIVE_FILE_HOURS", 8)
    if hours not in _WINDOW_HOURS:
        hours = 8
    return now.strftime("%Y-%m-%d"), f"{now.hour - now.hour % hours:02d}"


def _safe(name) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "unknown"))[:80] or "unknown"


def _write(source, lines):
    """Append one gzip member to the current window's file for this source. Raises on failure."""
    packed = gzip.compress(b"".join(lines), compresslevel=6)
    with _write_lock:
        day, hour = _window(_utcnow())
        folder = _pending_root() / day / hour
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"{_safe(source)}.jsonl.gz", "ab") as handle:
            handle.write(packed)


def _keep_for_retry(source, lines, hashes):
    """Hold rows whose write failed (full disk, I/O error) so they are not lost."""
    global _retry_bytes
    size = sum(len(line) for line in lines)
    cap = int(float(getattr(Config, "ARCHIVE_RETRY_MAX_MB", 8)) * 1024 * 1024)
    lost = 0
    with _retry_lock:
        _retry.append((source, lines, hashes, size))
        _retry_bytes += size
        while _retry_bytes > cap and len(_retry) > 1:
            _, old_lines, _, old_size = _retry.pop(0)
            _retry_bytes -= old_size
            lost += len(old_lines)
    _count("write", "retry_kept", len(lines))
    if lost:
        _count("write", "lost", lost)
        logger.error("Archive retry buffer full; oldest rows dropped", extra={
            "event": "archive_rows_lost", "service": "Archive", "rows": lost})


def flush(*, now=None):
    """Write rows whose earlier spool write failed. Fail-open; returns the rows written."""
    global _retry_bytes
    if not _retry:
        return 0
    with _retry_lock:
        pending, _retry[:] = list(_retry), []
        _retry_bytes = 0
    written = 0
    for index, (source, lines, hashes, size) in enumerate(pending):
        try:
            _write(source, lines)
        except Exception:
            with _retry_lock:                       # still failing: keep the rest, in order
                rest = pending[index:]
                _retry[:0] = rest
                _retry_bytes += sum(item[3] for item in rest)
            break
        _remember(hashes, now or _utcnow())
        _count("write", "written", len(lines))
        written += len(lines)
    return written


def _closed_files(root, current):
    """Spool files of finished windows under `root`, oldest first, as (path, date, hour).

    `current` is the (date, hour) window still being written; None means every file is finished.
    """
    if not root.exists():
        return []
    found = []
    for day in sorted(p for p in root.iterdir() if p.is_dir()):
        for hour in sorted(p for p in day.iterdir() if p.is_dir()):
            if current is not None and (day.name, hour.name) >= current:
                continue
            for path in sorted(hour.glob("*.jsonl.gz")):
                found.append((path, day.name, hour.name))
    return found


def _finished(now):
    """Every spool file ready for upload, oldest first: (path, date, hour, prefix, version)."""
    prefix = str(getattr(Config, "ARCHIVE_PREFIX", "archive/v2")).strip("/")
    return ([(path, day, hour, _V1_PREFIX, 1)
             for path, day, hour in _closed_files(_v1_root(), None)]
            + [(path, day, hour, prefix, RECORD_VERSION)
               for path, day, hour in _closed_files(_pending_root(), _window(now))])


def _remove_empty_dirs(root):
    for day in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
        for hour in (p for p in day.iterdir() if p.is_dir()):
            if not any(hour.iterdir()):
                hour.rmdir()
        if not any(day.iterdir()):
            day.rmdir()


def _note_upload_health(failed, now, waiting_bytes):
    """Alert the admins when uploads have failed for ARCHIVE_UPLOAD_ALERT_HOURS: the spool is
    capped, so a long outage would otherwise end in deleted archive files."""
    global _upload_failing_since, _upload_alerted_at
    if not failed:
        _upload_failing_since = _upload_alerted_at = None
        return
    if _upload_failing_since is None:
        _upload_failing_since = now
        return
    limit = float(getattr(Config, "ARCHIVE_UPLOAD_ALERT_HOURS", 6)) * 3600
    since = (now - _upload_failing_since).total_seconds()
    if since < limit or (_upload_alerted_at is not None
                         and (now - _upload_alerted_at).total_seconds() < limit):
        return
    _upload_alerted_at = now
    try:
        from src.notifier.admin_alerts import try_admin_alert
        cap = getattr(Config, "ARCHIVE_MAX_LOCAL_MB", 2048)
        try_admin_alert(lambda client: client.send_api_critical_alert(
            "Listing archive uploads are failing",
            f"No archive file has uploaded for {since / 3600:.1f} h. "
            f"{waiting_bytes / 1048576:.0f} MB is waiting on the server; above {cap} MB the "
            f"oldest files are deleted.",
            "Check the bucket policy and the instance principal, then the feed logs for "
            "archive_upload_failed."))
    except Exception:
        pass


def upload_closed_files(*, now=None, max_files=100):
    """Upload finished windows, then enforce the local size cap. Maintenance entry point.

    Returns False only when something failed, so the maintenance lane records it; files that
    failed stay on disk and are retried on the next run.
    """
    from src import metrics, object_storage
    flush()
    with _write_lock:
        now = now or _utcnow()            # decided under the writer's lock (see module doc)
        closed = _finished(now)
    ok = True
    uploaded = 0
    if closed and object_storage.configured():
        for path, day, hour, prefix, version in closed[:max_files]:
            name = f"{prefix}/dt={day}/hour={hour}/{path.name}"
            try:
                object_storage.upload_file(
                    path, name, content_type="application/gzip",
                    metadata={"record-version": version, "format": "jsonl+gzip"})
            except Exception as exc:
                ok = False
                metrics.archive_files.labels("failed").inc()
                logger.warning("Archive upload failed; file kept for retry", extra={
                    "event": "archive_upload_failed", "service": "Archive",
                    "object_name": name, "error_type": type(exc).__name__,
                    "error": str(exc)[:300]})
                break          # a failure is usually systemic (auth, network): retry next run
            path.unlink(missing_ok=True)
            uploaded += 1
            metrics.archive_files.labels("uploaded").inc()
    # Size cap on what is left (finished windows only; the current one is still being written).
    remaining = [entry[0] for entry in _finished(now)]
    total = sum(p.stat().st_size for p in remaining if p.exists())
    _note_upload_health(not ok, now, total)
    cap = int(float(getattr(Config, "ARCHIVE_MAX_LOCAL_MB", 2048)) * 1024 * 1024)
    dropped = 0
    for path in remaining:
        if total <= cap:
            break
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        total -= size
        dropped += 1
    if dropped:
        ok = False
        metrics.archive_files.labels("dropped").inc(dropped)
        logger.error("Archive spool over its size cap; oldest files deleted", extra={
            "event": "archive_spool_dropped", "service": "Archive", "files": dropped,
            "cap_mb": getattr(Config, "ARCHIVE_MAX_LOCAL_MB", 2048)})
    try:
        waiting = 0
        for root in (_v1_root(), _pending_root()):
            if root.exists():
                _remove_empty_dirs(root)
                waiting += sum(p.stat().st_size for p in root.rglob("*.jsonl.gz"))
        if _v1_root().exists() and not any(_v1_root().iterdir()):
            _v1_root().rmdir()              # the version 1 spool is gone for good
        metrics.archive_local_bytes.set(waiting)
    except Exception:
        pass
    if uploaded:
        logger.info("Archive files uploaded", extra={
            "event": "archive_uploaded", "service": "Archive", "files": uploaded})
    return ok


def backup_listing_memory(*, now=None):
    """Copy the listing memory to Object Storage (maintenance, daily). Raises on failure."""
    from src import metrics, object_storage
    from src.database.db import Database
    if os.getenv("DEVELOPMENT_MODE") == "1":
        return True          # development never talks to Object Storage; nothing to back up
    now = now or _utcnow()
    store = Database().listings
    folder = Path(getattr(Config, "ARCHIVE_DIR", "data/archive")) / "backup"
    folder.mkdir(parents=True, exist_ok=True)
    snapshot = folder / "listings.db"
    packed = folder / "listings.db.gz"
    try:
        store.backup_to(snapshot)
        with open(snapshot, "rb") as src, gzip.open(packed, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        snapshot.unlink(missing_ok=True)
        prefix = str(getattr(Config, "LISTING_BACKUP_PREFIX", "backups/listing-memory")).strip("/")
        name = f"{prefix}/listings-{now.strftime('%Y-%m-%d')}.db.gz"
        object_storage.upload_file(packed, name, content_type="application/gzip",
                                   metadata={"source-path": os.path.basename(store.path)})
        metrics.listing_memory_last_backup.set(now.timestamp())
        logger.info("Listing memory backed up", extra={
            "event": "listing_memory_backup_complete", "service": "ListingMemory",
            "object_name": name, "bytes": packed.stat().st_size})
        return True
    finally:
        snapshot.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)
