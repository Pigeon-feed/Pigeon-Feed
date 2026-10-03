"""Restart-safe page continuations for large ATS and Workday board listings."""
from __future__ import annotations

import hashlib
import json
import time

from src.registry import db as rdb


def _now(value=None):
    return int(time.time() if value is None else value)


def _scan_id(kind, board_id, scheduled_at):
    raw = f"{kind}\0{board_id}\0{int(scheduled_at)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _work_id(scan_id, page_index):
    return f"{scan_id}:{int(page_index)}"


def start(kind, board, *, provider, now=None, deadline_seconds=3600):
    """Convert one leased due board into page-one work without losing its due boundary."""
    timestamp = _now(now)
    board_id = str(board["id"])
    scheduled = int(board.get("next_poll_at") or timestamp)
    scan_id = _scan_id(kind, board_id, scheduled)
    table = rdb.ATS_TABLE if kind == "ats" else rdb.WORKDAY_TABLE
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                "SELECT scan_id FROM board_scan_generations "
                "WHERE kind=? AND board_id=? AND state='active'", (kind, board_id)
            ).fetchone()
            if active:
                conn.execute(
                    f"UPDATE {table} SET lease_owner=NULL,lease_until=NULL WHERE id=?",
                    (board_id,),
                )
                conn.commit()
                return active["scan_id"]
            deadline = timestamp + max(300, int(deadline_seconds))
            conn.execute(
                "INSERT INTO board_scan_generations "
                "(scan_id,kind,board_id,provider,board_payload,state,scheduled_at,deadline_at,"
                "created_at,updated_at) VALUES(?,?,?,?,?,'active',?,?,?,?)",
                (scan_id, kind, board_id, str(provider),
                 json.dumps(dict(board), separators=(",", ":"), default=str),
                 scheduled, deadline, timestamp, timestamp),
            )
            conn.execute(
                "INSERT INTO board_page_work "
                "(work_id,scan_id,page_index,continuation,state,next_attempt_at,created_at,updated_at) "
                "VALUES(?,?,1,?,'pending',?,?,?)",
                (_work_id(scan_id, 1), scan_id,
                 json.dumps({"offset": 0}, separators=(",", ":")),
                 timestamp, timestamp, timestamp),
            )
            # Keep the recurring board out of the due query while its generation owns it.
            conn.execute(
                f"UPDATE {table} SET next_poll_at=?,lease_owner=NULL,lease_until=NULL WHERE id=?",
                (deadline, board_id),
            )
            conn.commit()
            return scan_id
        except Exception:
            conn.rollback()
            raise


def claim(kind, limit, *, owner, now=None, lease_seconds=300):
    timestamp = _now(now)
    # A crash after the terminal page commit but before board tiering/validator publication
    # leaves a recoverable finalizer, never a falsely complete generation.
    with rdb._lock:
        finalizing = [row["scan_id"] for row in rdb.connect().execute(
            "SELECT scan_id FROM board_scan_generations "
            "WHERE kind=? AND state='finalizing' ORDER BY updated_at LIMIT 20", (kind,))]
    for scan_id in finalizing:
        _finalize(scan_id, now=timestamp)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            expired = conn.execute(
                "SELECT scan_id FROM board_scan_generations "
                "WHERE kind=? AND state='active' AND deadline_at<=?", (kind, timestamp)
            ).fetchall()
            expired_ids = [row["scan_id"] for row in expired]
            if expired_ids:
                marks = ",".join("?" for _ in expired_ids)
                conn.execute(
                    f"UPDATE board_page_work SET state='dead',lease_owner=NULL,lease_until=NULL,"
                    f"last_outcome='deadline_expired',updated_at=? WHERE scan_id IN ({marks}) "
                    f"AND state NOT IN ('complete','dead')", (timestamp, *expired_ids))
                conn.execute(
                    f"UPDATE board_scan_generations SET state='incomplete',"
                    f"terminal_reason='deadline_expired',updated_at=? WHERE scan_id IN ({marks})",
                    (timestamp, *expired_ids))
            conn.execute(
                "UPDATE board_page_work SET state='retry_wait',lease_owner=NULL,lease_until=NULL,"
                "updated_at=? WHERE state='leased' AND lease_until<?", (timestamp, timestamp))
            rows = conn.execute(
                "SELECT w.*,g.kind,g.board_id,g.provider,g.board_payload,g.deadline_at "
                "FROM board_page_work w JOIN board_scan_generations g ON g.scan_id=w.scan_id "
                "WHERE g.kind=? AND g.state='active' AND w.state IN ('pending','retry_wait') "
                "AND w.next_attempt_at<=? ORDER BY g.deadline_at,w.created_at LIMIT ?",
                (kind, timestamp, max(0, int(limit))),
            ).fetchall()
            ids = [row["work_id"] for row in rows]
            if ids:
                marks = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE board_page_work SET state='leased',lease_owner=?,lease_until=?,"
                    f"updated_at=? WHERE work_id IN ({marks})",
                    (str(owner), timestamp + int(lease_seconds), timestamp, *ids))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    out = []
    for row in rows:
        item = dict(row)
        item["continuation"] = json.loads(item["continuation"])
        item["board"] = json.loads(item["board_payload"])
        out.append(item)
    return out


