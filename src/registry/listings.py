"""Listing-source operations over SQLite: the work queue and the seen-URL cache.

Source-agnostic on purpose. An aggregator always has the same shape — some fetch returns a
set of job URLs, most of which we processed last pass — so nothing here knows what Unstop or
Internshala is. Niche is the first adopter; JobSpy (a target is one term x location query)
and other paginated sources (a target is one listing page) fit unchanged.

Concurrency follows the board registry exactly: SQLite is single-writer, so the module-level
RLock in `registry.db` serializes ALL access, reads included. That is cheap here because a
tick does two DB touches (claim the due targets, write their results) around network I/O
that happens outside the lock.
"""
import hashlib
import json
import time

from src.config import Config, logger
from src.registry import db as rdb
from src.registry import health
from src.registry.listing_tiers import apply_result, seed_next_poll_at
from src.registry.outcomes import normalize_result

TABLE = "listing_targets"
SEEN = "seen_listings"

_COLS = ("id", "source", "kind", "slug", "page", "poll_tier", "floor_tier", "next_poll_at",
         "last_checked_at", "last_status", "consecutive_failures", "is_active",
         "rows_seen", "new_rows", "total_new", "visits", "added_at",
         "vocabulary_version", "target_state", "query_kind", "canonical_role_id",
         "provider", "fetch_outcome", "failure_kind", "health_state", "last_success_at",
         "coverage_watermark_at", "retry_after_at", "catalog_generation",
         "delivery_enabled")


def _now():
    return int(time.time())


def target_id(source, kind, slug, page):
    return f"{source}:{kind}:{slug}:{page}"


def provider_for(spec):
    """Actual upstream provider, independent of the adapter grouping."""
    return (spec.get("provider") or
            (spec.get("kind") if spec.get("source") == "jobspy" else spec.get("source")))


# ---------------------------------------------------------------- targets: reads

def get_due_targets(limit, now=None, source=None, provider=None, exclude_provider=None,
                    probe_reserve=0, fair_by_source=False):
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
    limit = max(0, int(limit))
    probe_reserve = min(limit, max(0, int(probe_reserve)))
    where = "is_active=1 AND next_poll_at<=? AND COALESCE(lease_until,0)<=?"
    args = [now, now]
    names = []
    if source:
        names = [source] if isinstance(source, str) else [s for s in source if s]
        if names:
            where += f" AND source IN ({','.join('?' * len(names))})"
            args.extend(names)
    providers = []
    if provider:
        providers = [provider] if isinstance(provider, str) else [p for p in provider if p]
        if providers:
            where += f" AND provider IN ({','.join('?' * len(providers))})"
            args.extend(providers)
    excluded = []
    if exclude_provider:
        excluded = ([exclude_provider] if isinstance(exclude_provider, str)
                    else [p for p in exclude_provider if p])
        if excluded:
            where += f" AND provider NOT IN ({','.join('?' * len(excluded))})"
            args.extend(excluded)
    with rdb._lock:
        conn = rdb.connect()

        def select(extra_where, extra_args, selection_limit):
            conditions = where + extra_where
            query_args = args + extra_args
            if fair_by_source and len(names) > 1:
                # A bounded multi-vendor adapter must sample every healthy vendor. Otherwise
                # one vendor's old backlog can fill the tick, make the whole adapter appear
                # failed, and delay broad country feeds even while they are due. ROW_NUMBER
                # keeps the oldest work *within* each vendor, then interleaves vendors by rank.
                columns = ", ".join(_COLS)
                query = (
                    f"SELECT {columns} FROM ("
                    f"SELECT {columns}, ROW_NUMBER() OVER ("
                    f"PARTITION BY source ORDER BY next_poll_at ASC, id ASC) AS fair_rank "
                    f"FROM {TABLE} WHERE {conditions}) "
                    "ORDER BY fair_rank ASC, next_poll_at ASC, source ASC, id ASC LIMIT ?"
                )
            else:
                query = (f"SELECT * FROM {TABLE} WHERE {conditions} "
                         "ORDER BY next_poll_at ASC LIMIT ?")
            return [dict(row) for row in conn.execute(
                query, query_args + [selection_limit]
            ).fetchall()]

        # Breakers are applied after the due query. Over-fetch a bounded window so one
        # unhealthy provider cannot occupy every returned row and starve healthy work.
        window = max(limit, limit * 4)
        if not probe_reserve:
            candidates = select("", [], window)
        else:
            # Keep a small, explicit discovery lane. Without it a large established backlog can
            # keep newly-added cross-domain probes due forever, so the system never learns whether
            # those queries produce useful supply. This is a FETCH reservation, not a delivery
            # quota: every admitted job is still delivered and no user volume is targeted or capped.
            probes = select(" AND target_state='probe'", [], max(probe_reserve, probe_reserve * 4))
            regular_limit = limit - min(probe_reserve, len(probes))
            regular = select(
                " AND COALESCE(target_state,'established')!='probe'", [],
                max(regular_limit, regular_limit * 4),
            )
            candidates = sorted(probes + regular, key=lambda r: r["next_poll_at"])

    eligible = health.filter_provider_eligible(candidates, provider_for, now=now)
    if not probe_reserve:
        return eligible[:limit]
    probes = [r for r in eligible if r.get("target_state") == "probe"][:probe_reserve]
    selected = probes + [r for r in eligible if r.get("target_state") != "probe"]
    selected_ids = {r["id"] for r in selected}
    selected.extend(r for r in eligible if r["id"] not in selected_ids)
    return sorted(selected[:limit], key=lambda r: r["next_poll_at"])


