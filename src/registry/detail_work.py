"""Durable continuation ledger for mandatory per-listing detail requests.

Discovery writes small JSON work units only after free truth gates pass.  A worker claims a
bounded slice, and every item reaches one explicit terminal or retry state.  This keeps one bad
listing from blocking its batch and makes restarts resume instead of re-enumerating a board.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone

from src.registry import db as rdb


TERMINAL = {"complete", "complete_empty", "permanent_failure", "freshness_expired"}
_schema_connection = None


def _connection():
    """Return a connection on which this ledger's additive schema is present.

    Normal startup bootstraps the whole registry.  Keeping this small, idempotent guard at the
    module boundary also covers maintenance tools and tests that inject an already-open legacy
    registry connection; a detail request must not fail merely because that caller opened the
    connection before the migration ran.
    """
    global _schema_connection
    conn = rdb.connect()
    if _schema_connection is not conn:
        conn.executescript(rdb._DETAIL_WORK_DDL)
        conn.commit()
        _schema_connection = conn
    return conn


def _now(value=None):
    return int(time.time() if value is None else value)


def key_for(provider, source_listing_key, content_fingerprint):
    raw = f"{provider}\0{source_listing_key}\0{content_fingerprint}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def enqueue(provider, source_listing_key, content_fingerprint, payload, *, now=None):
    timestamp = _now(now)
    work_key = key_for(provider, source_listing_key, content_fingerprint)
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)
    with rdb._lock:
        conn = _connection()
        conn.execute(
            "INSERT INTO detail_work(work_key,provider,source_listing_key,content_fingerprint,"
            "payload,state,attempts,next_attempt_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'pending',0,?,?,?) "
            "ON CONFLICT(work_key) DO UPDATE SET payload=excluded.payload, "
            "updated_at=excluded.updated_at WHERE detail_work.state NOT IN "
            "('complete','complete_empty','permanent_failure','freshness_expired')",
            (work_key, provider, source_listing_key, content_fingerprint, encoded,
             timestamp, timestamp, timestamp),
        )
        conn.commit()
    return work_key


def claim(provider, limit, *, now=None, lease_seconds=120):
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        conn.execute(
            "UPDATE detail_work SET state='retry_wait', lease_until=NULL, updated_at=? "
            "WHERE state='leased' AND lease_until<?", (timestamp, timestamp))
        rows = conn.execute(
            "SELECT * FROM detail_work WHERE provider=? AND state IN ('pending','retry_wait') "
            "AND next_attempt_at<=? ORDER BY next_attempt_at,created_at LIMIT ?",
            (provider, timestamp, max(0, int(limit))),
        ).fetchall()
        keys = [row["work_key"] for row in rows]
        if keys:
            q = ",".join("?" for _ in keys)
            conn.execute(
                f"UPDATE detail_work SET state='leased',lease_until=?,updated_at=? "
                f"WHERE work_key IN ({q})", (timestamp + lease_seconds, timestamp, *keys))
        conn.commit()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]


def settle(work_key, state, *, error=None, now=None):
    if state not in TERMINAL:
        raise ValueError(f"invalid terminal detail state: {state}")
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        conn.execute(
            "UPDATE detail_work SET state=?,lease_until=NULL,last_error=?,updated_at=? "
            "WHERE work_key=?", (state, str(error or "")[:300] or None, timestamp, work_key))
        conn.commit()


def release(work_key, *, now=None):
    """Return an admitted-but-not-started unit without counting a failed attempt."""
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        changed = conn.execute(
            "UPDATE detail_work SET state='pending',lease_until=NULL,updated_at=? "
            "WHERE work_key=? AND state='leased'", (timestamp, work_key),
        ).rowcount or 0
        conn.commit()
    return changed


def retry(work_key, *, error=None, now=None, base_seconds=60, max_attempts=6):
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        row = conn.execute(
            "SELECT attempts,payload FROM detail_work WHERE work_key=?", (work_key,)).fetchone()
        attempts = int(row["attempts"] if row else 0) + 1
        payload = json.loads(row["payload"]) if row and row["payload"] else {}
        boundary = payload.get("deliverable_until")
        boundary_epoch = None
        if boundary:
            try:
                value = str(boundary).replace("Z", "+00:00")
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                boundary_epoch = int(parsed.timestamp())
            except (TypeError, ValueError):
                boundary_epoch = None
        if attempts >= max_attempts:
            state, due = "permanent_failure", timestamp
        else:
            state = "retry_wait"
            due = timestamp + min(3600, int(base_seconds) * (2 ** (attempts - 1)))
        if boundary_epoch is not None and due >= boundary_epoch:
            state, due = "freshness_expired", boundary_epoch
        conn.execute(
            "UPDATE detail_work SET state=?,attempts=?,next_attempt_at=?,lease_until=NULL,"
            "last_error=?,updated_at=? WHERE work_key=?",
            (state, attempts, due, str(error or "")[:300] or None, timestamp, work_key),
        )
        conn.commit()
    return state


def counts(provider=None):
    where, args = (" WHERE provider=?", (provider,)) if provider else ("", ())
    with rdb._lock:
        rows = _connection().execute(
            "SELECT state,COUNT(*) n FROM detail_work" + where + " GROUP BY state", args
        ).fetchall()
    return {row["state"]: int(row["n"]) for row in rows}
