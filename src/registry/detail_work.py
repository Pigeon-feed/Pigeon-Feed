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

from src.pipeline.freshness import POLICY_VERSION, precision_from_source_value
from src.registry import db as rdb


TERMINAL = {
    "complete", "complete_empty", "permanent_failure",  # rolling compatibility
    "complete_with_experience", "complete_checked_unstated", "posting_gone",
    "freshness_expired",
}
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
        columns = {row[1] for row in conn.execute("PRAGMA table_info(detail_work)")}
        if "late_alerted_at" not in columns:
            conn.execute("ALTER TABLE detail_work ADD COLUMN late_alerted_at INTEGER")
        if "completed_at" not in columns:
            conn.execute("ALTER TABLE detail_work ADD COLUMN completed_at INTEGER")
        if "last_retry_error" not in columns:
            conn.execute("ALTER TABLE detail_work ADD COLUMN last_retry_error TEXT")
        if "deliverable_until_at" not in columns:
            conn.execute("ALTER TABLE detail_work ADD COLUMN deliverable_until_at INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_detail_work_expiry "
            "ON detail_work(provider,state,deliverable_until_at) "
            "WHERE deliverable_until_at IS NOT NULL"
        )
        _backfill_deadline_projection(conn)
        conn.commit()
        _schema_connection = conn
    return conn


def _now(value=None):
    return int(time.time() if value is None else value)


def _parse_boundary(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def _deadline_projection(provider, payload):
    """Project the authoritative ISO boundary into an indexed SQLite integer.

    The only calculation here is the rolling migration for pre-v3 LinkedIn debts. Their stored
    boundary was produced by the superseded 24/48-hour policy, so it is shortened once while
    the durable queue drains. New work carries the current policy version and is copied exactly.
    """
    boundary = _parse_boundary((payload or {}).get("deliverable_until"))
    if boundary is None:
        return None
    if str(provider) != "linkedin" or payload.get("freshness_policy_version") == POLICY_VERSION:
        return boundary
    job = payload.get("job") or {}
    precision = (payload.get("publication_precision") or
                 precision_from_source_value(job.get("posted_text") or
                                             job.get("source_posted_value") or
                                             job.get("published")))
    return boundary - (36 * 3600 if precision == "day" else 12 * 3600)


def _backfill_deadline_projection(conn):
    rows = conn.execute(
        "SELECT work_key,provider,payload FROM detail_work "
        "WHERE deliverable_until_at IS NULL AND state IN ('pending','retry_wait','leased')"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (TypeError, ValueError):
            continue
        deadline = _deadline_projection(row["provider"], payload)
        if deadline is not None:
            conn.execute(
                "UPDATE detail_work SET deliverable_until_at=? WHERE work_key=?",
                (deadline, row["work_key"]),
            )


def key_for(provider, source_listing_key, content_fingerprint):
    raw = f"{provider}\0{source_listing_key}\0{content_fingerprint}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def enqueue(provider, source_listing_key, content_fingerprint, payload, *, now=None,
            return_created=False):
    timestamp = _now(now)
    work_key = key_for(provider, source_listing_key, content_fingerprint)
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)
    deadline = _deadline_projection(provider, payload)
    with rdb._lock:
        conn = _connection()
        existed = conn.execute(
            "SELECT 1 FROM detail_work WHERE work_key=?", (work_key,)).fetchone() is not None
        conn.execute(
            "INSERT INTO detail_work(work_key,provider,source_listing_key,content_fingerprint,"
            "payload,state,attempts,next_attempt_at,deliverable_until_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'pending',0,?,?,?,?) "
            "ON CONFLICT(work_key) DO UPDATE SET payload=excluded.payload, "
            "deliverable_until_at=excluded.deliverable_until_at, "
            "updated_at=excluded.updated_at WHERE detail_work.state NOT IN "
            "('complete','complete_empty','permanent_failure','complete_with_experience',"
            "'complete_checked_unstated','posting_gone','freshness_expired')",
            (work_key, provider, source_listing_key, content_fingerprint, encoded,
             timestamp, deadline, timestamp, timestamp),
        )
        conn.commit()
    return (work_key, not existed) if return_created else work_key


