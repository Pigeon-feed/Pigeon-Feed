"""Board registry operations over SQLite: due-board reads, batched result writes,
bootstrap-from-Mongo, and BigQuery seed upserts.

The two tables (ats_boards / workday_boards) differ only in their identity columns;
all polling logic is shared and parameterized by `kind` ("ats" | "workday").
"""
import time

from src.config import Config, logger
from src.registry import db as rdb
from src.registry import health
from src.registry.contracts import (INDIA_CLASSIFICATION_VERSION,
                                    RECOVERY_MAX_ACTIVE_BOARDS,
                                    RECOVERY_VISITS_PER_HOUR)
from src.registry.tiering import (apply_result, compute_tier, jitter,
                                  spread_offset, tier_interval_seconds)
from src.registry.outcomes import normalize_result

_TABLES = {"ats": rdb.ATS_TABLE, "workday": rdb.WORKDAY_TABLE}
# identity columns per kind (everything else is shared polling state)
_IDENTITY = {"ats": ("ats", "slug", "company_name", "board_url"),
             "workday": ("host", "tenant", "site", "company_name")}
# shared polling/state columns (present on both tables)
_POLL_COLS = ("total_count", "india_count", "has_india", "is_blocked", "is_active",
              "last_india_seen", "last_checked_at", "last_status",
              "consecutive_failures", "probation_checks", "poll_tier", "etag",
              "fetch_outcome", "failure_kind", "health_state", "last_success_at",
              "retry_after_at", "validator_scope", "classification_version",
              "snapshot_fingerprint", "recovery_pending", "first_observed_at",
              "lease_owner", "lease_until", "next_poll_at", "added_at", "source")


def _now():
    return int(time.time())


def _table(kind):
    try:
        return _TABLES[kind]
    except KeyError:
        raise ValueError(f"unknown registry kind: {kind!r}")


def _all_cols(kind):
    return ["id"] + list(_IDENTITY[kind]) + list(_POLL_COLS)


# ---------------------------------------------------------------- reads
def get_due_boards(kind, limit, now=None):
    """Active boards whose next_poll_at has arrived, soonest-due first, capped at `limit`.
    The cap is what bounds a run's wall-clock + memory."""
    now = now if now is not None else _now()
    table = _table(kind)
    limit = max(0, int(limit))
    with rdb._lock:
        conn = rdb.connect()
        # Cold/rebaseline first visits get a bounded 75% lane. The remaining quarter protects
        # already-productive work and retries; either lane may borrow unused capacity.
        recovery_cap = min(limit, int(limit * .75))
        recovery = [dict(r) for r in conn.execute(
            f"SELECT * FROM {table} WHERE is_active=1 AND recovery_pending=1 "
            "AND COALESCE(lease_until,0)<=? "
            "AND next_poll_at<=? ORDER BY next_poll_at ASC LIMIT ?",
            (now, now, max(limit, limit * 4)),
        ).fetchall()]
        regular = [dict(r) for r in conn.execute(
            f"SELECT * FROM {table} WHERE is_active=1 AND recovery_pending=0 "
            "AND COALESCE(lease_until,0)<=? "
            "AND next_poll_at<=? ORDER BY next_poll_at ASC LIMIT ?",
            (now, now, max(limit, limit * 4)),
        ).fetchall()]
    provider_of = ((lambda row: f"ats:{row.get('ats')}") if kind == "ats"
                   else (lambda row: f"workday:{str(row.get('host') or '').lower()}"))
    recovery = health.filter_provider_eligible(recovery, provider_of, now=now)
    regular = health.filter_provider_eligible(regular, provider_of, now=now)
    selected = recovery[:recovery_cap]
    selected.extend(regular[:limit - len(selected)])
    selected_ids = {r["id"] for r in selected}
    extras = sorted(
        (r for r in recovery + regular if r["id"] not in selected_ids),
        key=lambda row: row["next_poll_at"],
    )
    selected.extend(extras[:limit - len(selected)])
    return sorted(selected, key=lambda row: row["next_poll_at"])


