"""Listing-source operations over SQLite: the work queue and the seen-URL cache.

Source-agnostic on purpose. An aggregator always has the same shape — some fetch returns a
set of job URLs, most of which we processed last pass — so nothing here knows what Unstop or
Internshala is. Niche is the first adopter; JobSpy (a target is one term x location query)
and the headed-browser sources (a target is one listing page) fit unchanged.

Concurrency follows the board registry exactly: SQLite is single-writer, so the module-level
RLock in `registry.db` serializes ALL access, reads included. That is cheap here because a
tick does two DB touches (claim the due targets, write their results) around network I/O
that happens outside the lock.
"""
import time

from src.config import Config, logger
from src.registry import db as rdb
from src.registry.listing_tiers import apply_result, seed_next_poll_at

TABLE = "listing_targets"
SEEN = "seen_listings"

_COLS = ("id", "source", "kind", "slug", "page", "poll_tier", "floor_tier", "next_poll_at",
         "last_checked_at", "last_status", "consecutive_failures", "is_active",
         "rows_seen", "new_rows", "total_new", "visits", "added_at")


def _now():
    return int(time.time())


def target_id(source, kind, slug, page):
    return f"{source}:{kind}:{slug}:{page}"


# ---------------------------------------------------------------- targets: reads

def get_due_targets(limit, now=None, source=None):
    """Active targets whose next_poll_at has arrived, soonest-due first, capped at `limit`.

    The cap is what bounds a tick's wall-clock, memory and outbound request rate — it is the
    whole reason this design produces a flat trickle instead of a burst.

    `source` may be one name or a list of them. **An adapter must always pass its own**, because
    this table is SHARED by every listing source. Draining it unfiltered takes whatever happens
    to be due, including another adapter's targets — which then fail (a niche fetcher cannot
    fetch a jobspy target), and get MARKED failed, corrupting a queue the caller does not own.
    Measured 2026-08-06: niche drained unfiltered and produced 43 x `unknown listing source:
    'jobspy'`, backing off 23 jobspy rows it should never have touched.
    """
    now = now if now is not None else _now()
    sql = (f"SELECT * FROM {TABLE} WHERE is_active=1 AND next_poll_at<=?")
    args = [now]
    if source:
        names = [source] if isinstance(source, str) else [s for s in source if s]
        if names:
            sql += f" AND source IN ({','.join('?' * len(names))})"
            args.extend(names)
    sql += " ORDER BY next_poll_at ASC LIMIT ?"
    args.append(int(limit))
    with rdb._lock:
        return [dict(r) for r in rdb.connect().execute(sql, args).fetchall()]


def count_targets(source=None, active_only=False):
    sql = f"SELECT COUNT(*) FROM {TABLE}"
    clauses, args = [], []
    if source:
        clauses.append("source=?")
        args.append(source)
    if active_only:
        clauses.append("is_active=1")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    with rdb._lock:
        return rdb.connect().execute(sql, args).fetchone()[0]


def tier_counts(source=None):
    """{tier: n} over ACTIVE targets — the shape of the queue, for metrics/observability."""
    sql = f"SELECT poll_tier, COUNT(*) FROM {TABLE} WHERE is_active=1"
    args = []
    if source:
        sql += " AND source=?"
        args.append(source)
    sql += " GROUP BY poll_tier"
    with rdb._lock:
        return {r[0]: r[1] for r in rdb.connect().execute(sql, args).fetchall()}


# ---------------------------------------------------------------- targets: writes

def seed_targets(specs, now=None):
    """Idempotently insert targets. `specs` is an iterable of dicts with
    source/kind/slug/page/floor_tier/poll_tier. Existing rows are LEFT ALONE — seeding runs
    on every boot and must never reset live polling state.

    Returns the number of rows actually inserted.
    """
    now = now if now is not None else _now()
    rows = []
    for s in specs:
        tid = target_id(s["source"], s["kind"], s.get("slug", ""), int(s.get("page", 1)))
        rows.append((tid, s["source"], s["kind"], s.get("slug", ""), int(s.get("page", 1)),
                     s.get("poll_tier", "fast"), s.get("floor_tier", "floor"),
                     seed_next_poll_at(tid, now), now))
    if not rows:
        return 0
    with rdb._lock:
        conn = rdb.connect()
        cur = conn.executemany(
            f"INSERT OR IGNORE INTO {TABLE} "
            f"(id, source, kind, slug, page, poll_tier, floor_tier, next_poll_at, added_at) "
            f"VALUES (?,?,?,?,?,?,?,?,?)", rows)
        inserted = cur.rowcount or 0
        # Re-adding a slug that was previously removed must bring it back. INSERT OR IGNORE
        # alone cannot: the row already exists with is_active=0, so the insert is skipped and
        # the slug would stay dead forever. Only rows retired for being UNLISTED are revived --
        # an 'exhausted' page is past the end of its listing and has to earn its way back via
        # ensure_next_page, not via a re-seed.
        ids = [r[0] for r in rows]
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            q = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE {TABLE} SET is_active=1, next_poll_at=? "
                f"WHERE id IN ({q}) AND is_active=0 AND last_status='unlisted'",
                [now] + chunk)
        conn.commit()
        return inserted


