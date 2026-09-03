"""Prometheus metrics (Phase 3b) — the single source of truth for feed's app metrics.

feed is a LONG-LIVED process (apscheduler + an infinite enrichment loop), so we expose a
pull endpoint with prometheus_client.start_http_server(9109); the host-native Grafana Alloy
scrapes it (NOT pushgateway — that's for jobs too short-lived to be scraped, which feed is
not). Metrics hang off the SAME canonical stats dict the pipeline already logs, so there's
no recomputation. Cardinality rule: label only BOUNDED enums (source, category,
experience_band, reason, status, stage) — NEVER job_id/url/company/user_id.

Degrades gracefully: if prometheus_client is missing the whole module becomes no-ops so
the app still runs.
"""
import time

try:
    from prometheus_client import Counter, Gauge, Histogram, start_http_server
    _ENABLED = True
except Exception:  # pragma: no cover - prometheus_client is a declared dep
    _ENABLED = False

    class _Noop:
        def labels(self, *a, **k):
            return self
        def inc(self, *a, **k):
            pass
        def observe(self, *a, **k):
            pass
        def set(self, *a, **k):
            pass
        def time(self):
            from contextlib import nullcontext
            return nullcontext()

    def Counter(*a, **k):   # noqa: N802
        return _Noop()
    Gauge = Histogram = Counter  # type: ignore

    def start_http_server(*a, **k):  # noqa: N802
        pass


# --- Counters ---------------------------------------------------------------
# `platform` (greenhouse.io / lever.co / ... / myworkdayjobs.com) is a BOUNDED enum of ~11
# board vendors -- the same vocabulary Mongo's `jobs.source` uses. It sits alongside `source`
# (ats/workday) rather than replacing it, so every existing `sum by (source)(...)` query keeps
# working unchanged while per-vendor questions ("is Zoho worth polling?") become answerable.
jobs_fetched = Counter("feed_jobs_fetched_total", "Raw items fetched pre-pipeline", ["source", "platform"])
jobs_deduped = Counter("feed_jobs_deduped_total", "Items dropped as DB duplicates", ["source"])
jobs_dropped = Counter("feed_jobs_dropped_total", "Items dropped in the gauntlet", ["source", "reason"])
jobs_written = Counter("feed_jobs_written_total", "Jobs written to Mongo", ["source", "platform"])
jobs_written_category = Counter("feed_jobs_written_category_total", "Jobs written by category", ["source", "category"])
jobs_written_experience = Counter("feed_jobs_written_experience_total", "Jobs written by experience band", ["source", "experience_band"])
reposts_total = Counter("feed_reposts_total", "Repost (age-laundering) hits", ["source"])
# ONE TICK of one source, recorded by the orchestrator. `source` is the adapter name and
# nothing else: ats/workday/niche/jobspy/naukri/wellfound, `status` is success|error.
#
# The queue-backed adapters used to push their PER-TARGET outcomes into this same counter under
# a made-up `source` ("niche:cutshort", "jobspy:indeed") with their own status words ("ok",
# "empty", "blocked", "broken"). Three problems: sum() over the metric double-counted (one
# parent tick plus N target polls), the $source dashboard variable filled up with things that
# are not sources, and "success" and "ok" both meant success. Per-target outcomes now live in
# `target_polls` below.
source_runs = Counter("feed_source_runs_total", "Per-source run outcomes", ["source", "status"])

# ONE POLL of one queue target (a listing page / a search query), for the queue-backed sources.
# `platform` uses the SAME domain vocabulary as the ingest metrics (cutshort.io, indeed.com) so
# a vendor reads identically everywhere on the dashboards.
#
# `verdict` is where jobspy's real failure surface finally becomes a metric instead of a log
# line: `blocked` is the IP or the pattern being refused, `broken` is a config or library-shape
# problem, and `empty` is a genuinely healthy "nothing new". Those three used to be
# indistinguishable from outside.
target_polls = Counter(
    "feed_target_polls_total", "Per-target poll outcomes for queue-backed sources",
    ["source", "platform", "verdict"])       # verdict: ok | empty | blocked | broken | error

