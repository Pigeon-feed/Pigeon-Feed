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