def claim(provider, limit, *, now=None, lease_seconds=120):
    timestamp = _now(now)
    limit = max(0, int(limit))
    if not limit:
        return []
    with rdb._lock:
        conn = _connection()
        conn.execute(
            "UPDATE detail_work SET state='retry_wait', lease_until=NULL, updated_at=? "
            "WHERE state='leased' AND lease_until<?", (timestamp, timestamp))
        candidate_limit = max(32, limit * 16)
        fresh = list(conn.execute(
            "SELECT * FROM detail_work WHERE provider=? AND state IN ('pending','retry_wait') "
            "AND next_attempt_at<=? AND state='pending' AND created_at>? "
            "AND (deliverable_until_at IS NULL OR deliverable_until_at>=?) "
            "ORDER BY created_at DESC LIMIT ?",
            (provider, timestamp, timestamp - 1200, timestamp, candidate_limit),
        ).fetchall())
        debt = list(conn.execute(
            "SELECT * FROM detail_work WHERE provider=? AND state IN ('pending','retry_wait') "
            "AND next_attempt_at<=? AND NOT (state='pending' AND created_at>?) "
            "AND (deliverable_until_at IS NULL OR deliverable_until_at>=?) "
            "ORDER BY CASE state WHEN 'pending' THEN 0 ELSE 1 END,created_at DESC LIMIT ?",
            (provider, timestamp, timestamp - 1200, timestamp, candidate_limit),
        ).fetchall())

        # During route recovery, seven turns serve the freshest never-attempted debts and one
        # turn drains late/retry debt. This prevents an old outage backlog from consuming the
        # useful lifetime of new jobs without starving durable retries forever.
        meta_key = f"detail_claim_turn:{provider}"
        turn_row = conn.execute(
            "SELECT value FROM registry_meta WHERE key=?", (meta_key,)).fetchone()
        turn = int(turn_row[0]) if turn_row and str(turn_row[0]).isdigit() else 0
        selected = []
        while len(selected) < limit and (fresh or debt):
            choose_debt = bool(debt and (not fresh or (turn + 1) % 8 == 0))
            selected.append(debt.pop(0) if choose_debt else fresh.pop(0))
            turn += 1
        conn.execute(
            "INSERT INTO registry_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (meta_key, str(turn)),
        )
        rows = selected
        keys = [row["work_key"] for row in rows]
        if keys:
            q = ",".join("?" for _ in keys)
            conn.execute(
                f"UPDATE detail_work SET state='leased',lease_until=?,updated_at=? "
                f"WHERE work_key IN ({q})", (timestamp + lease_seconds, timestamp, *keys))
            late_keys = [row["work_key"] for row in rows
                         if row["created_at"] <= timestamp - 1200
                         and row["late_alerted_at"] is None]
            if late_keys:
                late_q = ",".join("?" for _ in late_keys)
                conn.execute(
                    f"UPDATE detail_work SET late_alerted_at=? WHERE work_key IN ({late_q}) "
                    "AND late_alerted_at IS NULL", (timestamp, *late_keys))
        conn.commit()
    late_set = set(late_keys if keys else [])
    return [{**dict(row), "payload": json.loads(row["payload"]),
             "late_alert_due": row["work_key"] in late_set} for row in rows]