# Listing-source (aggregator) throughput. `new` is the load-bearing one: it is what the tier
# policy reacts to AND the only way to see the seen-cache failing. A cache that wrongly
# reports "already seen" produces a perfectly healthy-looking run -- fetches succeed, no
# errors, zero jobs -- so `rows_seen` high with `rows_new` flat at zero across every source is
# the signature to alert on.
listing_rows_seen = Counter("feed_listing_rows_seen_total", "Listing rows encountered",
                            ["source", "platform"])
listing_rows_new = Counter("feed_listing_rows_new_total", "Listing rows not previously seen",
                           ["source", "platform"])
jobs_delivered = Counter("feed_jobs_delivered_total", "Delivery outcomes", ["status"])
errors_total = Counter("feed_errors_total", "Errors by component", ["service", "kind"])

# --- The supply funnel above the pipeline -----------------------------------
# The India gate and the tech-category gate run INSIDE the ATS and Workday adapters, before
# pipeline.ingest() ever sees a row. That means `jobs_fetched` already counts only the
# survivors, and the two biggest filters in the system were invisible: you could see 76 fetched
# and 1 written but never that 3,000 postings were read to get there.
#
# EVERY adapter must report `raw_items_seen`, not just the two that gate. The India-native
# sources (niche/jobspy/naukri/wellfound) deliberately apply no gate — their "Remote" means
# India-remote — so for them every row read is a row passed and raw_items_seen == fetched. If
# only the gating adapters reported it, "postings read" would be an ATS-only number while
# "written" counted everything, and the new-job-yield panel would divide the two and be wrong.
# `record_ungated_seen` is how the orchestrator closes that for the non-gating sources.
raw_items_seen = Counter(
    "feed_raw_items_seen_total", "Raw postings read from a source, before any gate",
    ["source", "platform"])
gate_rejected = Counter(
    "feed_gate_rejected_total", "Raw postings rejected by a pre-pipeline gate",
    ["source", "platform", "gate"])          # gate: not_india | not_tech

# --- Deliverability: can a written job ever reach a user? -------------------
# Delivery is gated on published_time being within MAX_DELIVER_AGE_HOURS. A job written with
# a null or already-stale posting date is stored and then silently never delivered. Measured
# over 24h that is ~25% of everything ingested, which was previously visible nowhere.
jobs_deliverability = Counter(
    "feed_jobs_deliverability_total", "Deliverability verdict at write time",
    ["source", "platform", "verdict"])       # verdict: fresh | too_old | no_date
# Labelled by PLATFORM, not source: per-vendor staleness is the actionable version of this
# (ashby averaged 736h when measured, zappyhire 1h) and `platform` implies `source` anyway.
# ~20 vendors x 9 buckets is a few hundred series, which is within the cardinality rule.
job_age_at_write_seconds = Histogram(
    "feed_job_age_at_write_seconds", "published_time -> first_seen (how stale a posting was "
    "when we first found it). This is board-polling lag, NOT delivery speed.",
    ["platform"],
    buckets=(3600, 21600, 43200, 86400, 172800, 604800, 2592000, 7776000, float("inf")))

# --- Histograms (custom buckets; client defaults top out at 10s — too low here) ----
source_run_seconds = Histogram(
    "feed_source_run_duration_seconds", "One run_source wall-clock", ["source"],
    buckets=(1, 5, 10, 30, 60, 120, 300, 600, float("inf")))
pipeline_stage_seconds = Histogram(
    "feed_pipeline_stage_duration_seconds", "Per-stage duration", ["stage"],
    buckets=(.05, .1, .25, .5, 1, 2.5, 5, 10, 30, float("inf")))
# CAREFUL -- these two measure very different things and were conflated before.
#
# `delivery_latency_seconds` is posted -> delivered: how OLD the posting was when it reached
# a user. It is dominated by how long the board poller took to find the job, not by how fast
# we pushed it. Measured p50 is ~5h and p95 ~21h, and that is normal, not an incident: the
# ceiling is MAX_DELIVER_AGE_HOURS (24h) because the freshness gate refuses anything older.
# Read it as "freshness at delivery" and never threshold it in minutes.
delivery_latency_seconds = Histogram(
    "feed_delivery_latency_seconds", "posted->delivered (job AGE at delivery, not our speed)", [],
    buckets=(30, 60, 300, 900, 1800, 3600, 7200, 21600, 43200, 86400, float("inf")))