def claim_due_boards(kind, limit, *, owner, now=None, lease_seconds=180):
    """Atomically lease due boards to one dispatcher worker.

    ``next_poll_at`` remains the durable schedule.  A lease is only temporary ownership of
    one attempt; an expired worker is recovered without changing cadence or failure history.
    """
    now = now if now is not None else _now()
    owner = str(owner or "").strip()
    if not owner:
        raise ValueError("board claim owner is required")
    candidates = get_due_boards(kind, max(0, int(limit)) * 4, now=now)
    if not candidates or int(limit) <= 0:
        return []
    claimed = []
    table = _table(kind)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row in candidates:
                if len(claimed) >= int(limit):
                    break
                changed = conn.execute(
                    f"UPDATE {table} SET lease_owner=?, lease_until=? "
                    "WHERE id=? AND is_active=1 AND next_poll_at<=? "
                    "AND COALESCE(lease_until,0)<=?",
                    (owner, now + max(1, int(lease_seconds)), row["id"], now, now),
                ).rowcount
                if changed:
                    claimed.append({**row, "lease_owner": owner,
                                    "lease_until": now + max(1, int(lease_seconds))})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return claimed


def release_board_claim(kind, board_id, *, owner=None):
    """Release an unfinished attempt without changing its durable due time."""
    where, args = "id=?", [board_id]
    if owner is not None:
        where += " AND lease_owner=?"
        args.append(str(owner))
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            f"UPDATE {_table(kind)} SET lease_owner=NULL, lease_until=NULL WHERE {where}", args
        ).rowcount or 0
        conn.commit()
    return changed


def retry_board_claim(kind, board_id, *, owner, attempts, now=None, base_seconds=60,
                      max_seconds=3600):
    """Back off one board after its fetch raised, without touching its health fields.

    A recurring board is never "dead": after the cap it keeps being retried once per
    ``max_seconds``.  ``attempts`` is the consecutive exception count kept by the caller.
    """
    now = now if now is not None else _now()
    delay = min(int(max_seconds), int(base_seconds) * (2 ** min(max(int(attempts), 1) - 1, 10)))
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            f"UPDATE {_table(kind)} SET lease_owner=NULL, lease_until=NULL, "
            "next_poll_at=MAX(next_poll_at, ?) WHERE id=? AND lease_owner=?",
            (now + delay, board_id, str(owner)),
        ).rowcount or 0
        conn.commit()
    return delay if changed else None


def count_due_boards(kind, now=None):
    """How many boards are due IN TOTAL, ignoring the per-tick cap.

    `get_due_boards` returns at most `limit` rows, so a caller cannot tell "exactly enough work"
    from "far more work than we can do". That difference was invisible for a long time and it
    mattered: the ATS queue was running about 8x oversubscribed, which is why every tick took a
    full batch and produced a spike. Log this against the batch size and a backlog is obvious.

    Leased rows are excluded: a board already claimed by a worker is in progress, not waiting.
    Counting it made the backlog look larger than the work that can still be claimed.
    """
    now = now if now is not None else _now()
    with rdb._lock:
        return rdb.connect().execute(
            f"SELECT COUNT(*) FROM {_table(kind)} WHERE is_active=1 AND next_poll_at<=? "
            "AND COALESCE(lease_until,0)<=?",
            (now, now)).fetchone()[0]


def count_boards(kind):
    with rdb._lock:
        return rdb.connect().execute(f"SELECT COUNT(*) FROM {_table(kind)}").fetchone()[0]