def retire_unlisted_targets(specs, now=None):
    """Deactivate targets whose slug has been REMOVED from the seed list.

    Without this, dropping a slug from the code leaves its rows in the queue forever: they are
    still active, still come due, and still get fetched. Removing "it-jobs" mattered precisely
    here — it had grown to 100 discovered pages, a third of the entire queue, and deleting the
    string alone would not have reclaimed a single request.

    Scoped to the SOURCES present in `specs`, so passing one source's list can never retire
    another's. Deactivates rather than deletes, matching how an exhausted page is handled, so
    re-adding a slug later revives its history instead of starting from nothing.
    """
    keep = {(s["source"], s["kind"], s.get("slug", "")) for s in specs}
    sources = {s["source"] for s in specs}
    if not sources:
        return 0
    now = now if now is not None else _now()
    with rdb._lock:
        conn = rdb.connect()
        q = ",".join("?" * len(sources))
        rows = conn.execute(
            f"SELECT DISTINCT source, kind, slug FROM {TABLE} "
            f"WHERE is_active=1 AND source IN ({q})", list(sources)).fetchall()
        drop = [tuple(r) for r in rows if tuple(r) not in keep]
        n = 0
        for src, kind, slug in drop:
            n += conn.execute(
                f"UPDATE {TABLE} SET is_active=0, last_status='unlisted', last_checked_at=? "
                f"WHERE source=? AND kind=? AND slug=?", (now, src, kind, slug)).rowcount or 0
        conn.commit()
    if n:
        logger.info("Retired unlisted listing targets", extra={
            "event": "listing_targets_retired", "service": "Registry", "targets": n,
            "slugs": [f"{s}:{k}:{g}" for s, k, g in drop][:20]})
    return n


def ensure_next_page(target, max_pages, now=None):
    """A full slate means the listing continues, so make sure page N+1 exists.

    Depth is DISCOVERED rather than configured: seeding starts at page 1 of each slug and the
    queue grows to whatever the listing actually is. Measured depths drift constantly (five
    Internshala job categories end by page ~12 while `it-jobs` runs past 160), so a
    hardcoded list would be wrong within a week. `max_pages` stays as a rail against a
    listing that paginates forever.

    Re-activates an existing row: a page that was exhausted when the listing was shorter
    should come back when it grows again.
    """
    now = now if now is not None else _now()
    nxt = int(target.get("page") or 1) + 1
    if nxt > int(max_pages):
        return False
    tid = target_id(target["source"], target["kind"], target.get("slug", ""), nxt)
    with rdb._lock:
        conn = rdb.connect()
        cur = conn.execute(
            f"INSERT OR IGNORE INTO {TABLE} "
            f"(id, source, kind, slug, page, poll_tier, floor_tier, next_poll_at, added_at) "
            f"VALUES (?,?,?,?,?,?,?,?,?)",
            (tid, target["source"], target["kind"], target.get("slug", ""), nxt,
             target.get("poll_tier", "fast"), target.get("floor_tier", "floor"),
             now, now))
        inserted = bool(cur.rowcount)
        if not inserted:
            conn.execute(
                f"UPDATE {TABLE} SET is_active=1, next_poll_at=? "
                f"WHERE id=? AND is_active=0", (now, tid))
        conn.commit()
    return inserted


