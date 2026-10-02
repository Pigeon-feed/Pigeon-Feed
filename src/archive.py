"""Listing archive: keep every fetched listing -- India, foreign, stale, rejected -- off Atlas.

Atlas M0 cannot hold history and the OCI box's disk is small, so listings go to OCI Object Storage
as hourly gzip JSON Lines files, then (by hand) to an external SSD. Nothing on the server reads
them back: analysis happens on a laptop, e.g. with DuckDB:

    SELECT * FROM read_json('archive/v1/**/*.jsonl.gz', hive_partitioning = true)

Flow (every step fail-open, guardrail 2 -- the archive can never cost the pipeline a job):

  1. `record_raw_jobs` / `record_board_rows` first hash a few stable fields of each listing and
     skip it if a bounded in-process map (ARCHIVE_RECENT_KEYS) says that exact content was
     already archived -- no JSON, no SQLite. Only the rest become JSON lines in a small
     in-memory buffer (ARCHIVE_FLUSH_BYTES).
  2. `flush` drops listings whose content was already archived (listing memory `archive_seen`,
     re-snapshot at most every ARCHIVE_DEDUP_DAYS), writes the rest as ONE gzip member appended
     to `<ARCHIVE_DIR>/pending/<date>/<hour>/<source>.jsonl.gz`, and only then remembers them.
     Concatenated gzip members are one valid gzip file, so a crash can at most cut the last
     member short; every earlier member still reads.
  3. `upload_closed_files` (maintenance, every 5 minutes) uploads every file of a finished hour
     to `<ARCHIVE_PREFIX>/dt=<date>/hour=<hour>/<source>.jsonl.gz` and deletes it locally. If
     uploads keep failing, the oldest finished files are deleted above ARCHIVE_MAX_LOCAL_MB, so
     the archive can never fill the disk.

The file for an hour is only ever written while that hour is current, and the hour is decided
under the same lock the uploader takes. So an uploaded file never gains rows afterwards, and a
deterministic object name makes a repeated upload overwrite the same object with the same bytes.

Record shape (version 1):
    {"v": 1, "observed_at": ISO-8601, "stage": "ingest" | "ats_board" | "workday_board",
     "decision": why the feed kept or dropped it, "source": board domain,
     "listing_key": stable listing key or null, "job": the listing as fetched}
"""
from __future__ import annotations

import dataclasses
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

RECORD_VERSION = 1

_buffer_lock = threading.Lock()
_write_lock = threading.Lock()          # one writer at a time; the uploader takes it too
_buffer: list = []                       # (key, fingerprint, source, line_bytes)
_buffer_bytes = 0
_error_logged = False


def enabled() -> bool:
    return bool(getattr(Config, "ARCHIVE_ENABLED", False))