# ---------------------------------------------------------------- writes
def record_board_results(kind, results, now=None):
    """Apply tiering to each scrape outcome and write ALL updates in ONE transaction
    (never per-thread writes -> no SQLite lock contention).

    results: iterable of {"board": <row dict from get_due_boards>, "india_count": int,
             "total": int, "ok": bool, "tech_heavy": bool, "etag_changed": bool,
             "etag": str|None}. Returns the number of boards updated.
    """
    now = now if now is not None else _now()
    table = _table(kind)
    results = list(results)
    updates = []
    observations = {}
    for r in results:
        board = r["board"]
        normalized = normalize_result(
            outcome=r.get("outcome"), failure_kind=r.get("failure_kind"),
            ok=r.get("ok", True), empty=bool(r.get("ok", True) and not r.get("total")),
            not_modified=r.get("etag_changed") is False,
            partial=r.get("partial", False), deferred=r.get("deferred", False),
            retry_after_at=r.get("retry_after_at"),
        )
        upd = apply_result(board, india_count=r.get("india_count", 0),
                           ok=r.get("ok", True), total=r.get("total", 0), now=now,
                           last_india_seen=r.get("last_india_seen"),
                           tech_heavy=r.get("tech_heavy", False),
                           etag_changed=r.get("etag_changed", True), result=normalized)
        # Persist the new ETag (fetcher returns it; None for non-cacheable platforms)
        # Presence matters: a full 200 response without a validator must CLEAR the old
        # validator.  Otherwise a later conditional request can validate a different
        # representation against stale state.
        if "etag" in r and normalized.outcome.value not in {"failed", "partial"}:
            upd["etag"] = r.get("etag")
        for field in ("validator_scope", "classification_version", "snapshot_fingerprint"):
            if normalized.outcome.value == "partial" and field == "snapshot_fingerprint":
                continue
            if r.get(field) is not None:
                upd[field] = r[field]
        if kind == "ats" and normalized.outcome.value not in {"failed", "partial"}:
            if "zappy_frontier_ms" in r and r.get("zappy_frontier_ms") is not None:
                incoming = (int(r["zappy_frontier_ms"]), str(r.get("zappy_frontier_id") or ""))
                existing = (int(board.get("zappy_frontier_ms") or 0),
                            str(board.get("zappy_frontier_id") or ""))
                if incoming >= existing:
                    upd["zappy_frontier_ms"], upd["zappy_frontier_id"] = incoming
        cols = list(upd.keys())
        updates.append((", ".join(f"{c}=?" for c in cols),
                        [upd[c] for c in cols] + [board["id"]]))
        provider = (f"ats:{board.get('ats')}" if kind == "ats"
                    else f"workday:{str(board.get('host') or '').lower()}")
        observations.setdefault(provider, []).append({
            "target_id": board["id"], "outcome": normalized.outcome.value,
            "failure_kind": normalized.failure_kind.value if normalized.failure_kind else None,
            "retry_after_at": normalized.retry_after_at,
        })
    if not updates:
        return 0
    # RETIREMENT WINS OVER AN IN-FLIGHT RESULT. reconcile_from_mongo and the source runs are
    # independent scheduler jobs sharing a 3-worker pool (main.py), so they overlap: a run can
    # read a board as due, reconcile can retire it mid-fetch, and this write -- whose success
    # path sets is_active=1 -- would resurrect a board the catalog says is gone. It then stuck,
    # because the next reconcile early-returns on an unchanged fingerprint and never re-retires.
    # Guarding on last_status skips exactly those rows and leaves every other update untouched.
    with rdb._lock:
        conn = rdb.connect()
        updated = 0
        for set_clause, params in updates:
            updated += conn.execute(
                f"UPDATE {table} SET {set_clause}, lease_owner=NULL, lease_until=NULL "
                f"WHERE id=? AND COALESCE(last_status, '') != 'retired'", params).rowcount or 0
        conn.commit()
    for provider, batch in observations.items():
        health.classify_provider_batch(provider, batch, now=now)
    return updated


# ---------------------------------------------------------------- seeding
def _first_not_none(*vals):
    """First value that is not None (0 and "" are real values, unlike with `or`)."""
    for v in vals:
        if v is not None:
            return v
    return None


def _epoch(dt):
    if dt is None:
        return None
    try:
        return int(dt.timestamp())
    except Exception:
        return None