def expire_due(provider, *, now=None, limit=256):
    """Close known-expired ready or abandoned work before selecting a network route."""
    timestamp = _now(now)
    limit = max(0, int(limit))
    if not limit:
        return []
    with rdb._lock:
        conn = _connection()
        rows = list(conn.execute(
            "SELECT work_key,payload,created_at FROM detail_work "
            "WHERE provider=? AND (state IN ('pending','retry_wait') OR "
            "(state='leased' AND lease_until<?)) "
            "AND deliverable_until_at IS NOT NULL AND deliverable_until_at<? "
            "ORDER BY deliverable_until_at,created_at LIMIT ?",
            (provider, timestamp, timestamp, limit),
        ).fetchall())
        keys = [row["work_key"] for row in rows]
        if keys:
            marks = ",".join("?" for _ in keys)
            conn.execute(
                f"UPDATE detail_work SET state='freshness_expired',lease_until=NULL,"
                f"last_error='deadline_elapsed_before_admission',completed_at=?,updated_at=? "
                f"WHERE work_key IN ({marks}) AND (state IN ('pending','retry_wait') OR "
                f"(state='leased' AND lease_until<?))",
                (timestamp, timestamp, *keys, timestamp),
            )
        conn.commit()
    if rows:
        try:
            from src import metrics
            metrics.detail_work_transitions.labels(provider, "freshness_expired").inc(len(rows))
            metrics.detail_expired_without_evidence.labels(provider).inc(len(rows))
            for row in rows:
                metrics.detail_completion_seconds.labels(
                    provider, "freshness_expired").observe(
                        max(0, timestamp - int(row["created_at"])))
        except Exception:
            pass
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]


def has_ready(provider, *, now=None):
    """Read-only readiness check used before an expensive/limited route is selected."""
    timestamp = _now(now)
    with rdb._lock:
        row = _connection().execute(
            "SELECT 1 FROM detail_work WHERE provider=? "
            "AND (deliverable_until_at IS NULL OR deliverable_until_at>=?) AND ("
            "(state IN ('pending','retry_wait') AND next_attempt_at<=?) OR "
            "(state='leased' AND lease_until<?)) LIMIT 1",
            (provider, timestamp, timestamp, timestamp),
        ).fetchone()
    return row is not None


def settle(work_key, state, *, error=None, now=None):
    """Close one item.  ``last_error`` describes this terminal state only; the cause of the
    most recent retry stays in ``last_retry_error`` so a success does not erase it."""
    if state not in TERMINAL:
        raise ValueError(f"invalid terminal detail state: {state}")
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        row = conn.execute(
            "SELECT provider,created_at,state FROM detail_work WHERE work_key=?",
            (work_key,)).fetchone()
        conn.execute(
            "UPDATE detail_work SET state=?,lease_until=NULL,last_error=?,completed_at=?,"
            "updated_at=? WHERE work_key=?",
            (state, str(error or "")[:300] or None, timestamp, timestamp, work_key))
        conn.commit()
    if row:
        from src import metrics
        provider = str(row["provider"])
        latency = max(0, timestamp - int(row["created_at"]))
        metrics.detail_work_transitions.labels(provider, state).inc()
        metrics.detail_completion_seconds.labels(provider, state).observe(latency)
        if state == "freshness_expired":
            metrics.detail_expired_without_evidence.labels(provider).inc()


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


def retry(work_key, *, error=None, now=None, base_seconds=60, max_attempts=None):
    """Reschedule recoverable infrastructure debt until its real freshness boundary.

    ``max_attempts`` is accepted for rolling callers but deliberately ignored. An outage is a
    route/provider fact, not proof that the individual posting is permanently bad.
    """
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        row = conn.execute(
            "SELECT attempts,deliverable_until_at,provider,created_at "
            "FROM detail_work WHERE work_key=?",
            (work_key,)).fetchone()
        attempts = int(row["attempts"] if row else 0) + 1
        boundary_epoch = row["deliverable_until_at"] if row else None
        state = "retry_wait"
        due = timestamp + min(3600, int(base_seconds) * (2 ** min(attempts - 1, 6)))
        if boundary_epoch is not None and due >= boundary_epoch:
            state, due = "freshness_expired", boundary_epoch
        completed_at = timestamp if state == "freshness_expired" else None
        conn.execute(
            "UPDATE detail_work SET state=?,attempts=?,next_attempt_at=?,lease_until=NULL,"
            "last_error=?,last_retry_error=COALESCE(?,last_retry_error),completed_at=?,"
            "updated_at=? WHERE work_key=?",
            (state, attempts, due, str(error or "")[:300] or None,
             str(error or "")[:300] or None, completed_at, timestamp, work_key),
        )
        conn.commit()
    from src import metrics
    metrics.detail_work_transitions.labels(
        str(row["provider"] if row else "unknown"), state).inc()
    if row and state == "freshness_expired":
        provider = str(row["provider"])
        metrics.detail_expired_without_evidence.labels(provider).inc()
        metrics.detail_completion_seconds.labels(provider, state).observe(
            max(0, timestamp - int(row["created_at"])))
    return state