def claim_due_targets(limit, *, owner, now=None, lease_seconds=180, source=None,
                      provider=None, exclude_provider=None, probe_reserve=0,
                      fair_by_source=False):
    """Atomically lease due listing work from an explicitly scoped lane.

    Provider filters are applied by SQLite before the limit.  This is the A12 invariant:
    direct Indeed capacity can never depend on whether Indeed happened to appear inside a
    bounded prefix dominated by LinkedIn/Naukri work.
    """
    now = now if now is not None else _now()
    owner = str(owner or "").strip()
    limit = max(0, int(limit))
    if not owner:
        raise ValueError("listing claim owner is required")
    if not limit:
        return []
    candidates = get_due_targets(
        max(limit, limit * 4), now=now, source=source, provider=provider,
        exclude_provider=exclude_provider, probe_reserve=probe_reserve,
        fair_by_source=fair_by_source,
    )
    claimed = []
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row in candidates:
                if len(claimed) >= limit:
                    break
                changed = conn.execute(
                    f"UPDATE {TABLE} SET lease_owner=?,lease_until=? "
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


def release_target_claim(target_id, *, owner=None):
    """Release unfinished listing work without treating capacity loss as a fetch failure."""
    where, args = "id=?", [target_id]
    if owner is not None:
        where += " AND lease_owner=?"
        args.append(str(owner))
    with rdb._lock:
        conn = rdb.connect()
        changed = conn.execute(
            f"UPDATE {TABLE} SET lease_owner=NULL,lease_until=NULL WHERE {where}", args
        ).rowcount or 0
        conn.commit()
    return changed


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
                     seed_next_poll_at(tid, now), now, s.get("vocabulary_version"),
                     s.get("state", "established"), s.get("query_kind"),
                     s.get("canonical_role_id"), provider_for(s)))
    if not rows:
        return 0
    with rdb._lock:
        conn = rdb.connect()
        cur = conn.executemany(
            f"INSERT OR IGNORE INTO {TABLE} "
            f"(id, source, kind, slug, page, poll_tier, floor_tier, next_poll_at, added_at, "
            f"vocabulary_version, target_state, query_kind, canonical_role_id, provider) "
            f"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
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


def reconcile_targets(scope: str, specs, vocabulary_version: str, now=None, min_expected=1):
    """Compatibility wrapper that reconciles each real provider independently."""
    specs = list(specs or [])
    if len(specs) < int(min_expected):
        raise ValueError(f"{scope}: refusing truncated vocabulary ({len(specs)} < {min_expected})")
    providers = sorted({provider_for(s) for s in specs})
    totals = {"added": 0, "retired": 0, "unchanged": 0, "total": len(specs)}
    for provider in providers:
        subset = [s for s in specs if provider_for(s) == provider]
        result = reconcile_provider_manifest(
            provider, subset, vocabulary_version, now=now, min_expected=1,
        )
        for key in ("added", "retired", "unchanged"):
            totals[key] += result[key]
    return totals


def reconcile_provider_manifest(provider: str, specs, vocabulary_version: str, *, now=None,
                                min_expected=1, required_kinds=(), metadata_updates=None):
    """Validate and atomically adopt one provider's last-known-good generation."""
    provider = str(provider or "").strip()
    specs = [{**s, "provider": provider, "vocabulary_version": vocabulary_version}
             for s in (specs or [])]
    if not provider:
        raise ValueError("provider is required")
    if len(specs) < int(min_expected):
        raise ValueError(f"{provider}: refusing truncated catalog ({len(specs)} < {min_expected})")
    if any(not s.get("source") or not s.get("kind") for s in specs):
        raise ValueError(f"{provider}: malformed target spec")
    missing = set(required_kinds) - {str(s.get("kind")) for s in specs}
    if missing:
        raise ValueError(f"{provider}: missing required kinds: {sorted(missing)}")
    ids = sorted(target_id(s["source"], s["kind"], s.get("slug", ""),
                           int(s.get("page", 1))) for s in specs)
    if len(ids) != len(set(ids)):
        raise ValueError(f"{provider}: duplicate target ids")
    fingerprint = hashlib.sha256("\n".join(ids).encode()).hexdigest()
    now = now if now is not None else _now()
    metadata_updates = dict(metadata_updates or {})

    with rdb._lock:
        conn = rdb.connect()
        prior = conn.execute(
            "SELECT * FROM provider_catalogs WHERE provider=?", (provider,)
        ).fetchone()
        if prior and prior["version"] == vocabulary_version:
            if prior["fingerprint"] != fingerprint:
                raise ValueError(f"{provider}: catalog changed without a version bump")
            if metadata_updates:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for key, value in metadata_updates.items():
                        conn.execute(
                            "INSERT INTO registry_meta(key,value) VALUES(?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (str(key), str(value)),
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            return {"provider": provider, "changed": False, "added": 0, "retired": 0,
                    "unchanged": len(ids), "total": len(ids),
                    "generation": int(prior["generation"])}

        active = {row[0] for row in conn.execute(
            f"SELECT id FROM {TABLE} WHERE provider=? AND is_active=1", (provider,)
        ).fetchall()}
        known = {row[0] for row in conn.execute(
            f"SELECT id FROM {TABLE} WHERE provider=?", (provider,)
        ).fetchall()}
        incoming = set(ids)
        added_ids, removed_ids = incoming - active, active - incoming
        new_ids = incoming - known
        generation = int(prior["generation"] if prior else 0) + 1
        try:
            conn.execute("BEGIN IMMEDIATE")
            for s in specs:
                tid = target_id(s["source"], s["kind"], s.get("slug", ""),
                                int(s.get("page", 1)))
                if tid in new_ids:
                    conn.execute(
                        f"""INSERT INTO {TABLE}
                            (id, source, kind, slug, page, poll_tier, floor_tier,
                             next_poll_at, added_at, vocabulary_version, target_state,
                             query_kind, canonical_role_id, provider, catalog_generation,
                             delivery_enabled)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (tid, s["source"], s["kind"], s.get("slug", ""),
                         int(s.get("page", 1)), s.get("poll_tier", "fast"),
                         s.get("floor_tier", "floor"), seed_next_poll_at(tid, now), now,
                         vocabulary_version, s.get("state", "established"),
                         s.get("query_kind"), s.get("canonical_role_id"), provider, generation,
                         1 if s.get("delivery_enabled", True) else 0),
                    )
                else:
                    conn.execute(
                        f"""UPDATE {TABLE} SET vocabulary_version=?, target_state=?,
                            query_kind=?, canonical_role_id=?, provider=?, catalog_generation=?,
                            delivery_enabled=?,
                            is_active=CASE WHEN last_status='unlisted' THEN 1 ELSE is_active END,
                            last_status=CASE WHEN last_status='unlisted' THEN NULL ELSE last_status END,
                            health_state=CASE WHEN health_state='config_quarantined'
                                              THEN 'closed' ELSE health_state END,
                            consecutive_failures=CASE WHEN health_state='config_quarantined'
                                                       THEN 0 ELSE consecutive_failures END,
                            next_poll_at=CASE WHEN last_status='unlisted'
                                                   OR health_state='config_quarantined'
                                              THEN ? ELSE next_poll_at END
                            WHERE id=?""",
                        (vocabulary_version, s.get("state", "established"),
                         s.get("query_kind"), s.get("canonical_role_id"), provider,
                         generation, 1 if s.get("delivery_enabled", True) else 0, now, tid),
                    )
            if removed_ids:
                conn.executemany(
                    f"UPDATE {TABLE} SET is_active=0, last_status='unlisted' WHERE id=?",
                    [(tid,) for tid in removed_ids],
                )
            conn.execute(
                """INSERT INTO provider_catalogs
                   (provider, version, fingerprint, target_count, generation, status, updated_at)
                   VALUES (?,?,?,?,?,'active',?)
                   ON CONFLICT(provider) DO UPDATE SET
                     version=excluded.version, fingerprint=excluded.fingerprint,
                     target_count=excluded.target_count, generation=excluded.generation,
                     status='active', rejection_reason=NULL, updated_at=excluded.updated_at""",
                (provider, vocabulary_version, fingerprint, len(ids), generation, now),
            )
            for key, value in metadata_updates.items():
                conn.execute(
                    "INSERT INTO registry_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(key), str(value)),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"provider": provider, "changed": True, "added": len(added_ids),
            "retired": len(removed_ids), "unchanged": len(incoming & active),
            "total": len(ids), "generation": generation}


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
            f"(id, source, kind, slug, page, poll_tier, floor_tier, next_poll_at, added_at, "
            f"vocabulary_version, target_state, query_kind, canonical_role_id, provider) "
            f"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, target["source"], target["kind"], target.get("slug", ""), nxt,
             target.get("poll_tier", "fast"), target.get("floor_tier", "floor"),
             now, now, target.get("vocabulary_version"),
             target.get("target_state", target.get("state", "established")),
             target.get("query_kind"), target.get("canonical_role_id"), provider_for(target)))
        inserted = bool(cur.rowcount)
        if not inserted:
            conn.execute(
                f"UPDATE {TABLE} SET is_active=1, next_poll_at=? "
                f"WHERE id=? AND is_active=0", (now, tid))
        conn.commit()
    return inserted


def record_target_results(results, now=None):
    """Apply the tier policy to each outcome and write every update in ONE transaction.

    results: iterable of {"target": <row dict>, "ok": bool, "rows_seen": int,
             "new_rows": int, "exhausted": bool}. Returns the number of rows updated.
    """
    now = now if now is not None else _now()
    results = list(results)
    updates = []
    observations = {}
    for r in results:
        t = r["target"]
        normalized = normalize_result(
            outcome=r.get("outcome"), failure_kind=r.get("failure_kind"),
            ok=r.get("ok", False), empty=bool(r.get("ok") and not r.get("rows_seen")),
            partial=r.get("partial", False), deferred=r.get("deferred", False),
            retry_after_at=r.get("retry_after_at"),
        )
        cols = apply_result(t, result=normalized, rows_seen=r.get("rows_seen", 0),
                            new_rows=r.get("new_rows", 0),
                            exhausted=r.get("exhausted", False), now=now,
                            coverage_watermark_at=r.get("coverage_watermark_at"))
        updates.append((cols, t["id"]))
        provider = provider_for(t)
        observations.setdefault(provider, []).append({
            "target_id": t["id"], "outcome": normalized.outcome.value,
            "failure_kind": normalized.failure_kind.value if normalized.failure_kind else None,
            "retry_after_at": normalized.retry_after_at,
        })
    if not updates:
        return 0
    with rdb._lock:
        conn = rdb.connect()
        for cols, tid in updates:
            sets = ", ".join(f"{k}=?" for k in cols)
            conn.execute(f"UPDATE {TABLE} SET {sets}, lease_owner=NULL, lease_until=NULL WHERE id=?",
                         list(cols.values()) + [tid])
        conn.commit()
    for provider, batch in observations.items():
        health.classify_provider_batch(provider, batch, now=now)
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


def discard_unresolved_source(source):
    """Drop an obsolete two-step queue after its replacement can emit complete rows.

    Cutshort's official JSON migration is the first caller.  Deleting only unresolved cache
    rows lets those URLs be rediscovered with native ID, both clocks, and duties; resolved rows
    retain their normal duplicate protection.
    """
    with rdb._lock:
        conn = rdb.connect()
        n = conn.execute(
            f"DELETE FROM {SEEN} WHERE source=? AND resolved=0", (str(source),)
        ).rowcount or 0
        conn.commit()
    if n:
        logger.info("Discarded obsolete unresolved listing queue", extra={
            "event": "listing_unresolved_migrated", "service": "Registry",
            "source": str(source), "removed": n})
    return n


def prune_seen(ttl_days=None, now=None):
    """Drop cache entries not seen for `ttl_days`, so a URL is re-processed periodically.

    The TTL is not longer than the Mongo job retention (7 days). Re-processing a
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


_LAST_NEW_KEY = "listing_last_new_at"
_ALERTED_KEY = "listing_starvation_alerted"


def hours_without_new(rows_seen, new_rows, now=None):
    """Hours since the listing tier last found a new row, measured while it keeps reading.

    Time, not tick count: since the continuous dispatcher (2026-09-20) one "tick" is ONE page of
    ONE provider, and a scan reads many deep pages in a row whose rows were all seen before. On
    2026-09-30 a streak of 120 such pages fired the starvation alert ("~4.0h") while the tier had
    stored ~280 jobs in the previous three hours. The clock starts at the first page read with
    no earlier record, so a fresh registry cannot alert on its first page.
    """
    now = now if now is not None else _now()
    if int(new_rows or 0) > 0:
        _meta_set(_LAST_NEW_KEY, now)
        _meta_set(_ALERTED_KEY, 0)
        return 0.0
    last = _meta_get(_LAST_NEW_KEY)
    if last is None:
        if int(rows_seen or 0) > 0:
            _meta_set(_LAST_NEW_KEY, now)
        return 0.0
    return max(0.0, (now - int(float(last))) / 3600.0)


def claim_starvation_alert():
    """True exactly once per starvation episode (cleared when a new row is found)."""
    if int(float(_meta_get(_ALERTED_KEY) or 0)):
        return False
    _meta_set(_ALERTED_KEY, 1)
    return True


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
