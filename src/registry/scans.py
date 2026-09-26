"""Durable scan generations for every paginated aggregator.

The recurring schedule belongs to a page-one query/feed root.  Page, offset and cursor work
is generated one item at a time and disappears when the generation observes its provider's
terminal rule.  This prevents continuation pages from acquiring their own cadence and makes
an interrupted traversal resumable without overlapping the same root.
"""
from __future__ import annotations

import hashlib
import json
import time

from src.registry import db as rdb
from src.registry.listing_tiers import jitter, tier_interval_seconds


def _now(value=None):
    return int(time.time() if value is None else value)


def _generation_id(root_id, scheduled_at):
    raw = f"{root_id}\0{int(scheduled_at)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _work_id(generation_id, page_index):
    return f"{generation_id}:{int(page_index)}"


def migrate_page_targets(providers=None):
    """Retire legacy permanent page>1 targets; page one remains the recurring root."""
    args = []
    where = "page>1 AND is_active=1"
    if providers:
        values = list(providers) if not isinstance(providers, str) else [providers]
        where += " AND provider IN (" + ",".join("?" for _ in values) + ")"
        args.extend(values)
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            "UPDATE listing_targets SET is_active=0,last_status='scan_continuation',"
            "lease_owner=NULL,lease_until=NULL WHERE " + where, args,
        ).rowcount or 0
        conn.commit()
    return changed


def start_due_generations(provider, limit=8, *, now=None):
    """Atomically turn due recurring roots into active page-one work."""
    timestamp = _now(now)
    providers = list(provider) if isinstance(provider, (list, tuple, set)) else [provider]
    if not providers or int(limit) <= 0:
        return 0
    q = ",".join("?" for _ in providers)
    started = 0
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            roots = conn.execute(
                f"""SELECT t.* FROM listing_targets t
                    WHERE t.is_active=1 AND t.page=1 AND t.provider IN ({q})
                      AND t.next_poll_at<=?
                      AND NOT EXISTS (
                        SELECT 1 FROM scan_generations g
                        WHERE g.root_target_id=t.id AND g.state='active')
                    ORDER BY t.next_poll_at,t.id LIMIT ?""",
                (*providers, timestamp, int(limit)),
            ).fetchall()
            for row in roots:
                root = dict(row)
                scheduled = int(root.get("next_poll_at") or timestamp)
                generation_id = _generation_id(root["id"], scheduled)
                interval = tier_interval_seconds(root.get("poll_tier") or "fast")
                # Cadence remains anchored to the intended schedule, but an overdue root starts
                # a fresh bounded recovery generation now.  Giving it an already-expired
                # deadline would prevent the coverage watermark from ever catching up.
                deadline = timestamp + interval
                continuation = {
                    "page": 1,
                    "cursor": None,
                    "offset": 0,
                    "old_page_streak": 0,
                }
                conn.execute(
                    "INSERT OR IGNORE INTO scan_generations "
                    "(generation_id,root_target_id,provider,scheduled_at,deadline_at,state,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,'active',?,?)",
                    (generation_id, root["id"], root["provider"], scheduled, deadline,
                     timestamp, timestamp),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO scan_work "
                    "(work_id,generation_id,provider,page_index,continuation,state,"
                    "next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?,?)",
                    (_work_id(generation_id, 1), generation_id, root["provider"], 1,
                     json.dumps(continuation, separators=(",", ":")), timestamp,
                     timestamp, timestamp),
                )
                # Anchor the next due time to the intended schedule now.  The active-generation
                # uniqueness constraint prevents overlap if this generation runs past it.
                conn.execute(
                    "UPDATE listing_targets SET next_poll_at=?,lease_owner=NULL,lease_until=NULL "
                    "WHERE id=?",
                    (scheduled + jitter(root["id"], interval), root["id"]),
                )
                started += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return started