def release(work_id, *, owner, now=None):
    timestamp = _now(now)
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            "UPDATE board_page_work SET state='pending',lease_owner=NULL,lease_until=NULL,"
            "updated_at=? WHERE work_id=? AND state='leased' AND lease_owner=?",
            (timestamp, work_id, str(owner)),
        ).rowcount or 0
        conn.commit()
    return changed


def retry(work_id, *, owner, failure_kind="transient", error=None, now=None):
    timestamp = _now(now)
    terminal = None
    with rdb._lock:
        conn = rdb.connect()
        row = conn.execute(
            "SELECT w.attempts,g.deadline_at,g.kind,g.board_payload FROM board_page_work w "
            "JOIN board_scan_generations g ON g.scan_id=w.scan_id "
            "WHERE w.work_id=? AND w.state='leased' AND w.lease_owner=?",
            (work_id, str(owner)),
        ).fetchone()
        if not row:
            return None
        attempts = int(row["attempts"] or 0) + 1
        delay = min(3600, 60 * (2 ** min(attempts - 1, 6)))
        dead = attempts >= 8 or timestamp + delay >= int(row["deadline_at"])
        state = "dead" if dead else "retry_wait"
        conn.execute(
            "UPDATE board_page_work SET state=?,attempts=?,next_attempt_at=?,lease_owner=NULL,"
            "lease_until=NULL,last_outcome='failed',last_error=?,updated_at=? WHERE work_id=?",
            (state, attempts, min(timestamp + delay, int(row["deadline_at"])),
             str(error or failure_kind)[:300], timestamp, work_id),
        )
        if dead:
            conn.execute(
                "UPDATE board_scan_generations SET state='incomplete',terminal_reason=?,"
                "updated_at=? WHERE scan_id=(SELECT scan_id FROM board_page_work WHERE work_id=?)",
                (str(failure_kind), timestamp, work_id),
            )
            terminal = (row["kind"], json.loads(row["board_payload"]), failure_kind)
        conn.commit()
    if terminal:
        from src.registry import boards
        boards.record_board_results(terminal[0], [{
            "board": terminal[1], "ok": False, "outcome": "partial",
            "partial": True, "failure_kind": terminal[2], "total": 0,
            "india_count": 0,
        }], now=timestamp)
    return state


def _member_accumulator(current, members):
    """Order-independent multiset fingerprint without XOR's duplicate cancellation."""
    value = int(str(current or "0"), 16)
    for member in members or ():
        value = (value + int(hashlib.sha256(str(member).encode("utf-8")).hexdigest(), 16)) \
            % (1 << 256)
    return f"{value:064x}"