# ---------------------------------------------------------------------------------- records
def _json_default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def _compact(value, limit):
    """Drop empty values and cut long text, recursively."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            v = _compact(v, limit)
            if v is None or v == "" or v == [] or v == {}:
                continue
            out[str(k)] = v
        return out
    if isinstance(value, (list, tuple)):
        return [_compact(v, limit) for v in value]
    if isinstance(value, str) and len(value) > limit:
        return value[:limit]
    return value


# The fingerprint that decides "already archived" reads only these fields, in this order, and
# never serializes the row. Measured cause (2026-10-01): serializing EVERY fetched row -- including
# the thousands of foreign rows each Ashby/Lever board re-streams on every poll -- before the
# already-archived check was the archive's CPU cost. Fields that only say HOW the listing was found
# (search query, source tag, Workday's relative "Posted 2 Days Ago") are deliberately absent.
_RAW_FP_FIELDS = ("title", "company", "location", "raw_location", "url", "published",
                  "source_posted_value", "job_type", "work_mode", "experience",
                  "role_evidence_raw", "extra", "source_listing_id")
_ROW_FP_FIELDS = ("id", "title", "company", "location", "url", "published", "job_type",
                  "work_mode", "updated_at", "description", "descriptionPlain",
                  "descriptionHtml", "content", "external_path")


def _cheap_fingerprint(get, fields) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for name in fields:
        value = get(name)
        if value is None or value == "" or value == [] or value == {}:
            continue
        digest.update(name.encode("ascii"))
        digest.update(b"\x1f")
        digest.update(str(value).encode("utf-8", "replace"))
        digest.update(b"\x1e")
    return digest.digest()


# Bounded in-process memory of what was archived: {hash(key): first 8 fingerprint bytes}. An
# unchanged row costs one small hash and one dict lookup -- no JSON and no SQLite read. The durable
# `archive_seen` table stays the authority (after a restart, or for rows this map has evicted).
_recent: dict = {}


def _recent_key(key) -> int:
    return hash(key)


def _recent_hit(key, fp) -> bool:
    token = _recent_key(key)
    with _buffer_lock:
        value = _recent.get(token)
        if value is None or value != fp[:8]:
            return False
        del _recent[token]              # move to the young end: plain dicts keep insert order
        _recent[token] = value
        return True


def _recent_put(pairs) -> None:
    limit = max(0, int(getattr(Config, "ARCHIVE_RECENT_KEYS", 150_000)))
    with _buffer_lock:
        for key, fp in pairs:
            token = _recent_key(key)
            _recent.pop(token, None)
            _recent[token] = fp[:8]
        excess = len(_recent) - limit
        if excess > 0:
            for token in list(_recent.keys())[:excess]:
                del _recent[token]


def _url_key(url) -> str:
    return "url:" + hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()


def _append(key, fp, source, stage, decision, payload, now):
    global _buffer_bytes
    limit = int(getattr(Config, "ARCHIVE_MAX_TEXT_CHARS", 20000))
    payload = _compact(payload, limit)
    line = json.dumps({
        "v": RECORD_VERSION, "observed_at": now.isoformat(), "stage": stage,
        "decision": decision, "source": source or "unknown", "listing_key": key,
        "job": payload,
    }, default=_json_default, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
    with _buffer_lock:
        _buffer.append((str(key), fp, source or "unknown", line))
        _buffer_bytes += len(line)
        full = _buffer_bytes >= int(getattr(Config, "ARCHIVE_FLUSH_BYTES", 1024 * 1024))
    if full:
        flush(now=now)


def _count(stage, outcome, n=1):
    try:
        from src import metrics
        metrics.archive_rows.labels(stage, outcome).inc(n)
    except Exception:
        pass


_cpu = threading.local()           # CPU of flushes nested inside a record call, per thread


def _count_cpu(stage, seconds):
    """Thread CPU spent in the archive (feed_archive_cpu_seconds_total). Measurement only."""
    try:
        from src import metrics
        metrics.archive_cpu_seconds.labels(stage).inc(max(0.0, seconds))
    except Exception:
        pass


def _record_cpu(started, nested_before):
    # A record call can trigger a flush; that time is counted under "flush", not twice.
    nested = getattr(_cpu, "flush", 0.0) - nested_before
    _count_cpu("record", time.thread_time() - started - nested)


def _fail_open(stage, exc):
    global _error_logged
    _count(stage, "error")
    if not _error_logged:           # one stack trace per process; the metric counts the rest
        _error_logged = True
        logger.exception("Listing archive failed (fail-open; pipeline unaffected)", extra={
            "event": "archive_failed", "service": "Archive", "stage": stage,
            "error_type": type(exc).__name__})


def record_raw_jobs(entries, *, now=None):
    """Archive listings as the pipeline saw them. `entries`: [(RawJob, listing_key, decision)]."""
    if not enabled():
        return
    now = now or datetime.now(timezone.utc)
    cpu_started, nested_before = time.thread_time(), getattr(_cpu, "flush", 0.0)
    hits = 0
    try:
        for raw, key, decision in entries:
            key = str(key) if key else _url_key(getattr(raw, "url", ""))
            fp = _cheap_fingerprint(lambda name: getattr(raw, name, None), _RAW_FP_FIELDS)
            if _recent_hit(key, fp):
                hits += 1
                continue
            payload = dataclasses.asdict(raw) if dataclasses.is_dataclass(raw) else dict(
                vars(raw))
            payload = {k: v for k, v in payload.items() if not str(k).startswith("_")}
            _append(key, fp, getattr(raw, "source", None), "ingest", decision, payload, now)
    except Exception as exc:
        _fail_open("ingest", exc)
    finally:
        if hits:
            _count("ingest", "recent_hit", hits)
        _record_cpu(cpu_started, nested_before)


def record_board_rows(rows, *, stage, source, decision, now=None):
    """Archive rows an adapter drops before the pipeline (foreign, stale detail candidates).

    `rows`: [(listing_key, row_dict)] in the adapter's own normalized shape.
    """
    if not enabled():
        return
    now = now or datetime.now(timezone.utc)
    cpu_started, nested_before = time.thread_time(), getattr(_cpu, "flush", 0.0)
    hits = 0
    try:
        for key, row in rows:
            row = dict(row)
            key = str(key) if key else _url_key(row.get("url"))
            fp = _cheap_fingerprint(row.get, _ROW_FP_FIELDS)
            if _recent_hit(key, fp):
                hits += 1
                continue
            payload = {k: v for k, v in row.items() if not str(k).startswith("_")}
            _append(key, fp, source, stage, decision, payload, now)
    except Exception as exc:
        _fail_open(stage, exc)
    finally:
        if hits:
            _count(stage, "recent_hit", hits)
        _record_cpu(cpu_started, nested_before)


# ---------------------------------------------------------------------------------- spool
def _pending_root() -> Path:
    return Path(getattr(Config, "ARCHIVE_DIR", "data/archive")) / "pending"


def _safe(name) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "unknown"))[:80] or "unknown"


def _listings():
    from src.database.db import Database
    return Database().listings


def flush(*, now=None):
    """Write the buffer to the current hour's spool files. Fail-open; returns rows written."""
    global _buffer, _buffer_bytes
    with _buffer_lock:
        batch, _buffer, _buffer_bytes = _buffer, [], 0
    if not batch:
        return 0
    cpu_started = time.thread_time()
    try:
        with _write_lock:
            current = datetime.now(timezone.utc)
            store = _listings()
            latest = {}
            for key, fp, source, line in batch:
                latest[key] = (fp, source, line)          # last sighting in the batch wins
            changed = store.archive_changed([(k, v[0]) for k, v in latest.items()], now=now)
            by_source = {}
            for key in changed:
                fp, source, line = latest[key]
                by_source.setdefault(source, []).append(line)
            folder = _pending_root() / current.strftime("%Y-%m-%d") / current.strftime("%H")
            if by_source:
                folder.mkdir(parents=True, exist_ok=True)
            for source, lines in by_source.items():
                with open(folder / f"{_safe(source)}.jsonl.gz", "ab") as handle:
                    handle.write(gzip.compress(b"".join(lines), compresslevel=6))
            store.archive_remember([(k, latest[k][0]) for k in changed], now=now)
        # Only after the durable write: the recent map may now skip these rows cheaply.
        _recent_put((k, v[0]) for k, v in latest.items())
        written = sum(len(v) for v in by_source.values())
        _count("all", "written", written)
        _count("all", "unchanged", len(latest) - written)
        return written
    except Exception as exc:
        _fail_open("flush", exc)
        return 0
    finally:
        spent = time.thread_time() - cpu_started
        _cpu.flush = getattr(_cpu, "flush", 0.0) + spent
        _count_cpu("flush", spent)


