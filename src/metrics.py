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
jobs_fetched = Counter("feed_jobs_fetched_total", "Raw items fetched pre-pipeline", ["source"])
jobs_deduped = Counter("feed_jobs_deduped_total", "Items dropped as DB duplicates", ["source"])
jobs_dropped = Counter("feed_jobs_dropped_total", "Items dropped in the gauntlet", ["source", "reason"])
jobs_written = Counter("feed_jobs_written_total", "Jobs written to Mongo", ["source"])
jobs_written_category = Counter("feed_jobs_written_category_total", "Jobs written by category", ["source", "category"])
jobs_written_experience = Counter("feed_jobs_written_experience_total", "Jobs written by experience band", ["source", "experience_band"])
reposts_total = Counter("feed_reposts_total", "Repost (age-laundering) hits", ["source"])
source_runs = Counter("feed_source_runs_total", "Per-source run outcomes", ["source", "status"])
# Listing-source (aggregator) throughput. `new` is the load-bearing one: it is what the tier
# policy reacts to AND the only way to see the seen-cache failing. A cache that wrongly
# reports "already seen" produces a perfectly healthy-looking run -- fetches succeed, no
# errors, zero jobs -- so `rows_seen` high with `rows_new` flat at zero across every source is
# the signature to alert on.
listing_rows_seen = Counter("feed_listing_rows_seen_total", "Listing rows encountered", ["source"])
listing_rows_new = Counter("feed_listing_rows_new_total", "Listing rows not previously seen", ["source"])
jobs_delivered = Counter("feed_jobs_delivered_total", "Delivery outcomes", ["status"])
errors_total = Counter("feed_errors_total", "Errors by component", ["service", "kind"])

# --- Histograms (custom buckets; client defaults top out at 10s — too low here) ----
source_run_seconds = Histogram(
    "feed_source_run_duration_seconds", "One run_source wall-clock", ["source"],
    buckets=(1, 5, 10, 30, 60, 120, 300, 600, float("inf")))
pipeline_stage_seconds = Histogram(
    "feed_pipeline_stage_duration_seconds", "Per-stage duration", ["stage"],
    buckets=(.05, .1, .25, .5, 1, 2.5, 5, 10, 30, float("inf")))
# Delivery latency = posted -> delivered. Delivery is gated by MAX_DELIVER_AGE_HOURS (24h),
# so the ceiling is ~24h -> buckets run to 86400 (watchout: don't dump a half-day-late job
# into +Inf and flatten p95/p99 during incident review).
delivery_latency_seconds = Histogram(
    "feed_delivery_latency_seconds", "posted->delivered latency", [],
    buckets=(30, 60, 300, 900, 1800, 3600, 7200, 21600, 43200, 86400, float("inf")))

# --- Gauges -----------------------------------------------------------------
source_last_success = Gauge("feed_source_last_success_timestamp_seconds", "Unix ts of last successful run", ["source"])
embedding_backlog = Gauge("feed_embedding_backlog", "Jobs with embedding_status=pending")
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
# due_backlog is THE scale metric: with tens of thousands of boards, if the number already past
# next_poll_at keeps climbing, the poller is falling behind and boards silently go stale.
registry_due_backlog = Gauge("feed_registry_due_backlog", "Active boards already past next_poll_at", ["kind"])
registry_never_checked = Gauge("feed_registry_never_checked", "Boards never polled (sweep progress)", ["kind"])
registry_blocked = Gauge("feed_registry_blocked", "Boards with is_blocked=1", ["kind"])
registry_failing = Gauge("feed_registry_failing", "Boards with consecutive_failures>0", ["kind"])
registry_oldest_check_age_seconds = Gauge(
    "feed_registry_oldest_check_age_seconds", "Age of the least-recently-checked active board", ["kind"])


def refresh_registry_gauges() -> None:
    """Re-read the local registry into the gauges. Cheap: a handful of GROUP BY counts over an
    indexed local SQLite table. Call it on a slow schedule (e.g. every 5 min) -- it is a snapshot
    of durable state, not an event stream, so scraping it faster buys nothing.

    Fail-open on purpose: metrics must never take down ingestion.
    """
    try:
        from src.registry import db as rdb
    except Exception:
        return
    try:
        conn = rdb.connect()
    except Exception:
        return
    now = int(time.time())
    # workday_boards has no `ats` column -- its platform is implicitly "workday".
    for kind, table, ats_col in (("ats", rdb.ATS_TABLE, "ats"),
                                 ("workday", rdb.WORKDAY_TABLE, "'workday'")):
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
            registry_due_backlog.labels(kind=kind).set(row[0] or 0)
            registry_never_checked.labels(kind=kind).set(row[1] or 0)
            registry_blocked.labels(kind=kind).set(row[2] or 0)
            registry_failing.labels(kind=kind).set(row[3] or 0)
            registry_oldest_check_age_seconds.labels(kind=kind).set(max(0, now - row[4]) if row[4] else 0)
        except Exception:
            continue          # a missing table/column must not break the other kind


def record_ingest(source: str, stats: dict) -> None:
    """Fan the pipeline `stats` dict (already logged) out to counters. Same dict, two sinks."""
    if not stats:
        return
    jobs_fetched.labels(source).inc(stats.get("fetched", 0) or 0)
    jobs_deduped.labels(source).inc(stats.get("deduped", 0) or 0)
    for reason, n in (stats.get("dropped") or {}).items():
        if n:
            jobs_dropped.labels(source, reason).inc(n)
    jobs_written.labels(source).inc(stats.get("written", 0) or 0)
    for cat, n in (stats.get("per_category") or {}).items():
        if n:
            jobs_written_category.labels(source, cat).inc(n)
    for band, n in (stats.get("per_experience") or {}).items():
        if n:
            jobs_written_experience.labels(source, band).inc(n)
    if stats.get("reposts"):
        reposts_total.labels(source).inc(stats["reposts"])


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