def claim(provider, limit, *, owner, now=None, lease_seconds=300, kind=None):
    timestamp = _now(now)
    providers = list(provider) if isinstance(provider, (list, tuple, set)) else [provider]
    if not providers or int(limit) <= 0:
        return []
    q = ",".join("?" for _ in providers)
    kind_where = " AND t.kind=?" if kind is not None else ""
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Work past its useful scan window must not sit oldest-first forever or keep spending
            # requests.  Preserve an explicit incomplete generation so the unchanged coverage
            # watermark drives the next generation's catch-up lookback.
            expired = conn.execute(
                f"""SELECT g.generation_id FROM scan_generations g
                    WHERE g.provider IN ({q}) AND g.state='active' AND g.deadline_at<=?""",
                (*providers, timestamp),
            ).fetchall()
            expired_ids = [row["generation_id"] for row in expired]
            if expired_ids:
                marks = ",".join("?" for _ in expired_ids)
                conn.execute(
                    f"UPDATE scan_work SET state='dead',lease_owner=NULL,lease_until=NULL,"
                    f"last_outcome='deadline_expired',updated_at=? WHERE generation_id IN "
                    f"({marks}) AND state NOT IN ('complete','dead')",
                    (timestamp, *expired_ids),
                )
                conn.execute(
                    f"UPDATE scan_generations SET state='incomplete',"
                    f"terminal_reason='deadline_expired',updated_at=? WHERE generation_id IN "
                    f"({marks})",
                    (timestamp, *expired_ids),
                )
            conn.execute(
                "UPDATE scan_work SET state='retry_wait',lease_owner=NULL,lease_until=NULL,"
                "updated_at=? WHERE state='leased' AND lease_until<?", (timestamp, timestamp))
            rows = conn.execute(
                f"""SELECT w.*,g.root_target_id,g.scheduled_at,g.deadline_at,t.*
                    FROM scan_work w
                    JOIN scan_generations g ON g.generation_id=w.generation_id
                    JOIN listing_targets t ON t.id=g.root_target_id
                    WHERE w.provider IN ({q}) AND g.state='active'{kind_where}
                      AND w.state IN ('pending','retry_wait') AND w.next_attempt_at<=?
                    ORDER BY g.deadline_at,w.next_attempt_at,w.created_at LIMIT ?""",
                (*providers, *((str(kind),) if kind is not None else ()),
                 timestamp, int(limit)),
            ).fetchall()
            ids = [row["work_id"] for row in rows]
            if ids:
                marks = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE scan_work SET state='leased',lease_owner=?,lease_until=?,"
                    f"updated_at=? WHERE work_id IN ({marks})",
                    (owner, timestamp + int(lease_seconds), timestamp, *ids),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    out = []
    for row in rows:
        item = dict(row)
        item["continuation"] = json.loads(item["continuation"])
        out.append(item)
    return out


def release(work_id, *, owner, now=None):
    timestamp = _now(now)
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            "UPDATE scan_work SET state='pending',lease_owner=NULL,lease_until=NULL,updated_at=? "
            "WHERE work_id=? AND state='leased' AND lease_owner=?",
            (timestamp, work_id, owner),
        ).rowcount or 0
        conn.commit()
    return changed


def retry(work_id, *, owner, outcome="failed", error=None, now=None, max_attempts=8,
          failure_kind="transient", retry_after_at=None, classify_provider=True):
    """Back off one page.  ``classify_provider=False`` keeps the provider breaker out of it:
    an exception inside our own fetch code is not evidence that the provider is unhealthy."""
    timestamp = _now(now)
    with rdb._lock:
        conn = rdb.connect()
        row = conn.execute(
            """SELECT w.attempts,w.provider,g.root_target_id,g.deadline_at
               FROM scan_work w JOIN scan_generations g
                 ON g.generation_id=w.generation_id
               WHERE w.work_id=? AND w.lease_owner=?""",
            (work_id, owner),
        ).fetchone()
        if not row:
            return None
        attempts = int(row[0] or 0) + 1
        delay = min(1800, 30 * (2 ** min(attempts - 1, 6)))
        deadline = int(row["deadline_at"] or 0)
        state = ("dead" if attempts >= int(max_attempts) or
                 (deadline and timestamp + delay >= deadline) else "retry_wait")
        next_attempt = min(timestamp + delay, deadline) if deadline else timestamp + delay
        conn.execute(
            "UPDATE scan_work SET state=?,attempts=?,next_attempt_at=?,lease_owner=NULL,"
            "lease_until=NULL,last_outcome=?,last_error=?,updated_at=? WHERE work_id=?",
            (state, attempts, next_attempt, str(outcome), str(error or "")[:300] or None,
             timestamp, work_id),
        )
        if state == "dead":
            conn.execute(
                "UPDATE scan_generations SET state='incomplete',terminal_reason=?,"
                "updated_at=? WHERE generation_id=(SELECT generation_id FROM scan_work "
                "WHERE work_id=?)",
                ("deadline_expired" if deadline and next_attempt >= deadline
                 else "retry_exhausted", timestamp, work_id),
            )
        conn.commit()
    if not classify_provider:
        return state
    from src.registry import health
    health.classify_provider_batch(str(row["provider"]), [{
        "target_id": str(row["root_target_id"]), "outcome": str(outcome),
        "failure_kind": str(failure_kind or "transient"),
        "retry_after_at": int(retry_after_at or 0),
    }], now=timestamp)
    return state