# `pipeline_latency_seconds` is first_seen -> delivered: the part WE control. Everything from
# the moment the row landed in Mongo to the moment the bot accepted it. This is the one worth
# alerting on in minutes -- the delivery poll runs on a short cycle, so a p95 in hours means
# the worker is starved, wedged, or the batch cap is too small.
pipeline_latency_seconds = Histogram(
    "feed_pipeline_latency_seconds", "first_seen->delivered (the latency we control)", [],
    buckets=(10, 30, 60, 120, 300, 600, 1800, 3600, 7200, 21600, float("inf")))

# --- Gauges -----------------------------------------------------------------
source_last_success = Gauge("feed_source_last_success_timestamp_seconds", "Unix ts of last successful run", ["source"])
# Was "jobs waiting for the embedding sweep". There is no sweep since 2026-08-10 -- embedding is
# inline on the ingest path -- so this is no longer a QUEUE that drains, it is a count of rows
# that will never have a vector. Any non-zero value is a defect, not work in progress. Set by the
# capacity check (already a periodic Mongo count) rather than by a sweep, because nothing else
# walks the collection on a schedule now.
embedding_backlog = Gauge("feed_embedding_backlog",
                          "Jobs with NO vector (embedding_status pending|failed). Should be 0.")
# Rows that failed to embed on the ingest path, counted at the moment it happens. The gauge above
# is a periodic snapshot and can miss a failure that TTLs away between checks; this cannot.
embed_failures_total = Counter("feed_embed_failures_total",
                               "Jobs written with no vector because inline embedding failed")
# TRUE backlog: a full count of the deliverable set, NOT the size of the batch about to be
# pushed. It used to be set to len(docs) after a .limit(DELIVERY_MAX_PER_RUN), so it saturated
# at 200 and a genuine backlog of 5,000 still displayed 200 -- the one number that had to be
# uncapped was the only one that was capped.
delivery_queue_depth = Gauge("feed_delivery_queue_depth", "processed+undelivered+fresh awaiting delivery")

# --- Registry gauges --------------------------------------------------------
# The board catalog lives in Mongo, but every polling VERDICT (has_india, poll_tier,
# india_count, last_status) is computed into the LOCAL SQLite registry and never written back:
# src/registry/tiering.py writes those columns to SQLite, and reconcile_from_mongo() only ever
# does `mongo_col.find({}, {"_id": 1})` -- a read. So Mongo can never answer "how many boards
# yield India jobs?": has_india is 0 on every Atlas row by construction, not by accident.
#
# These gauges are the read path for that state. They query the LOCAL SQLite file, so there is
# no Atlas round-trip, no M0 storage cost and no change to the ingest flow -- which is the whole
# reason the registry is local in the first place.
#
# Cardinality: `ats` is a bounded enum (10 platform codes) and poll_tier ~7, so the widest gauge
# is ~70 series per kind. That respects the module rule at the top of this file.
registry_boards = Gauge("feed_registry_boards", "Boards by platform and poll tier", ["kind", "ats", "poll_tier"])
registry_boards_india = Gauge("feed_registry_boards_india", "Boards proven to yield India jobs", ["kind", "ats"])
registry_boards_active = Gauge("feed_registry_boards_active", "Boards with is_active=1", ["kind", "ats"])
registry_boards_status = Gauge("feed_registry_boards_status", "Boards by last_status", ["kind", "last_status"])
registry_india_jobs = Gauge("feed_registry_india_jobs", "Sum of india_count across boards", ["kind", "ats"])
registry_total_jobs = Gauge("feed_registry_total_jobs", "Sum of total_count across boards", ["kind", "ats"])

