"""Bounded retention for terminal scan and board-scan work.

The durable dispatcher copies a completed generation's useful result onto its recurring root.
Its per-generation and per-page rows are only short-lived recovery/debug state.  Keeping them
forever made the one-minute operational snapshot scan hundreds of thousands of dead rows and
hold the shared registry lock for tens of seconds.

Each run deletes small, indexed, separately committed batches. Page rows are removed before
their parent generation, and no row belonging to a live generation is touched. The maintenance
lane runs every six hours; a row cap and short wall-time cap prevent catch-up from turning into
one long SQLite write lock.
"""
from __future__ import annotations

import time

from src.registry import db as rdb


RETENTION_SECONDS = 2 * 86400
BATCH_LIMIT = 500
RUN_ROW_LIMIT = 20_000
RUN_TIME_LIMIT_SECONDS = 5.0
_SCAN_TERMINAL = ("complete", "incomplete")
_SCAN_WORK_TERMINAL = ("complete", "permanent_failure", "dead")
_BOARD_WORK_TERMINAL = ("complete", "dead")


def _delete_batch(name, cutoff, limit):
    if name == "scan_work":
        sql = (
            "DELETE FROM scan_work WHERE work_id IN ("
            "SELECT w.work_id FROM scan_work w JOIN scan_generations g "
            "ON g.generation_id=w.generation_id "
            "WHERE w.state IN (?,?,?) AND g.state IN (?,?) AND w.updated_at<=? "
            "ORDER BY w.updated_at,w.work_id LIMIT ?)"
        )
        args = (*_SCAN_WORK_TERMINAL, *_SCAN_TERMINAL, cutoff, limit)
    elif name == "board_page_work":
        sql = (
            "DELETE FROM board_page_work WHERE work_id IN ("
            "SELECT w.work_id FROM board_page_work w JOIN board_scan_generations g "
            "ON g.scan_id=w.scan_id "
            "WHERE w.state IN (?,?) AND g.state IN (?,?) AND w.updated_at<=? "
            "ORDER BY w.updated_at,w.work_id LIMIT ?)"
        )
        args = (*_BOARD_WORK_TERMINAL, *_SCAN_TERMINAL, cutoff, limit)
    elif name == "scan_generations":
        sql = (
            "DELETE FROM scan_generations WHERE generation_id IN ("
            "SELECT g.generation_id FROM scan_generations g "
            "WHERE g.state IN (?,?) AND g.updated_at<=? AND NOT EXISTS ("
            "SELECT 1 FROM scan_work w WHERE w.generation_id=g.generation_id) "
            "ORDER BY g.updated_at,g.generation_id LIMIT ?)"
        )
        args = (*_SCAN_TERMINAL, cutoff, limit)
    else:
        sql = (
            "DELETE FROM board_scan_generations WHERE scan_id IN ("
            "SELECT g.scan_id FROM board_scan_generations g "
            "WHERE g.state IN (?,?) AND g.updated_at<=? AND NOT EXISTS ("
            "SELECT 1 FROM board_page_work w WHERE w.scan_id=g.scan_id) "
            "ORDER BY g.updated_at,g.scan_id LIMIT ?)"
        )
        args = (*_SCAN_TERMINAL, cutoff, limit)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            count = conn.execute(sql, args).rowcount or 0
            conn.commit()
            return count
        except Exception:
            conn.rollback()
            raise


def purge_finished_work(*, now=None, retention_seconds=RETENTION_SECONDS,
                        batch_limit=BATCH_LIMIT, row_limit=RUN_ROW_LIMIT,
                        time_limit_seconds=RUN_TIME_LIMIT_SECONDS):
    """Delete retained terminal history within row and wall-time bounds."""
    now = int(time.time() if now is None else now)
    cutoff = now - max(0, int(retention_seconds))
    batch_limit = max(1, int(batch_limit))
    row_limit = max(1, int(row_limit))
    time_limit_seconds = max(0.001, float(time_limit_seconds))
    started = time.monotonic()
    deleted = {
        "scan_work": 0,
        "board_page_work": 0,
        "scan_generations": 0,
        "board_scan_generations": 0,
    }
    names = tuple(deleted)
    total = 0
    hit_limit = False
    while total < row_limit:
        cycle = 0
        for name in names:
            if time.monotonic() - started >= time_limit_seconds:
                hit_limit = True
                break
            limit = min(batch_limit, row_limit - total)
            count = _delete_batch(name, cutoff, limit)
            deleted[name] += count
            total += count
            cycle += count
            if total >= row_limit:
                hit_limit = True
                break
        if hit_limit or cycle == 0:
            break
    deleted["total"] = total
    deleted["duration_ms"] = int((time.monotonic() - started) * 1000)
    deleted["hit_limit"] = hit_limit
    return deleted