def _mongo_to_row(kind, d, now):
    """Map a durable-catalog Mongo doc -> a SQLite row, initializing polling state.
    last_india_seen is seeded from last_checked_at when the board had India (best signal
    we have), so its starting tier is right; first poll is spread across the tier window."""
    has_india = 1 if d.get("has_india") else 0
    last_checked = _epoch(d.get("last_checked_at"))
    if has_india:
        last_india = last_checked
        tier = compute_tier(last_india, now)
    else:
        # Mongo ALREADY checked this board and saw no India job -> don't put it in aggressive
        # "new" probation (that's for never-checked seeds). Seed it 'dormant' so the initial
        # sweep prioritizes the boards that actually yield India jobs; the dormant cadence
        # (POLL_DORMANT_H, capped at 20h) still re-checks it in case it starts hiring in India.
        last_india = None
        tier = "dormant"
    row = {
        "id": d.get("_id"),
        "company_name": d.get("company_name"),
        # Explicit None checks: the two importers use different field names, but a genuine
        # `total_count: 0` is a real value, not "missing" -- an `or` chain silently replaced
        # it with whatever `total` held.
        "total_count": int(_first_not_none(d.get("total_count"), d.get("total"), 0)),
        "india_count": int(d.get("india_count") or 0),
        "has_india": has_india,
        "is_blocked": 1 if d.get("is_blocked") else 0,
        "is_active": 0 if d.get("is_active") is False else 1,
        "last_india_seen": last_india,
        "last_checked_at": last_checked,
        "last_status": None,
        "consecutive_failures": 0,
        "probation_checks": 0,
        "poll_tier": tier,
        "health_state": "closed",
        "fetch_outcome": None,
        "failure_kind": None,
        "last_success_at": last_checked,
        "retry_after_at": None,
        "recovery_pending": 1,
        "first_observed_at": None,
        "next_poll_at": now + spread_offset(str(d.get("_id")), tier_interval_seconds(tier)),
        "added_at": _epoch(d.get("added_at")) or now,
        "source": "migrated",
    }
    if kind == "ats":
        row.update(ats=d.get("ats"), slug=d.get("slug"), board_url=d.get("board_url"))
    else:
        row.update(host=d.get("host"), tenant=d.get("tenant"), site=d.get("site"))
    return row


def _insert_rows(kind, rows, *, replace=True):
    if not rows:
        return 0
    cols = _all_cols(kind)
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    sql = (f"{verb} INTO {_table(kind)} ({', '.join(cols)}) "
           f"VALUES ({', '.join('?' for _ in cols)})")
    with rdb._lock:
        conn = rdb.connect()
        conn.executemany(sql, [[r.get(c) for c in cols] for r in rows])
        conn.commit()
    return len(rows)


def dedupe_workday_case_duplicates(now=None):
    """Keep one active board per Workday (host, tenant, site) compared case-insensitively.

    The catalog holds the same career site under different letter case (release soak: 49 of
    176 rows, e.g. amgen/Careers and amgen/careers).  Workday serves both paths, so each copy
    was polled and walked separately (43 pages each), doubling tenant load and detail work.
    Losers are switched off with ``last_status='duplicate'``, never deleted.  Candidates are
    the active rows plus earlier duplicates, so if the kept board is later retired by the
    catalog, a duplicate takes over instead of the career site disappearing.
    """
    now = now if now is not None else _now()
    with rdb._lock:
        conn = rdb.connect()
        rows = conn.execute(
            "SELECT id,host,tenant,site,is_active,last_status,last_success_at,india_count "
            "FROM workday_boards WHERE is_active=1 OR last_status='duplicate'").fetchall()
        groups = {}
        for row in rows:
            key = tuple(str(row[field] or "").strip().lower()
                        for field in ("host", "tenant", "site"))
            groups.setdefault(key, []).append(row)
        switched_off = 0
        for members in groups.values():
            if len(members) < 2 and not (members and members[0]["last_status"] == "duplicate"):
                continue
            winner = sorted(members, key=lambda r: (
                0 if r["is_active"] and r["last_status"] != "duplicate" else 1,
                -int(r["last_success_at"] or 0), -int(r["india_count"] or 0), str(r["id"]),
            ))[0]
            if winner["last_status"] == "duplicate":
                conn.execute(
                    "UPDATE workday_boards SET is_active=1, last_status=NULL, recovery_pending=1,"
                    " next_poll_at=? WHERE id=?", (now, winner["id"]))
            for row in members:
                if row["id"] != winner["id"] and row["is_active"]:
                    conn.execute(
                        "UPDATE workday_boards SET is_active=0, last_status='duplicate' "
                        "WHERE id=?", (row["id"],))
                    switched_off += 1
        conn.commit()
    if switched_off:
        logger.warning("Workday case-duplicate boards switched off", extra={
            "service": "Registry", "event_category": "reconcile", "kind": "workday",
            "switched_off": switched_off})
    return switched_off