# Operational health — these are the ones that actually page you.
# due_backlog is THE scale metric: with tens of thousands of polling units, if the number
# already past next_poll_at keeps climbing, the poller is falling behind and units go stale.
#
# Per-`ats` label (bounded, ~10 platform codes for boards, ~6 domains for listing targets) so a
# single dead VENDOR is visible instead of hiding inside the kind aggregate. `ats="all"` is the
# kind-level rollup — the same numbers the old kind-only gauges carried, so nothing that queried
# them before has to change. A big *failing* value is normal at this scale and only actionable
# when it CLUSTERS on one vendor.
#
# NEVER `sum by (kind)()` over these: that adds the rollup to its own parts. Use `{ats="all"}`
# for the total and `{ats!="all"}` for the breakdown — or `max by (kind)()`, which the
# dashboards use because it returns the right answer whether or not a build emits the label.
registry_due_backlog = Gauge("feed_registry_due_backlog", "Active units already past next_poll_at", ["kind", "ats"])
registry_never_checked = Gauge("feed_registry_never_checked", "Units never polled (sweep progress)", ["kind"])
registry_blocked = Gauge("feed_registry_blocked", "Units with is_blocked=1", ["kind", "ats"])
registry_failing = Gauge("feed_registry_failing", "Units with consecutive_failures>0", ["kind", "ats"])
registry_oldest_check_age_seconds = Gauge(
    "feed_registry_oldest_check_age_seconds", "Age of the least-recently-checked active unit", ["kind"])


def refresh_registry_gauges() -> None:
    """Re-read the local registry into the gauges. Cheap: a handful of GROUP BY counts over an
    indexed local SQLite table. Call it on a slow schedule (e.g. every 5 min) -- it is a snapshot
    of durable state, not an event stream, so scraping it faster buys nothing.

    Fail-open on purpose: metrics must never take down ingestion.

    Runs UNDER `rdb._lock`. The registry module's contract is explicit -- "a process-wide RLock
    serializes ALL access (reads too)" -- because it shares one `check_same_thread=False`
    connection. This function was the one caller that never took it: it runs every 5 minutes on
    a blocking-pool thread and issued full-table GROUP BY scans that interleaved with the write
    transactions the ATS, Workday and niche ticks were running on that same connection. The
    lock is reentrant, so holding it across the whole read is safe and keeps the snapshot
    internally consistent.
    """
    try:
        from src.registry import db as rdb
    except Exception:
        return
    try:
        with rdb._lock:
            _refresh_registry_gauges_locked(rdb)
    except Exception:
        return


def _refresh_registry_gauges_locked(rdb) -> None:
    """The body of refresh_registry_gauges. Caller must hold `rdb._lock`."""
    try:
        conn = rdb.connect()
    except Exception:
        return
    now = int(time.time())
    # workday_boards and oracle_boards have no `ats` column -- their platform is implicitly
    # the kind, so a literal is substituted for the column.
    for kind, table, ats_col in (("ats", rdb.ATS_TABLE, "ats"),
                                 ("workday", rdb.WORKDAY_TABLE, "'workday'"),
                                 ("oracle", rdb.ORACLE_TABLE, "'oracle'")):
        try:
            for ats, tier, n in conn.execute(
                    f"SELECT COALESCE({ats_col},'?'), COALESCE(poll_tier,'unknown'), COUNT(*) "
                    f"FROM {table} GROUP BY 1,2"):
                registry_boards.labels(kind=kind, ats=str(ats), poll_tier=str(tier)).set(n)
            for ats, india, active, icount, tcount in conn.execute(
                    f"SELECT COALESCE({ats_col},'?'), COALESCE(SUM(has_india),0), "
                    f"COALESCE(SUM(is_active),0), COALESCE(SUM(india_count),0), "
                    f"COALESCE(SUM(total_count),0) FROM {table} GROUP BY 1"):
                registry_boards_india.labels(kind=kind, ats=str(ats)).set(india)
                registry_boards_active.labels(kind=kind, ats=str(ats)).set(active)
                registry_india_jobs.labels(kind=kind, ats=str(ats)).set(icount)
                registry_total_jobs.labels(kind=kind, ats=str(ats)).set(tcount)
            for status, n in conn.execute(
                    f"SELECT COALESCE(last_status,'never_polled'), COUNT(*) FROM {table} GROUP BY 1"):
                registry_boards_status.labels(kind=kind, last_status=str(status)).set(n)
            row = conn.execute(
                f"SELECT COALESCE(SUM(CASE WHEN is_active=1 AND next_poll_at<=? THEN 1 ELSE 0 END),0),"
                f" COALESCE(SUM(CASE WHEN last_checked_at IS NULL THEN 1 ELSE 0 END),0),"
                f" COALESCE(SUM(is_blocked),0),"
                f" COALESCE(SUM(CASE WHEN consecutive_failures>0 THEN 1 ELSE 0 END),0),"
                f" MIN(CASE WHEN is_active=1 THEN last_checked_at END)"
                f" FROM {table}", (now,)).fetchone()
            registry_due_backlog.labels(kind=kind, ats="all").set(row[0] or 0)
            registry_never_checked.labels(kind=kind).set(row[1] or 0)
            registry_blocked.labels(kind=kind, ats="all").set(row[2] or 0)
            registry_failing.labels(kind=kind, ats="all").set(row[3] or 0)
            registry_oldest_check_age_seconds.labels(kind=kind).set(max(0, now - row[4]) if row[4] else 0)
            for ats, backlog, blocked, failing in conn.execute(
                    f"SELECT COALESCE({ats_col},'?'),"
                    f" COALESCE(SUM(CASE WHEN is_active=1 AND next_poll_at<=? THEN 1 ELSE 0 END),0),"
                    f" COALESCE(SUM(is_blocked),0),"
                    f" COALESCE(SUM(CASE WHEN consecutive_failures>0 THEN 1 ELSE 0 END),0)"
                    f" FROM {table} GROUP BY 1", (now,)):
                registry_due_backlog.labels(kind=kind, ats=str(ats)).set(backlog)
                registry_blocked.labels(kind=kind, ats=str(ats)).set(blocked)
                registry_failing.labels(kind=kind, ats=str(ats)).set(failing)
        except Exception:
            continue          # a missing table/column must not break the other kind
    refresh_listing_gauges(conn, now)