def complete(work_id, *, owner, rows_seen=0, new_rows=0, next_continuation=None,
             terminal_reason=None, now=None):
    """Complete one page and atomically create its sole continuation or close the scan."""
    timestamp = _now(now)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM scan_work WHERE work_id=? AND state='leased' AND lease_owner=?",
                (work_id, owner),
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            work = dict(row)
            conn.execute(
                "UPDATE scan_work SET state='complete',lease_owner=NULL,lease_until=NULL,"
                "last_outcome='complete',updated_at=? WHERE work_id=?", (timestamp, work_id))
            conn.execute(
                "UPDATE scan_generations SET pages_completed=pages_completed+1,"
                "rows_seen=rows_seen+?,new_rows=new_rows+?,updated_at=? WHERE generation_id=?",
                (int(rows_seen or 0), int(new_rows or 0), timestamp, work["generation_id"]),
            )
            if next_continuation is not None:
                page_index = int(work["page_index"]) + 1
                conn.execute(
                    "INSERT OR IGNORE INTO scan_work "
                    "(work_id,generation_id,provider,page_index,continuation,state,"
                    "next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?,?)",
                    (_work_id(work["generation_id"], page_index), work["generation_id"],
                     work["provider"], page_index,
                     json.dumps(next_continuation, separators=(",", ":")), timestamp,
                     timestamp, timestamp),
                )
            else:
                conn.execute(
                    "UPDATE scan_generations SET state='complete',terminal_reason=?,updated_at=? "
                    "WHERE generation_id=?",
                    (str(terminal_reason or "provider_terminal"), timestamp,
                     work["generation_id"]),
                )
                gen = conn.execute(
                    "SELECT root_target_id,rows_seen,new_rows FROM scan_generations "
                    "WHERE generation_id=?", (work["generation_id"],),
                ).fetchone()
                root = conn.execute(
                    "SELECT * FROM listing_targets WHERE id=?", (gen["root_target_id"],),
                ).fetchone()
                # Scan-level outcome owns tier/yield. Continuation pages never promote
                # themselves and a completed zero-row scan is healthy empty, not exhaustion.
                from src.registry.listing_tiers import apply_result
                from src.registry.outcomes import normalize_result
                result = normalize_result(ok=True, empty=not int(gen["rows_seen"] or 0))
                cols = apply_result(dict(root), result=result,
                                    rows_seen=int(gen["rows_seen"] or 0),
                                    new_rows=int(gen["new_rows"] or 0), exhausted=False,
                                    now=timestamp)
                # Preserve schedule anchoring already assigned at generation start.
                cols.pop("next_poll_at", None)
                sets = ",".join(f"{key}=?" for key in cols)
                conn.execute(
                    f"UPDATE listing_targets SET {sets} WHERE id=?",
                    (*cols.values(), gen["root_target_id"]),
                )
            provider = work["provider"]
            root_target_id = conn.execute(
                "SELECT root_target_id FROM scan_generations WHERE generation_id=?",
                (work["generation_id"],),
            ).fetchone()[0]
            conn.commit()
            from src.registry import health
            health.classify_provider_batch(str(provider), [{
                "target_id": str(root_target_id),
                "outcome": "changed" if int(rows_seen or 0) else "empty",
                "failure_kind": None,
            }], now=timestamp)
            return True
        except Exception:
            conn.rollback()
            raise


def counts(provider=None):
    args = []
    where = ""
    if provider:
        where = " WHERE provider=?"
        args.append(provider)
    with rdb._lock:
        conn = rdb.connect()
        work = {row["state"]: int(row["n"]) for row in conn.execute(
            "SELECT state,COUNT(*) n FROM scan_work" + where + " GROUP BY state", args)}
        generations = {row["state"]: int(row["n"]) for row in conn.execute(
            "SELECT state,COUNT(*) n FROM scan_generations" + where + " GROUP BY state", args)}
    return {"work": work, "generations": generations}