def _recovery_group(kind, doc):
    """The shared upstream host a board is fetched from: ATS vendor, or Workday host."""
    if kind == "ats":
        return str(doc.get("ats") or str(doc.get("_id") or "").split(":", 1)[0]).lower()
    return str(doc.get("host") or "").lower()


def bootstrap_from_mongo(kind, mongo_col, now=None, *, allow_cold_recovery=None):
    """Deliberately recover an empty registry from the durable catalog in bounded chunks."""
    marker = f"{kind}_bootstrap_state"
    current = count_boards(kind)
    if current > 0 and _meta_get(marker) != "in_progress":
        _meta_set(marker, "complete")
        return 0
    now = now if now is not None else _now()
    total = int(mongo_col.count_documents({}))
    if not total:
        return 0
    allowed = (getattr(Config, "REGISTRY_ALLOW_COLD_RECOVERY", False)
               if allow_cold_recovery is None else bool(allow_cold_recovery))
    if not allowed:
        raise RuntimeError(
            f"cold_registry_detected:{kind}: {total} catalog rows require explicit recovery"
        )
    active = int(mongo_col.count_documents({"is_active": {"$ne": False}}))
    if kind == "ats" and active > RECOVERY_MAX_ACTIVE_BOARDS:
        raise RuntimeError(
            f"cold_registry_capacity_exceeded:{active}>{RECOVERY_MAX_ACTIVE_BOARDS}"
        )
    logger.critical("Cold registry recovery authorized", extra={
        "event": "cold_registry_detected", "service": "Registry", "kind": kind,
        "catalog_rows": total, "active_rows": active,
        "release_per_hour": RECOVERY_VISITS_PER_HOUR,
    })
    _meta_set(marker, "in_progress")
    inserted = 0
    # Interleave vendors across the recovery window.  `_id` order put every `as:*` board
    # first, so the first ~3,900 due boards were all Ashby and the other vendors waited hours
    # behind one host's in-flight limit.  A vendor's k-th of n boards (k from 0) is due at
    # k / n of the window, so every vendor starts at once and drains evenly, while the total
    # release rate stays RECOVERY_VISITS_PER_HOUR.
    group_sizes = {}
    for doc in mongo_col.find({"is_active": {"$ne": False}}, {"_id": 1, "ats": 1, "host": 1}):
        key = _recovery_group(kind, doc)
        group_sizes[key] = group_sizes.get(key, 0) + 1
    window = active * 3600 / RECOVERY_VISITS_PER_HOUR
    group_seen = {}
    batch = []
    cursor = mongo_col.find({}).sort("_id", 1)
    for doc in cursor:
        row = _mongo_to_row(kind, doc, now)
        if row["is_active"]:
            row["poll_tier"] = "new"
            row["recovery_pending"] = 1
            row["classification_version"] = None
            row["etag"] = None
            key = _recovery_group(kind, doc)
            ordinal = group_seen.get(key, 0)
            group_seen[key] = ordinal + 1
            size = max(group_sizes.get(key, 0), ordinal + 1)
            row["next_poll_at"] = now + int(window * ordinal / size)
        batch.append(row)
        if len(batch) >= 500:
            inserted += _insert_rows(kind, batch, replace=False)
            batch = []
    if batch:
        inserted += _insert_rows(kind, batch, replace=False)
    _meta_set(marker, "complete")
    if kind == "workday":
        dedupe_workday_case_duplicates(now)
    _meta_set(_fp_key(kind), _catalog_fingerprint(mongo_col) or "")   # baseline so reconcile no-ops next
    logger.info("Registry bootstrapped from Mongo catalog", extra={
        "service": "Registry", "event_category": "initialization", "kind": kind,
        "boards": inserted, "recovery_finish_hours": round(active / RECOVERY_VISITS_PER_HOUR, 2)})
    return inserted