def record_target_results(results, now=None):
    """Apply the tier policy to each outcome and write every update in ONE transaction.

    results: iterable of {"target": <row dict>, "outcome": str, "rows_seen": int,
             "new_rows": int, "exhausted": bool}. Returns the number of rows updated.

    "outcome" is the pacing vocabulary (src/registry/pacing.py) and is what decides how long a
    failed target waits -- a transport blip costs one cycle, a shape change costs a day. A
    caller that only has the older "ok" boolean still works and paces as TRANSPORT.
    """
    now = now if now is not None else _now()
    updates = []
    for r in results:
        t = r["target"]
        cols = apply_result(t, ok=r.get("ok", False), outcome=r.get("outcome"),
                            rows_seen=r.get("rows_seen", 0),
                            new_rows=r.get("new_rows", 0),
                            exhausted=r.get("exhausted", False), now=now)
        updates.append((cols, t["id"]))
    if not updates:
        return 0
    with rdb._lock:
        conn = rdb.connect()
        for cols, tid in updates:
            sets = ", ".join(f"{k}=?" for k in cols)
            conn.execute(f"UPDATE {TABLE} SET {sets} WHERE id=?",
                         list(cols.values()) + [tid])
        conn.commit()
    return len(updates)


# ---------------------------------------------------------------- seen cache

def filter_new(source, url_hashes, now=None):
    """Given hashes from one page, return the subset we have NOT processed before.

    This is the hot path and the whole point of the cache: it runs before any field
    extraction, so the caller pays ~3ms of URL-only parsing for a page instead of ~116ms of
    full parsing, and pays the rest only for genuinely new rows.

    Also refreshes `last_seen` on the hits, so the TTL tracks "still listed" rather than
    "first discovered" — a job that stays on the board keeps its cache entry alive.
    """
    if not url_hashes:
        return set()
    now = now if now is not None else _now()
    hashes = list(dict.fromkeys(url_hashes))
    known = set()
    with rdb._lock:
        conn = rdb.connect()
        for i in range(0, len(hashes), 400):     # keep well under SQLite's variable limit
            chunk = hashes[i:i + 400]
            q = ",".join("?" * len(chunk))
            known.update(r[0] for r in conn.execute(
                f"SELECT url_hash FROM {SEEN} WHERE url_hash IN ({q})", chunk).fetchall())
        if known:
            seen_now = list(known)
            for i in range(0, len(seen_now), 400):
                chunk = seen_now[i:i + 400]
                q = ",".join("?" * len(chunk))
                conn.execute(f"UPDATE {SEEN} SET last_seen=? WHERE url_hash IN ({q})",
                             [now] + chunk)
        conn.commit()
    return {h for h in hashes if h not in known}