# The niche adapter stores its VENDOR in `listing_targets.source` (unstop/cutshort/internshala)
# while jobspy stores the literal "jobspy" there and puts its vendor in `kind`
# (indeed/linkedin/naukri). That asymmetry is fine in the table and confusing in a metric, so it
# is normalised here to the same (adapter, vendor-domain) pair the ingest metrics use.
_NICHE_VENDORS = {"unstop": "unstop.com", "cutshort": "cutshort.io",
                  "internshala": "internshala.com"}
_JOBSPY_VENDORS = {"indeed": "indeed.com", "naukri": "naukri.com", "linkedin": "linkedin.com",
                   "glassdoor": "glassdoor.com", "google": "google.com"}


def _listing_identity(source, kind):
    """(adapter, vendor-domain) for one listing_targets row."""
    if source == "jobspy":
        return "jobspy", _JOBSPY_VENDORS.get(kind, str(kind))
    if source in _NICHE_VENDORS:
        return "niche", _NICHE_VENDORS[source]
    return str(source), str(source)


def refresh_listing_gauges(conn, now: int) -> None:
    """Export the LISTING queue (niche + jobspy) through the SAME registry gauges as boards.

    A queue target is a listing page or a search query; a board is a company careers page. They
    are different nouns but the same polling contract -- both carry poll_tier, next_poll_at,
    last_checked_at, last_status, consecutive_failures and is_active -- so re-using the metric
    names means every registry panel covers the queue-backed sources for free, split by
    `kind` (niche / jobspy) instead of needing a parallel set of panels.

    Deliberately NOT emitted for listing kinds: `blocked` (no is_blocked column) and the
    india/total job counts (a listing target has no board-level job census). Leaving a gauge
    unset is honest; setting it to 0 would assert something we did not measure.
    """
    try:
        from src.registry.listings import TABLE
    except Exception:
        return
    try:
        rows = conn.execute(
            f"SELECT source, kind, COALESCE(poll_tier,'unknown'), COALESCE(last_status,''),"
            f" COUNT(*), COALESCE(SUM(is_active),0),"
            f" COALESCE(SUM(CASE WHEN is_active=1 AND next_poll_at<=? THEN 1 ELSE 0 END),0),"
            f" COALESCE(SUM(CASE WHEN last_checked_at IS NULL THEN 1 ELSE 0 END),0),"
            f" COALESCE(SUM(CASE WHEN consecutive_failures>0 THEN 1 ELSE 0 END),0),"
            f" MIN(CASE WHEN is_active=1 THEN last_checked_at END)"
            f" FROM {TABLE} GROUP BY 1,2,3,4", (now,)).fetchall()
    except Exception:
        return                 # table not created yet (niche/jobspy never ran) -> nothing to say

    tiers, active, backlog, never, failing, status, oldest = {}, {}, {}, {}, {}, {}, {}
    for src, kind_col, tier, last_status, n, n_act, n_due, n_never, n_fail, min_seen in rows:
        adapter, vendor = _listing_identity(src, kind_col)
        tiers[(adapter, vendor, tier)] = tiers.get((adapter, vendor, tier), 0) + n
        active[(adapter, vendor)] = active.get((adapter, vendor), 0) + n_act
        backlog[(adapter, vendor)] = backlog.get((adapter, vendor), 0) + n_due
        failing[(adapter, vendor)] = failing.get((adapter, vendor), 0) + n_fail
        never[adapter] = never.get(adapter, 0) + n_never
        # A never-polled target has last_status NULL; name it so it is not an empty label.
        key = (adapter, last_status or "never_polled")
        status[key] = status.get(key, 0) + n
        if min_seen:
            oldest[adapter] = min(oldest.get(adapter, min_seen), min_seen)

    try:
        for (adapter, vendor, tier), n in tiers.items():
            registry_boards.labels(kind=adapter, ats=vendor, poll_tier=str(tier)).set(n)
        for (adapter, vendor), n in active.items():
            registry_boards_active.labels(kind=adapter, ats=vendor).set(n)
        for (adapter, vendor), n in backlog.items():
            registry_due_backlog.labels(kind=adapter, ats=vendor).set(n)
        for (adapter, vendor), n in failing.items():
            registry_failing.labels(kind=adapter, ats=vendor).set(n)
        for (adapter, last_status), n in status.items():
            registry_boards_status.labels(kind=adapter, last_status=last_status).set(n)
        for adapter, n in never.items():
            registry_never_checked.labels(kind=adapter).set(n)
        # kind-level rollups, so `{ats="all"}` and `max by (kind)` mean the same thing here as
        # they do for boards.
        for adapter in {a for a, _ in active}:
            registry_due_backlog.labels(kind=adapter, ats="all").set(
                sum(v for (a, _), v in backlog.items() if a == adapter))
            registry_failing.labels(kind=adapter, ats="all").set(
                sum(v for (a, _), v in failing.items() if a == adapter))
            registry_oldest_check_age_seconds.labels(kind=adapter).set(
                max(0, now - oldest[adapter]) if adapter in oldest else 0)
    except Exception:
        return