def _closed_files(now):
    """Spool files of finished hours, oldest first, as (path, date, hour)."""
    root = _pending_root()
    if not root.exists():
        return []
    current = (now.strftime("%Y-%m-%d"), now.strftime("%H"))
    found = []
    for day in sorted(p for p in root.iterdir() if p.is_dir()):
        for hour in sorted(p for p in day.iterdir() if p.is_dir()):
            if (day.name, hour.name) >= current:
                continue
            for path in sorted(hour.glob("*.jsonl.gz")):
                found.append((path, day.name, hour.name))
    return found


def _remove_empty_dirs(root):
    for day in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
        for hour in (p for p in day.iterdir() if p.is_dir()):
            if not any(hour.iterdir()):
                hour.rmdir()
        if not any(day.iterdir()):
            day.rmdir()


def upload_closed_files(*, now=None, max_files=100):
    """Upload finished hours, then enforce the local size cap. Maintenance entry point.

    Returns False only when something failed, so the maintenance lane records it; files that
    failed stay on disk and are retried on the next run.
    """
    from src import metrics, object_storage
    flush()
    with _write_lock:
        now = now or datetime.now(timezone.utc)   # decided under the writer's lock (see module doc)
        closed = _closed_files(now)
    ok = True
    uploaded = 0
    if closed and object_storage.configured():
        prefix = str(getattr(Config, "ARCHIVE_PREFIX", "archive/v1")).strip("/")
        for path, day, hour in closed[:max_files]:
            name = f"{prefix}/dt={day}/hour={hour}/{path.name}"
            try:
                object_storage.upload_file(
                    path, name, content_type="application/gzip",
                    metadata={"record-version": RECORD_VERSION, "format": "jsonl+gzip"})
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
    # Size cap on what is left (finished hours only; the current hour is still being written).
    remaining = _closed_files(now)
    total = sum(p.stat().st_size for p, _, _ in remaining if p.exists())
    cap = int(float(getattr(Config, "ARCHIVE_MAX_LOCAL_MB", 512)) * 1024 * 1024)
    dropped = 0
    for path, _, _ in remaining:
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
            "cap_mb": getattr(Config, "ARCHIVE_MAX_LOCAL_MB", 512)})
    try:
        root = _pending_root()
        if root.exists():
            _remove_empty_dirs(root)
            metrics.archive_local_bytes.set(
                sum(p.stat().st_size for p in root.rglob("*.jsonl.gz")))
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
    now = now or datetime.now(timezone.utc)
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
