"""Durable anchored schedules and fenced leases for low-priority maintenance."""
from __future__ import annotations

import hashlib
import time
import uuid

from src.registry import db as rdb


_OUTCOMES = {"success", "transient_failure", "permanent_failure"}

# A task that has been due for this long goes first, oldest first. Priority alone let the
# 60-second `registry_snapshot` (priority 0, 40-50 s per run on the production server) take
# every tick: the lane runs one task per 30-second tick and skips a tick while a task runs, so
# after the 2026-10-08 restart the next free tick always found the snapshot due again. In 15
# hours the archive upload ran twice and the daily listing-memory backup not at all. Whether
# that happens depended only on the second at which the process started.
_STARVED_AFTER_SECONDS = 600


def reconcile(definitions, *, now=None):
    """Adopt the bounded task manifest without resetting healthy due-times on boot."""
    now = int(time.time() if now is None else now)
    definitions = {str(d["task_name"]): d for d in definitions}
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                row["task_name"]: dict(row)
                for row in conn.execute("SELECT * FROM maintenance_tasks").fetchall()
            }
            for name, definition in definitions.items():
                version = str(definition["schedule_version"])
                interval = max(1, int(definition["interval_seconds"]))
                priority = int(definition.get("priority", 100))
                row = existing.get(name)
                if row is None:
                    conn.execute(
                        "INSERT INTO maintenance_tasks("
                        "task_name,schedule_version,interval_seconds,priority,enabled,"
                        "next_due_at,updated_at) VALUES(?,?,?,?,1,?,?)",
                        (name, version, interval, priority, now, now),
                    )
                    continue
                if row["schedule_version"] == version:
                    conn.execute(
                        "UPDATE maintenance_tasks SET interval_seconds=?,priority=?,enabled=1,"
                        "updated_at=? WHERE task_name=?",
                        (interval, priority, now, name),
                    )
                    continue
                # A version change is deliberate. Preserve success history, but derive the new
                # boundary from the last boundary instead of process start/completion time.
                anchor = row["last_scheduled_due_at"]
                if anchor is None:
                    next_due = now
                else:
                    next_due = int(anchor) + interval
                    while next_due <= int(row["last_success_at"] or 0):
                        next_due += interval
                conn.execute(
                    "UPDATE maintenance_tasks SET schedule_version=?,interval_seconds=?,"
                    "priority=?,enabled=1,next_due_at=?,retry_not_before=NULL,failure_count=0,"
                    "lease_owner=NULL,lease_token=NULL,lease_until=NULL,updated_at=? "
                    "WHERE task_name=?",
                    (version, interval, priority, next_due, now, name),
                )
            if definitions:
                marks = ",".join("?" for _ in definitions)
                conn.execute(
                    f"UPDATE maintenance_tasks SET enabled=0,lease_owner=NULL,lease_token=NULL,"
                    f"lease_until=NULL,updated_at=? WHERE task_name NOT IN ({marks})",
                    (now, *definitions),
                )
            else:
                conn.execute(
                    "UPDATE maintenance_tasks SET enabled=0,lease_owner=NULL,lease_token=NULL,"
                    "lease_until=NULL,updated_at=?", (now,),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return snapshot()


def claim(owner, *, now=None, lease_seconds=900, task_name=None):
    """Atomically claim one due task; expired leases are naturally reclaimable."""
    now = int(time.time() if now is None else now)
    token = uuid.uuid4().hex
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute(
                    "SELECT 1 FROM maintenance_tasks WHERE COALESCE(lease_until,0)>? LIMIT 1",
                    (now,)).fetchone() is not None:
                conn.commit()
                return None
            args = [now, now, now]
            named = ""
            if task_name is not None:
                named = " AND task_name=?"
                args.append(str(task_name))
            starved = now - _STARVED_AFTER_SECONDS
            args += [starved, starved]
            row = conn.execute(
                "SELECT * FROM maintenance_tasks WHERE enabled=1 AND next_due_at<=? "
                "AND COALESCE(retry_not_before,0)<=? AND COALESCE(lease_until,0)<=?"
                + named +
                # Starved tasks first, the one that has waited longest first; then priority.
                " ORDER BY CASE WHEN next_due_at<=? THEN 0 ELSE 1 END,"
                "CASE WHEN next_due_at<=? THEN next_due_at ELSE priority END,"
                "priority,next_due_at,task_name LIMIT 1",
                tuple(args),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            if hasattr(lease_seconds, "get"):
                task_lease_seconds = lease_seconds.get(row["task_name"], 900)
            else:
                task_lease_seconds = lease_seconds
            task_lease_seconds = max(30, int(task_lease_seconds))
            changed = conn.execute(
                "UPDATE maintenance_tasks SET lease_owner=?,lease_token=?,lease_until=?,"
                "last_started_at=?,last_outcome=NULL,last_error_code=NULL,updated_at=? "
                "WHERE task_name=? AND COALESCE(lease_until,0)<=?",
                (str(owner), token, now + task_lease_seconds, now, now,
                 row["task_name"], now),
            ).rowcount
            conn.commit()
            if not changed:
                return None
            result = dict(row)
            result.update({"lease_owner": str(owner), "lease_token": token,
                           "lease_until": now + task_lease_seconds,
                           "last_started_at": now})
            return result
        except Exception:
            conn.rollback()
            raise


def _retry_delay(task_name, failure_count, permanent):
    base = 3600 if permanent else min(3600, 30 * (2 ** min(7, failure_count)))
    # Stable bounded jitter prevents all failed maintenance from reconverging after restart.
    jitter = int(hashlib.sha256(f"{task_name}:{failure_count}".encode()).hexdigest()[:4], 16)
    return int(base + (jitter % max(1, base // 5 + 1)))


def finish(task_name, token, *, outcome, now=None, error_code=None):
    """Fence completion by lease token and advance cadence only after success."""
    if outcome not in _OUTCOMES:
        raise ValueError(f"unknown maintenance outcome: {outcome}")
    now = int(time.time() if now is None else now)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM maintenance_tasks WHERE task_name=? AND lease_token=?",
                (str(task_name), str(token)),
            ).fetchone()
            if row is None:
                conn.rollback()
                return False
            if outcome == "success":
                due = int(row["next_due_at"])
                interval = int(row["interval_seconds"])
                next_due = due + interval
                while next_due <= now:
                    next_due += interval
                cursor = conn.execute(
                    "UPDATE maintenance_tasks SET last_success_at=?,last_scheduled_due_at=?,"
                    "next_due_at=?,last_finished_at=?,last_outcome='success',last_error_code=NULL,"
                    "retry_not_before=NULL,failure_count=0,lease_owner=NULL,lease_token=NULL,"
                    "lease_until=NULL,updated_at=? WHERE task_name=? AND lease_token=?",
                    (now, due, next_due, now, now, str(task_name), str(token)),
                )
            else:
                count = int(row["failure_count"] or 0) + 1
                retry = now + _retry_delay(str(task_name), count,
                                           outcome == "permanent_failure")
                cursor = conn.execute(
                    "UPDATE maintenance_tasks SET last_finished_at=?,last_outcome=?,"
                    "last_error_code=?,retry_not_before=?,failure_count=?,lease_owner=NULL,"
                    "lease_token=NULL,lease_until=NULL,updated_at=? "
                    "WHERE task_name=? AND lease_token=?",
                    (now, outcome, str(error_code or "unknown")[:80], retry, count, now,
                     str(task_name), str(token)),
                )
            conn.commit()
            return bool(cursor.rowcount)
        except Exception:
            conn.rollback()
            raise


def snapshot():
    with rdb._lock:
        return [dict(row) for row in rdb.connect().execute(
            "SELECT * FROM maintenance_tasks ORDER BY priority,task_name"
        ).fetchall()]
