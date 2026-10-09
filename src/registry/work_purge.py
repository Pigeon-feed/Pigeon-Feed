"""Bounded retention for terminal scan and board-scan work.

The durable dispatcher copies a completed generation's useful result onto its recurring root.
Its per-generation and per-page rows are only short-lived recovery/debug state.  Keeping them
forever made the one-minute operational snapshot scan hundreds of thousands of dead rows and
hold the shared registry lock for tens of seconds.

Each pass deletes a small, indexed batch from each table.  Page rows are removed before their
parent generation, and no row belonging to a live generation is touched.  The maintenance lane
runs the pass once a minute, so the existing backlog drains without one long SQLite write lock.
"""
from __future__ import annotations

import time

from src.registry import db as rdb


RETENTION_SECONDS = 2 * 86400
BATCH_LIMIT = 500
_SCAN_TERMINAL = ("complete", "incomplete")
_SCAN_WORK_TERMINAL = ("complete", "permanent_failure", "dead")
_BOARD_WORK_TERMINAL = ("complete", "dead")


def purge_finished_work(*, now=None, retention_seconds=RETENTION_SECONDS,
                        batch_limit=BATCH_LIMIT):
    """Delete one bounded batch per terminal-work table and return deletion counts."""
    now = int(time.time() if now is None else now)
    cutoff = now - max(0, int(retention_seconds))
    limit = max(1, int(batch_limit))
    deleted = {
        "scan_work": 0,
        "board_page_work": 0,
        "scan_generations": 0,
        "board_scan_generations": 0,
    }
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A terminal page in an ACTIVE generation remains useful recovery/debug state.
            # Delete children only after their generation itself is terminal.
            deleted["scan_work"] = conn.execute(
                "DELETE FROM scan_work WHERE work_id IN ("
                "SELECT w.work_id FROM scan_work w JOIN scan_generations g "
                "ON g.generation_id=w.generation_id "
                "WHERE w.state IN (?,?,?) AND g.state IN (?,?) AND w.updated_at<=? "
                "ORDER BY w.updated_at,w.work_id LIMIT ?)",
                (*_SCAN_WORK_TERMINAL, *_SCAN_TERMINAL, cutoff, limit),
            ).rowcount or 0
            deleted["board_page_work"] = conn.execute(
                "DELETE FROM board_page_work WHERE work_id IN ("
                "SELECT w.work_id FROM board_page_work w JOIN board_scan_generations g "
                "ON g.scan_id=w.scan_id "
                "WHERE w.state IN (?,?) AND g.state IN (?,?) AND w.updated_at<=? "
                "ORDER BY w.updated_at,w.work_id LIMIT ?)",
                (*_BOARD_WORK_TERMINAL, *_SCAN_TERMINAL, cutoff, limit),
            ).rowcount or 0

            # Parents go only after every child is gone.  That makes each pass safe even when
            # a recent child keeps an otherwise-old generation around for another day.
            deleted["scan_generations"] = conn.execute(
                "DELETE FROM scan_generations WHERE generation_id IN ("
                "SELECT g.generation_id FROM scan_generations g "
                "WHERE g.state IN (?,?) AND g.updated_at<=? AND NOT EXISTS ("
                "SELECT 1 FROM scan_work w WHERE w.generation_id=g.generation_id) "
                "ORDER BY g.updated_at,g.generation_id LIMIT ?)",
                (*_SCAN_TERMINAL, cutoff, limit),
            ).rowcount or 0
            deleted["board_scan_generations"] = conn.execute(
                "DELETE FROM board_scan_generations WHERE scan_id IN ("
                "SELECT g.scan_id FROM board_scan_generations g "
                "WHERE g.state IN (?,?) AND g.updated_at<=? AND NOT EXISTS ("
                "SELECT 1 FROM board_page_work w WHERE w.scan_id=g.scan_id) "
                "ORDER BY g.updated_at,g.scan_id LIMIT ?)",
                (*_SCAN_TERMINAL, cutoff, limit),
            ).rowcount or 0
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return deleted