def record_ingest(source: str, stats: dict) -> None:
    """Fan the pipeline `stats` dict (already logged) out to counters. Same dict, two sinks."""
    if not stats:
        return
    # `platform` splits are built by pipeline.ingest from the same rows it already counts.
    # Fall back to platform="?" when a source doesn't carry one (keeps the series shape
    # stable so `sum by (source)` never silently loses a source).
    per_platform = stats.get("per_platform") or {}
    jobs_deduped.labels(source).inc(stats.get("deduped", 0) or 0)
    for reason, n in (stats.get("dropped") or {}).items():
        if n:
            jobs_dropped.labels(source, reason).inc(n)
    if per_platform:
        for plat, n in per_platform.items():
            if n:
                jobs_fetched.labels(source, plat).inc(n)
    else:
        jobs_fetched.labels(source, "?").inc(stats.get("fetched", 0) or 0)

    written_by_platform = stats.get("per_platform_written") or {}
    if written_by_platform:
        for plat, n in written_by_platform.items():
            if n:
                jobs_written.labels(source, plat).inc(n)
    else:
        jobs_written.labels(source, "?").inc(stats.get("written", 0) or 0)

    # Nested {platform: {verdict: n}} -- see the BSON note in pipeline.ingest. The age
    # histogram is observed inside the pipeline, not fanned out from here, so a run's raw age
    # list never ends up persisted in the source_health document.
    for plat, verdicts in (stats.get("deliverability") or {}).items():
        for verdict, n in (verdicts or {}).items():
            if n:
                jobs_deliverability.labels(source, str(plat), str(verdict)).inc(n)

    for cat, n in (stats.get("per_category") or {}).items():
        if n:
            jobs_written_category.labels(source, cat).inc(n)
    for band, n in (stats.get("per_experience") or {}).items():
        if n:
            jobs_written_experience.labels(source, band).inc(n)
    if stats.get("reposts"):
        reposts_total.labels(source).inc(stats["reposts"])