# ---------------------------------------------------------------- reconcile (auto Mongo -> SQLite sync)
def _fp_key(kind):
    return f"{kind}_catalog_fp"


def _meta_get(key):
    with rdb._lock:
        row = rdb.connect().execute("SELECT value FROM registry_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None


def _meta_set(key, value):
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("INSERT INTO registry_meta (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        conn.commit()


def _catalog_fingerprint(mongo_col):
    """A cheap change-signal for the Mongo catalog so reconcile can skip the heavy diff when
    nothing changed. Prefers an explicit version the BigQuery importer stamps in a
    `registry_meta` doc (precise + O(1)); falls back to the document count (catches bulk
    add/remove). Returns None only if Mongo is unreachable."""
    try:
        meta = mongo_col.database["registry_meta"].find_one({"_id": f"{mongo_col.name}_version"})
        if meta and meta.get("version") is not None:
            return f"v:{meta['version']}"
    except Exception:
        pass
    try:
        return f"n:{mongo_col.estimated_document_count()}"
    except Exception:
        return None


def _seed_spread_seconds():
    return max(1, int(float(getattr(Config, "REGISTRY_SEED_SPREAD_H", 48)) * 3600))


def _seed_new_boards(kind, docs, now):
    """Insert brand-new catalog boards as 'new' probation, first poll spread across the seed
    window so a large BigQuery batch trickles in (soft launch). INSERT OR IGNORE -> never
    clobbers an existing board's live polling state."""
    if not docs:
        return 0
    window = _seed_spread_seconds()
    rows = []
    for d in docs:
        row = _mongo_to_row(kind, d, now)
        row["poll_tier"] = "new"                       # a freshly discovered board must be probed
        row["source"] = d.get("source") or "reconcile"
        row["next_poll_at"] = now + spread_offset(str(d.get("_id")), window)
        rows.append(row)
    return _insert_rows(kind, rows, replace=False)


def reconcile_from_mongo(kind, mongo_col, now=None):
    """Auto-sync the SQLite polling engine with the durable Mongo catalog WITHOUT clobbering
    polling state: ADD boards new in Mongo (probation, spread), RETIRE boards dropped from
    Mongo (is_active=0), and LEAVE existing boards untouched. This is what lets a BigQuery
    refresh (which updates Mongo from a laptop) reach the running server with no manual step.

    Cheap-guarded: the heavy full-catalog diff runs ONLY when the catalog fingerprint changed
    since the last reconcile, so a routine tick is a near-free no-op when Mongo is unchanged.
    Retirement is skipped if the catalog looks truncated (guards a half-written import from
    nuking the registry). Returns {changed, added, retired, ...}."""
    now = now if now is not None else _now()
    table = _table(kind)
    fp = _catalog_fingerprint(mongo_col)
    if fp is not None and fp == _meta_get(_fp_key(kind)):
        # An unchanged catalog still gets the (cheap) duplicate pass: a warm registry may
        # already hold duplicates from before it existed.
        duplicates = dedupe_workday_case_duplicates(now) if kind == "workday" else 0
        return {"changed": False, "added": 0, "retired": 0, "duplicates": duplicates}

    # Diff on IDs ONLY -- never materialize the whole catalog. Measured at 4,848 boards:
    # full docs peak at 8.2 MB (1,697 B/board) vs 1.6 MB for ids (330 B/board), which
    # extrapolates to 85 MB / 339 MB at 50k / 200k boards on a 1 GB box shared with the
    # pipeline and the embedder. Full documents are then fetched ONLY for the ids that are
    # actually new, which after the first sync is a small set.
    identity_projection = {"_id": 1, "is_active": 1, "company_name": 1}
    for field in _IDENTITY[kind]:
        identity_projection[field] = 1
    catalog_rows = {d.get("_id"): d for d in mongo_col.find({}, identity_projection)}
    mongo_ids = set(catalog_rows)
    with rdb._lock:
        conn = rdb.connect()
        existing = {r[0] for r in conn.execute(f"SELECT id FROM {table}").fetchall()}
        existing_active = int(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE is_active=1"
        ).fetchone()[0])

    # A13's 24-hour recovery rail is also the admission boundary for a warm catalog change.
    # Without this preflight, a healthy retained registry could grow past the only board count
    # that the approved 1,800-first-visits/hour plan can cover, bypassing the cold-start guard
    # entirely.  Validate the complete candidate before *any* insert, activation, retirement,
    # identity update, or fingerprint write so rejection preserves the exact last-known-good
    # schedule.  Workday has no separately approved fixed board-count ceiling; its load remains
    # governed by the shared dispatcher and is deliberately not assigned a guessed limit here.
    candidate_active = sum(1 for doc in catalog_rows.values()
                           if doc.get("is_active") is not False)
    if kind == "ats" and candidate_active > RECOVERY_MAX_ACTIVE_BOARDS:
        logger.error("Registry reconcile candidate rejected by capacity admission", extra={
            "service": "Registry", "event_category": "reconcile", "kind": kind,
            "status": "rejected_capacity", "candidate_active": candidate_active,
            "active_limit": RECOVERY_MAX_ACTIVE_BOARDS,
            "existing_active": existing_active, "mongo_total": len(mongo_ids),
        })
        return {
            "changed": False,
            "added": 0,
            "retired": 0,
            "reactivated": 0,
            "deactivated": 0,
            "mongo_total": len(mongo_ids),
            "candidate_active": candidate_active,
            "active_limit": RECOVERY_MAX_ACTIVE_BOARDS,
            "status": "rejected_capacity",
        }
    new_ids = mongo_ids - existing
    removed = existing - mongo_ids

    new_docs = list(mongo_col.find({"_id": {"$in": list(new_ids)}})) if new_ids else []
    added = _seed_new_boards(kind, new_docs, now)

    # Catalog-owned identity and explicit activation apply to retained rows without touching
    # local cadence, validators, failure streaks, or learned tier state.
    reactivated = deactivated = 0
    with rdb._lock:
        conn = rdb.connect()
        for board_id in (mongo_ids & existing):
            doc = catalog_rows[board_id]
            current = conn.execute(
                f"SELECT is_active,last_status FROM {table} WHERE id=?", (board_id,)
            ).fetchone()
            desired_active = 0 if doc.get("is_active") is False else 1
            if current["last_status"] == "duplicate" and desired_active:
                # The duplicate pass owns these rows; re-activating here would only undo it.
                continue
            sets = {"is_active": desired_active}
            for field in _IDENTITY[kind]:
                if doc.get(field) is not None:
                    sets[field] = doc.get(field)
            if desired_active and not current["is_active"]:
                sets.update(last_status=None, recovery_pending=1,
                            next_poll_at=now + spread_offset(str(board_id), _seed_spread_seconds()))
                reactivated += 1
            elif not desired_active and current["is_active"]:
                sets["last_status"] = "retired"
                deactivated += 1
            conn.execute(
                f"UPDATE {table} SET {', '.join(f'{key}=?' for key in sets)} WHERE id=?",
                list(sets.values()) + [board_id],
            )
        conn.commit()

    retired = 0
    if removed and len(mongo_ids) >= 0.5 * len(existing):   # sane catalog -> honor deletions
        with rdb._lock:
            conn = rdb.connect()
            conn.executemany(
                f"UPDATE {table} SET is_active=0, last_status='retired' WHERE id=?",
                [(i,) for i in removed])
            conn.commit()
        retired = len(removed)
    elif removed:
        logger.warning("Reconcile skipped retirement (catalog looks truncated -- guarding)", extra={
            "service": "Registry", "kind": kind, "would_retire": len(removed),
            "mongo_count": len(mongo_ids), "sqlite_count": len(existing)})

    duplicates = dedupe_workday_case_duplicates(now) if kind == "workday" else 0
    if fp is not None:
        _meta_set(_fp_key(kind), fp)
    logger.info("Registry reconciled from Mongo", extra={
        "service": "Registry", "event_category": "reconcile", "kind": kind,
        "added": added, "retired": retired, "reactivated": reactivated,
        "deactivated": deactivated, "mongo_total": len(mongo_ids)})
    return {"changed": True, "added": added, "retired": retired,
            "reactivated": reactivated, "deactivated": deactivated,
            "duplicates": duplicates, "mongo_total": len(mongo_ids)}


def upsert_seed(kind, seed_rows, now=None):
    """BigQuery import (finalized once the export format exists — see spec §14.3).
    New id -> insert as `new` tier, due soon (spread). Existing id -> refresh identity,
    PRESERVE polling state; release a catalog-retired/config-quarantined board when a changed
    catalog proves it should be attempted. Returns {new, updated}.
    Each seed row must carry `id` (or identity fields) + optional company_name/has_india."""
    now = now if now is not None else _now()
    table = _table(kind)
    new_rows, updated = [], 0
    with rdb._lock:
        conn = rdb.connect()
        # EVERY seed row is isolated. A single malformed row (an unstorable id type, a bad
        # identity value) used to raise straight out of this loop -- so `conn.commit()` below
        # never ran and every UPDATE already applied in earlier iterations was rolled back
        # with it. A bad row must cost exactly that row.
        for s in seed_rows:
            bid = s.get("id")
            try:
                row = conn.execute(
                    f"SELECT is_active, health_state FROM {table} WHERE id=?", (bid,)
                ).fetchone()
                if row is not None:
                    sets = {"source": "bigquery"}
                    for c in _IDENTITY[kind]:
                        if s.get(c) is not None:
                            sets[c] = s.get(c)
                    if row["is_active"] == 0:   # BigQuery re-seeing a dead board == aliveness signal
                        sets.update(is_active=1, consecutive_failures=0,
                                    next_poll_at=now + jitter(bid, tier_interval_seconds("new")))
                    if row["health_state"] == "config_quarantined":
                        sets.update(health_state="closed", consecutive_failures=0,
                                    next_poll_at=now + jitter(bid, tier_interval_seconds("new")))
                    conn.execute(f"UPDATE {table} SET {', '.join(f'{c}=?' for c in sets)} WHERE id=?",
                                 list(sets.values()) + [bid])
                    updated += 1
                else:
                    r = {"id": bid, "source": "bigquery", "added_at": now, "is_active": 1,
                         "poll_tier": "new", "has_india": 1 if s.get("has_india") else 0,
                         "health_state": "closed", "recovery_pending": 1,
                         "next_poll_at": now + spread_offset(str(bid), tier_interval_seconds("new"))}
                    for c in _IDENTITY[kind]:
                        r[c] = s.get(c)
                    new_rows.append(r)
            except Exception:
                logger.warning("Registry seed row rejected", extra={
                    "service": "Registry", "event_category": "seed", "status": "error",
                    "kind": kind, "board_id": str(bid)[:120]}, exc_info=True)
        inserted = 0
        if new_rows:
            cols = _all_cols(kind)
            sql = (f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) "
                   f"VALUES ({', '.join('?' for _ in cols)})")
            # Per-row, NOT executemany: one malformed seed row used to abort the whole batch,
            # and because the commit below never ran, it also rolled back every UPDATE this
            # function had already applied above. A bad row should cost that row.
            for r in new_rows:
                try:
                    conn.execute(sql, [r.get(c) for c in cols])
                    inserted += 1
                except Exception:
                    logger.warning("Registry seed row rejected", extra={
                        "service": "Registry", "event_category": "seed", "status": "error",
                        "kind": kind, "board_id": str(r.get("id"))[:120]}, exc_info=True)
        conn.commit()
    return {"new": inserted, "updated": updated}