def record_page(provider, debts_created, *, now=None):
    """Retain one hour of bounded flow samples for dynamic phone allocation."""
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        conn.execute(
            "INSERT INTO detail_flow_samples(provider,recorded_at,debts_created) VALUES(?,?,?)",
            (str(provider), timestamp, max(0, int(debts_created))),
        )
        conn.execute("DELETE FROM detail_flow_samples WHERE recorded_at<?",
                     (timestamp - 3600,))
        conn.commit()


def flow_snapshot(provider, *, now=None):
    timestamp = _now(now)
    with rdb._lock:
        conn = _connection()
        rows = conn.execute(
            "SELECT state,COUNT(*) n,MIN(created_at) oldest FROM detail_work "
            "WHERE provider=? GROUP BY state", (provider,)).fetchall()
        sample = conn.execute(
            "SELECT COUNT(*) pages,COALESCE(SUM(debts_created),0) debts "
            "FROM detail_flow_samples WHERE provider=? AND recorded_at>=?",
            (provider, timestamp - 3600),
        ).fetchone()
        completed = conn.execute(
            "SELECT COUNT(*) total,"
            "SUM(CASE WHEN completed_at-created_at<=300 THEN 1 ELSE 0 END) within_five,"
            "SUM(CASE WHEN completed_at-created_at>=1200 THEN 1 ELSE 0 END) late "
            "FROM detail_work WHERE provider=? AND completed_at IS NOT NULL",
            (provider,),
        ).fetchone()
        recent_completed = conn.execute(
            "SELECT COUNT(*) n FROM detail_work WHERE provider=? AND completed_at>=?",
            (provider, timestamp - 3600),
        ).fetchone()
    counts_by_state = {row["state"]: int(row["n"]) for row in rows}
    open_rows = [row for row in rows if row["state"] in {"pending", "retry_wait", "leased"}]
    oldest = min((int(row["oldest"]) for row in open_rows if row["oldest"] is not None),
                 default=timestamp)
    pages, debts = int(sample["pages"]), int(sample["debts"])
    total = int(completed["total"] or 0)
    return {
        "states": counts_by_state,
        "pending": sum(counts_by_state.get(state, 0)
                       for state in ("pending", "leased")),
        "retry_wait": counts_by_state.get("retry_wait", 0),
        "oldest_age_seconds": max(0, timestamp - oldest) if open_rows else 0,
        "debts_per_page": (float(debts) / pages if pages else 0.0),
        "pages": pages,
        "completed": total,
        "completed_recent": int(recent_completed["n"] or 0),
        "within_five_ratio": (float(completed["within_five"] or 0) / total if total else 1.0),
        "late_ratio": (float(completed["late"] or 0) / total if total else 0.0),
    }


def counts(provider=None):
    where, args = (" WHERE provider=?", (provider,)) if provider else ("", ())
    with rdb._lock:
        rows = _connection().execute(
            "SELECT state,COUNT(*) n FROM detail_work" + where + " GROUP BY state", args
        ).fetchall()
    return {row["state"]: int(row["n"]) for row in rows}