def record_ungated_seen(source: str, per_platform: dict) -> None:
    """Report `raw_items_seen` for an adapter that applies NO pre-pipeline gate.

    For those sources every row read is a row passed on, so the pipeline's own per-platform
    fetch counts ARE the raw counts. Called from the orchestrator (which knows the adapter) so
    each India-native adapter does not have to remember to do it. Fail-open.
    """
    if not per_platform:
        return
    try:
        for platform, n in per_platform.items():
            if n:
                raw_items_seen.labels(source, str(platform)).inc(n)
    except Exception:
        pass


def record_target_poll(source: str, platform: str, verdict: str) -> None:
    """One queue target polled. Fail-open — telemetry must never cost a target its rows."""
    try:
        target_polls.labels(source, str(platform), str(verdict)).inc()
    except Exception:
        pass


def record_listing_rows(source: str, platform: str, rows: int, new: int) -> None:
    """Listing throughput for one vendor. `new` flat at zero while `rows` stays high is the
    signature of a seen-cache wrongly reporting everything as already seen."""
    try:
        if rows:
            listing_rows_seen.labels(source, str(platform)).inc(rows)
        if new:
            listing_rows_new.labels(source, str(platform)).inc(new)
    except Exception:
        pass


def record_gate(source: str, platform: str, seen: int, not_india: int, not_tech: int) -> None:
    """Record the pre-pipeline gate outcome for ONE board. Called from the adapter, which is
    the only place that still holds the rejected rows -- by the time the pipeline runs they
    are gone. Fail-open: a metrics error must never cost a board's jobs."""
    try:
        if seen:
            raw_items_seen.labels(source, platform).inc(seen)
        if not_india:
            gate_rejected.labels(source, platform, "not_india").inc(not_india)
        if not_tech:
            gate_rejected.labels(source, platform, "not_tech").inc(not_tech)
    except Exception:
        pass


def record_source_run(source: str, ok: bool, duration_seconds: float) -> None:
    source_runs.labels(source, "success" if ok else "error").inc()
    source_run_seconds.labels(source).observe(duration_seconds)
    if ok:
        source_last_success.labels(source).set(time.time())


# --- Resolved configuration -------------------------------------------------------------
# The switches this process actually resolved, and which layer supplied each one.
#
# Why a metric for something that never changes while the process runs: every OTHER metric
# answers "is niche on?" only by ABSENCE, and an absent series is indistinguishable from a
# source that is enabled but silently producing nothing — the exact failure this codebase keeps
# running into. A switch that is OFF is published as 0 rather than omitted, so "off" and
# "broken" stop looking the same on a dashboard.
#
# Cardinality is fixed and tiny: one series per declared switch (~19), written once at boot.
config_flag = Gauge("feed_config_flag", "Resolved ON/OFF switch (1=on)", ["flag", "origin"])


def publish_config_flags(rows) -> None:
    """Publish `[(name, is_on, origin)]` from `src.config_report.switch_rows()`.

    Called once at boot. `origin` (vault / env / default) rides along as a label so the deploy
    log and Grafana can both show whether a Vault edit actually reached the process.
    """
    for name, on, source in rows:
        config_flag.labels(name, source).set(1 if on else 0)


def start_metrics_server(port: int = 9109) -> bool:
    """Expose /metrics on `port` (daemon thread on the default registry). Best-effort —
    a bind failure logs but must not stop the app."""
    if not _ENABLED:
        return False
    try:
        start_http_server(port)
        return True
    except Exception:
        from src.config import logger
        logger.exception("start_metrics_server failed", extra={"event": "metrics_server_failed", "port": port})
        return False