def complete(work_id, *, owner, result, next_continuation=None, now=None):
    """Commit one page and schedule exactly one continuation, or finalize board tiering."""
    timestamp = _now(now)
    terminal = None
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT w.*,g.* FROM board_page_work w JOIN board_scan_generations g "
                "ON g.scan_id=w.scan_id WHERE w.work_id=? AND w.state='leased' "
                "AND w.lease_owner=?", (work_id, str(owner)),
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            aggregate_xor = _member_accumulator(
                row["snapshot_xor"], result.get("snapshot_members"))
            newest = max(int(row["newest_published"] or 0),
                         int(result.get("last_india_seen") or 0)) or None
            conn.execute(
                "UPDATE board_page_work SET state='complete',lease_owner=NULL,lease_until=NULL,"
                "last_outcome='complete',updated_at=? WHERE work_id=?", (timestamp, work_id))
            conn.execute(
                "UPDATE board_scan_generations SET pages_completed=pages_completed+1,"
                "rows_seen=rows_seen+?,india_count=india_count+?,total_reported=MAX(total_reported,?),"
                "newest_published=?,snapshot_xor=?,updated_at=? WHERE scan_id=?",
                (int(result.get("page_rows") or 0), int(result.get("india_count") or 0),
                 int(result.get("total") or 0), newest, aggregate_xor, timestamp, row["scan_id"]),
            )
            if next_continuation is not None:
                page_index = int(row["page_index"]) + 1
                conn.execute(
                    "INSERT OR IGNORE INTO board_page_work "
                    "(work_id,scan_id,page_index,continuation,state,next_attempt_at,created_at,updated_at) "
                    "VALUES(?,?,?,?,'pending',?,?,?)",
                    (_work_id(row["scan_id"], page_index), row["scan_id"], page_index,
                     json.dumps(next_continuation, separators=(",", ":")),
                     timestamp, timestamp, timestamp),
                )
            else:
                conn.execute(
                    "UPDATE board_scan_generations SET state='finalizing',"
                    "terminal_reason='end',terminal_result=?,updated_at=? WHERE scan_id=?",
                    (json.dumps(dict(result), separators=(",", ":"), default=str),
                     timestamp, row["scan_id"]))
                terminal = row["scan_id"]
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if terminal:
        _finalize(terminal, now=timestamp)
    return True


def _finalize(scan_id, *, now=None):
    """Publish a terminal board result, then make the generation complete."""
    timestamp = _now(now)
    with rdb._lock:
        row = rdb.connect().execute(
            "SELECT * FROM board_scan_generations WHERE scan_id=? AND state='finalizing'",
            (scan_id,)).fetchone()
    if not row:
        return False
    terminal = dict(row)
    final_result = json.loads(terminal.get("terminal_result") or "{}")
    board = json.loads(terminal["board_payload"])
    india_count = int(terminal["india_count"] or 0)
    total = int(terminal["total_reported"] or terminal["rows_seen"] or 0)
    outcome = final_result.get("outcome") or ("empty" if not total else "changed")
    if outcome == "empty" and int(terminal["rows_seen"] or 0):
        # `terminal_result` is the LAST page. A walk can end on an empty page (Lever with a
        # multiple of its page size, Taleo whose total counts rows it does not show); the
        # board is empty only when no page of the generation held a row.
        outcome = "changed"
    board_result = {
        "board": board, "ok": True, "outcome": outcome,
        "india_count": india_count, "total": total,
        "last_india_seen": terminal["newest_published"],
        "tech_heavy": total >= 5 and india_count >= 5 and india_count / max(total, 1) >= .30,
        "etag_changed": outcome != "not_modified",
        "etag": final_result.get("etag"),
        "validator_scope": final_result.get("validator_scope"),
        "classification_version": final_result.get("classification_version"),
    }
    if outcome != "not_modified":
        board_result["snapshot_fingerprint"] = f"sum-v1:{terminal['snapshot_xor']}"
    from src.registry import boards
    boards.record_board_results(terminal["kind"], [board_result], now=timestamp)
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            "UPDATE board_scan_generations SET state='complete',updated_at=? "
            "WHERE scan_id=? AND state='finalizing'", (timestamp, scan_id)).rowcount or 0
        conn.commit()
    return bool(changed)


def counts(kind=None):
    where, args = (" WHERE kind=?", (kind,)) if kind else ("", ())
    with rdb._lock:
        conn = rdb.connect()
        generations = {row["state"]: int(row["n"]) for row in conn.execute(
            "SELECT state,COUNT(*) n FROM board_scan_generations" + where + " GROUP BY state",
            args)}
    return {"generations": generations}