def mark_seen(source, entries, resolved=True, now=None):
    """Record URLs as processed. `entries` is an iterable of (url_hash, url) or
    (url_hash, url, payload_json).

    For one-step sources, call this only AFTER the rows have been successfully handed to the
    pipeline — marking on receipt would mean one transient failure mid-batch loses those jobs
    permanently, "seen" forever without ever having been ingested. The adapter's `commit()`
    hook exists for exactly that ordering.

    For two-step sources (`resolved=False`), the row is NOT being ingested yet, so recording
    it immediately is safe and is what stops the same listing being re-queued every tick.
    """
    now = now if now is not None else _now()
    rows = []
    for e in entries:
        h, u = e[0], e[1]
        payload = e[2] if len(e) > 2 else None
        rows.append((h, source, u, now, now, 1 if resolved else 0, payload))
    if not rows:
        return 0
    with rdb._lock:
        conn = rdb.connect()
        cur = conn.executemany(
            f"INSERT OR IGNORE INTO {SEEN} "
            f"(url_hash, source, url, first_seen, last_seen, resolved, payload) "
            f"VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        return cur.rowcount or 0


def get_unresolved(source, limit, now=None):
    """Rows that were seen but whose second step never completed — Cutshort listings whose
    date still has to be read off the job's own page.

    Ordered by ATTEMPTS first, then age. Ordering by age alone is what let a small number of
    permanently-unresolvable rows sit at the head of the queue forever: they are the oldest, so
    they were re-picked on every tick and consumed the entire per-tick budget, and no newly
    discovered job was ever dated. Fewest-attempts-first means fresh work always goes ahead of
    something that has already failed.
    """
    with rdb._lock:
        return [dict(r) for r in rdb.connect().execute(
            f"SELECT url_hash, url, first_seen, payload, attempts FROM {SEEN} "
            f"WHERE source=? AND resolved=0 ORDER BY attempts ASC, first_seen ASC LIMIT ?",
            (source, int(limit))).fetchall()]


def _bulk_update(sql, hashes):
    if not hashes:
        return 0
    hashes = list(hashes)
    with rdb._lock:
        conn = rdb.connect()
        n = 0
        for i in range(0, len(hashes), 400):
            chunk = hashes[i:i + 400]
            q = ",".join("?" * len(chunk))
            n += conn.execute(sql.format(q=q), chunk).rowcount or 0
        conn.commit()
        return n


def mark_resolved(url_hashes):
    """The second step succeeded — the row is complete and leaves the queue."""
    return _bulk_update(f"UPDATE {SEEN} SET resolved=1 WHERE url_hash IN ({{q}})", url_hashes)


def note_resolve_failure(url_hashes):
    """The second step failed. Count it, but leave the row in the queue to try again."""
    return _bulk_update(
        f"UPDATE {SEEN} SET attempts=attempts+1 WHERE url_hash IN ({{q}})", url_hashes)


def retire_unresolved(url_hashes, reason=""):
    """Give up on a row for good.

    Two ways to get here. Either the fetch proved the job is GONE (Cutshort answers a delisted
    job by redirecting to a category listing page, so there is no date to ever find), or the row
    has simply failed too many times. Both are marked resolved: not because the second step
    succeeded, but because retrying can only waste budget that live jobs need. Logged so a rising
    retirement rate is visible rather than silent.
    """
    n = _bulk_update(f"UPDATE {SEEN} SET resolved=1 WHERE url_hash IN ({{q}})", url_hashes)
    if n:
        logger.info("Retired unresolvable listings", extra={
            "event": "listing_retired", "service": "Registry", "count": n, "reason": reason})
    return n


def prune_seen(ttl_days=None, now=None):
    """Drop cache entries not seen for `ttl_days`, so a URL is re-processed periodically.

    The TTL is deliberately SHORTER than the Mongo job retention (10 days). Re-processing a
    still-listed job while its document exists is a no-op — `add_jobs` uses `$setOnInsert` —
    so the only cost is one cheap re-parse, and in exchange edits to a live posting get
    picked up and the cache can never drift permanently out of step with the collection.
    """
    now = now if now is not None else _now()
    ttl = int(ttl_days if ttl_days is not None else getattr(Config, "LISTING_SEEN_TTL_DAYS", 7))
    cutoff = now - ttl * 86400
    with rdb._lock:
        conn = rdb.connect()
        n = conn.execute(f"DELETE FROM {SEEN} WHERE last_seen < ?", (cutoff,)).rowcount or 0
        conn.commit()
    if n:
        logger.info("Pruned seen-listing cache", extra={
            "event": "listing_seen_pruned", "service": "Registry", "removed": n,
            "ttl_days": ttl})
    return n


_ZERO_NEW_KEY = "listing_zero_new_ticks"


def note_tick_yield(rows_seen, new_rows):
    """Track consecutive ticks that read listings but found nothing new. Returns the streak.

    This is the seen-cache's one dangerous failure mode, and it is dangerous precisely because
    it looks healthy: if the cache ever wrongly reports "already seen", every fetch still
    succeeds, no exception is raised, no board is marked down, and the feed simply stops
    producing jobs. `source_zero_fetch` would not fire either, because rows ARE being fetched.

    Reading listings and finding nothing new is normal for one tick and expected for several
    at 2-minute pacing. A long streak with a healthy `rows_seen` is not, and is what the
    caller alerts on. The 24h floor tier is the other half of this safety net: even a wedged
    cache cannot stop every page being re-read once a day.
    """
    if int(rows_seen or 0) <= 0:
        return int(_meta_get(_ZERO_NEW_KEY) or 0)      # nothing read -> no evidence either way
    if int(new_rows or 0) > 0:
        _meta_set(_ZERO_NEW_KEY, 0)
        return 0
    streak = int(_meta_get(_ZERO_NEW_KEY) or 0) + 1
    _meta_set(_ZERO_NEW_KEY, streak)
    return streak


def _meta_get(key):
    with rdb._lock:
        row = rdb.connect().execute(
            "SELECT value FROM registry_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None


def _meta_set(key, value):
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("INSERT INTO registry_meta (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        conn.commit()


def seen_stats(source=None):
    sql = f"SELECT COUNT(*), SUM(CASE WHEN resolved=0 THEN 1 ELSE 0 END) FROM {SEEN}"
    args = []
    if source:
        sql += " WHERE source=?"
        args.append(source)
    with rdb._lock:
        row = rdb.connect().execute(sql, args).fetchone()
    return {"total": row[0] or 0, "unresolved": row[1] or 0}
