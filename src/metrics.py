"""Prometheus metrics (Phase 3b) — the single source of truth for feed's app metrics.

feed is a LONG-LIVED process (apscheduler + an infinite enrichment loop), so we expose a
pull endpoint with prometheus_client.start_http_server(9109); the host-native Grafana Alloy
scrapes it (NOT pushgateway — that's for jobs too short-lived to be scraped, which feed is
not). Metrics hang off the SAME canonical stats dict the pipeline already logs, so there's
no recomputation. Cardinality rule: label only BOUNDED enums (source,
experience_band, reason, status, stage) — NEVER job_id/url/company/user_id.

Degrades gracefully: if prometheus_client is missing the whole module becomes no-ops so
the app still runs.
"""
import threading
import time
from typing import Optional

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
listing_storage_dispositions = Counter(
    "feed_listing_storage_dispositions_total",
    "Durable listing write outcomes separated from delivery permission",
    ["disposition"],
)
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
work_units = Counter("feed_work_units_total", "Dispatcher work-unit outcomes",
                     ["provider", "lane", "outcome"])
# Capacity observability (2026-09-27).  These answer "is the dispatcher, the writer or the box
# the limit?" without a load lab.
dispatch_claims = Counter(
    "feed_dispatch_claims_total", "Lane claim attempts (each is a registry transaction)",
    ["lane", "result"],               # result: hit | empty
)
dispatch_picks = Counter(
    "feed_dispatch_picks_total", "Units chosen by the lane selector, by why",
    ["lane", "reason"],               # reason: floor (service gap reached) | order
)
dispatch_writer_seconds = Counter(
    "feed_dispatch_writer_seconds_total", "Writer thread time by state",
    ["state"],                        # state: busy | duty_sleep | idle
)
dispatch_handoff_wait_seconds = Counter(
    "feed_dispatch_handoff_wait_seconds_total",
    "Time the broker spent waiting to hand a finished fetch to the writer",
)
process_cpu_ratio = Gauge(
    "feed_process_cpu_ratio",
    "Feed process CPU-seconds per second over the writer's backstop window",
)
host_cpu_ratio = Gauge(
    "feed_host_cpu_ratio", "Host CPU share over the last sample interval (all cores)",
    ["mode"],                         # mode: busy | steal
)
_host_cpu_previous = None


def sample_host_cpu(path="/proc/stat") -> bool:
    """Publish host busy and steal ratios since the previous call.  Linux only; fail-open.

    Steal is CPU the hypervisor gave to another tenant.  On a burstable OCI shape it is the
    first sign that the box, not our code, is the limit.
    """
    global _host_cpu_previous
    try:
        with open(path, "r", encoding="ascii") as handle:
            fields = handle.readline().split()
        if not fields or fields[0] != "cpu":
            return False
        values = [int(value) for value in fields[1:9]]
        values += [0] * (8 - len(values))
        user, nice, system, idle, iowait, irq, softirq, steal = values
        total = sum(values)
        busy = user + nice + system + irq + softirq
        previous, _host_cpu_previous = _host_cpu_previous, (total, busy, steal)
        if previous is None or total <= previous[0]:
            return False
        span = float(total - previous[0])
        host_cpu_ratio.labels("busy").set((busy - previous[1]) / span)
        host_cpu_ratio.labels("steal").set((steal - previous[2]) / span)
        return True
    except Exception:
        return False


# Permanent occupation-card library (Section F): size and the last verified backup.  Backup age in
# Grafana is time() - feed_occupation_library_last_backup_timestamp_seconds.  The backup lives on
# the same volume (founder decision 2026-09-27): it protects against corruption, not volume loss.
# Listing memory (SQLite, 2026-09-30) and the listing archive. Labels are bounded enums only.
listing_memory_rows = Gauge(
    "feed_listing_memory_rows", "Rows in the SQLite listing memory, by table", ["table"])
listing_memory_bytes = Gauge(
    "feed_listing_memory_bytes", "Size of the SQLite listing-memory file")
listing_memory_purged = Counter(
    "feed_listing_memory_purged_total", "Expired listing-memory rows deleted")
listing_memory_last_backup = Gauge(
    "feed_listing_memory_last_backup_timestamp_seconds",
    "When the listing memory was last copied to Object Storage")
archive_rows = Counter(
    "feed_archive_rows_total", "Fetched rows offered to the archive, by outcome",
    ["stage", "outcome"])   # stage: list | detail | check | write | remember
                            # outcome: written | duplicate | error | retry_kept | lost
archive_files = Counter(
    "feed_archive_files_total", "Archive spool files, by outcome",
    ["outcome"])                        # outcome: uploaded | failed | dropped
archive_local_bytes = Gauge(
    "feed_archive_local_bytes", "Archive bytes on the local disk waiting for upload")
listing_memory_file_bytes = Gauge(
    "feed_listing_memory_file_bytes", "SQLite listing-memory file sizes", ["file"])  # db | wal
sqlite_op_seconds = Counter(
    "feed_sqlite_op_seconds_total", "Wall seconds spent in SQLite store operations",
    ["store", "op"])
sqlite_ops = Counter(
    "feed_sqlite_ops_total", "SQLite store operations", ["store", "op"])
# CPU attribution (2026-10-01): host graphs show steal/busy but not WHICH work costs the CPU.
# Thread CPU time (time.thread_time) of each dispatcher unit, split into fetch and ingest.
work_unit_cpu_seconds = Counter(
    "feed_work_unit_cpu_seconds_total", "Thread CPU seconds per dispatcher unit phase",
    ["provider", "lane", "phase"])                       # phase: fetch | ingest
archive_cpu_seconds = Counter(
    "feed_archive_cpu_seconds_total", "Thread CPU seconds spent inside the listing archive",
    ["stage"])                                           # stage: record | flush | upload

_cpu_window_lock = threading.Lock()
_cpu_window = {}


def add_unit_cpu(provider, lane, phase, seconds) -> None:
    """Count dispatcher CPU for Prometheus and for the 5-minute resource_snapshot log."""
    try:
        seconds = max(0.0, float(seconds))
        work_unit_cpu_seconds.labels(provider=str(provider), lane=str(lane),
                                     phase=str(phase)).inc(seconds)
        with _cpu_window_lock:
            key = f"{provider}/{lane}/{phase}"
            _cpu_window[key] = _cpu_window.get(key, 0.0) + seconds
    except Exception:
        pass


def take_cpu_window() -> dict:
    """Return and reset the per-lane CPU seconds gathered since the last snapshot."""
    global _cpu_window
    with _cpu_window_lock:
        window, _cpu_window = _cpu_window, {}
    return window


def record_sqlite_op(store, op, seconds) -> None:
    try:
        sqlite_op_seconds.labels(store=str(store), op=str(op)).inc(max(0.0, float(seconds)))
        sqlite_ops.labels(store=str(store), op=str(op)).inc()
    except Exception:
        pass


occupation_library_bytes = Gauge(
    "feed_occupation_library_bytes", "Size of the permanent occupation-card library database",
)
occupation_library_last_backup = Gauge(
    "feed_occupation_library_last_backup_timestamp_seconds",
    "When the last integrity-checked library backup completed",
)
fetch_exceptions = Counter(
    "feed_dispatch_fetch_exceptions_total",
    "Fetches that raised inside our code, by what happened to the unit",
    ["provider", "lane", "result"],   # result: backoff | dead | released | backoff_off
)
detail_work_transitions = Counter(
    "feed_detail_work_transitions_total", "Durable detail-work outcomes",
    ["provider", "outcome"],
)
detail_expired_without_evidence = Counter(
    "feed_detail_expired_without_evidence_total",
    "Jobs whose mandatory detail evidence expired before completion", ["provider"],
)
phone_starts = Counter(
    "feed_phone_starts_total", "Admitted phone starts by protected work class and phone",
    # `phone` is the proxy label (a handful of devices).  Without it, per-phone Naukri volume -
    # the number that decides whether a phone gets throttled for the day - was not observable.
    ["kind", "phone"],
)
work_unit_seconds = Histogram(
    "feed_work_unit_duration_seconds", "Fetch plus ingest duration for one durable work unit",
    ["provider", "lane"], buckets=(.05, .1, .25, .5, 1, 2.5, 5, 10, 30, 60, 120, 300,
                                   float("inf")))
detail_completion_seconds = Histogram(
    "feed_detail_completion_seconds", "Detail debt creation to terminal completion",
    ["provider", "outcome"],
    buckets=(30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 21600, 86400,
             float("inf")),
)

# --- The supply funnel above the pipeline -----------------------------------
# The India gate runs INSIDE the ATS and Workday adapters, before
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
    ["source", "platform", "gate"])          # gate: not_india

# --- Deliverability: can a written job ever reach a user? -------------------
# Delivery is gated on published_time being within MAX_DELIVER_AGE_HOURS. A job written with
# a null or already-stale posting date is stored and then silently never delivered. Measured
# over 24h that is ~25% of everything ingested, which was previously visible nowhere.
jobs_deliverability = Counter(
    "feed_jobs_deliverability_total", "Deliverability verdict at write time",
    ["source", "platform", "verdict"])       # verdict: fresh | too_old | no_date
role_evidence_outcomes = Counter(
    "feed_role_evidence_outcomes_total",
    "Bounded occupation-evidence extraction outcomes",
    ["platform", "status", "route"],
)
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
detail_queue_state = Gauge(
    "feed_detail_queue_state", "Exact durable detail units by provider and bounded state",
    ["provider", "state"],
)
detail_oldest_pending_age = Gauge(
    "feed_detail_oldest_pending_age_seconds", "Age of oldest open detail debt", ["provider"],
)
detail_within_five_ratio = Gauge(
    "feed_detail_within_five_minutes_ratio", "Share of terminal detail work completed in 5m",
    ["provider"],
)
detail_late_ratio = Gauge(
    "feed_detail_late_twenty_minutes_ratio", "Share of terminal detail work completing at 20m+",
    ["provider"],
)
phone_detail_debts_per_page = Gauge(
    "feed_phone_detail_debts_per_linkedin_page", "Rolling LinkedIn detail debts per search page",
)
phone_capacity_allocation = Gauge(
    "feed_phone_capacity_allocation_per_hour", "Dynamic protected phone starts per hour",
    # kind: linkedin_query | linkedin_detail | naukri (the dynamic class split), plus
    # <board>_budget = that board's per-phone budget x healthy phones (per_board mode).
    ["kind"],
)
# Per-(phone, board) budgets and the adaptive rate inside them (src/sources/phone_rates.py).
# `phone` is the proxy label (a handful of devices) and `board` one of the budgeted boards
# (linkedin, naukri, wellfound), so both labels are bounded.
phone_board_budget = Gauge(
    "feed_phone_board_budget_per_hour", "Configured hourly starts one phone may spend on a board",
    ["board"],
)
phone_board_rate = Gauge(
    "feed_phone_board_rate_per_hour",
    "Current adaptive hourly rate for one (phone, board); never above the board budget",
    ["phone", "board"],
)
phone_latency_ewma = Gauge(
    "feed_phone_latency_ewma_seconds", "Per-phone request latency average (EWMA) used for pacing",
    ["phone"],
)
phone_health_state = Gauge(
    "feed_phone_health_state",
    "Durable phone circuit state as a one-hot gauge",
    ["phone", "state"],  # phone is configured/bounded; state is closed|open|half_open
)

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
    "feed_registry_oldest_check_age_seconds", "True oldest due age from next_poll_at", ["kind"])

# Provider-first exact durable snapshot. Labels are fixed implementation vocabularies; no query,
# board, URL, cursor, generation or job identity is ever admitted here.
provider_enabled = Gauge("feed_provider_enabled", "Configured provider/lane state",
                         ["provider", "lane"])
queue_units = Gauge("feed_queue_units", "Exact durable units by provider/lane/state",
                    ["provider", "lane", "state"])
queue_oldest_due = Gauge("feed_queue_oldest_due_age_seconds",
                         "Age since the oldest currently due durable unit", ["provider", "lane"])
queue_last_good = Gauge("feed_queue_last_good_service_timestamp_seconds",
                        "Last durable useful service timestamp", ["provider", "lane"])
registry_snapshot_completed = Gauge("feed_registry_snapshot_completed_timestamp_seconds",
                                    "Last complete exact registry snapshot")
registry_snapshot_duration = Gauge("feed_registry_snapshot_duration_seconds",
                                   "Wall time of the last complete exact registry snapshot")
maintenance_task_info = Gauge("feed_maintenance_task", "Durable maintenance task state",
                              ["task", "state"])
maintenance_overdue = Gauge("feed_maintenance_overdue_age_seconds",
                            "Maintenance overdue age", ["task"])
maintenance_last_success = Gauge("feed_maintenance_last_success_timestamp_seconds",
                                 "Maintenance last successful completion", ["task"])
maintenance_failure_streak = Gauge("feed_maintenance_failure_streak",
                                   "Consecutive maintenance failures", ["task"])
maintenance_runs = Counter("feed_maintenance_runs_total", "Maintenance outcomes",
                           ["task", "outcome", "reason"])
maintenance_run_seconds = Histogram(
    "feed_maintenance_run_duration_seconds", "Maintenance task wall time", ["task"],
    buckets=(.01, .05, .1, .25, .5, 1, 2.5, 5, 15, 30, 60, 300, 900, float("inf")))
wellfound_catalog_refreshes = Counter(
    "feed_wellfound_catalog_refreshes_total", "Wellfound role-catalog refresh outcomes",
    ["outcome", "reason"],
)
wellfound_catalog_age = Gauge(
    "feed_wellfound_catalog_age_seconds", "Age of the accepted Wellfound role catalog",
)
wellfound_catalog_last_attempt = Gauge(
    "feed_wellfound_catalog_last_attempt_timestamp_seconds",
    "Timestamp of the last Wellfound catalog refresh attempt",
)
wellfound_catalog_refresh_state = Gauge(
    "feed_wellfound_catalog_refresh_state", "Last bounded Wellfound catalog refresh outcome",
    ["outcome", "reason"],
)

_registry_snapshot_lock = threading.Lock()
_wellfound_catalog_warning_day = None


def refresh_registry_gauges() -> bool:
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
    started = time.monotonic()
    try:
        from src.registry import db as rdb
        from src.registry.snapshot import build
        with rdb._lock:
            snapshot = build()
    except Exception:
        return False
    try:
        with _registry_snapshot_lock:
            _publish_registry_snapshot(snapshot, time.monotonic() - started)
            _publish_detail_snapshot()
        return True
    except Exception:
        return False


def _clear(metric):
    clear = getattr(metric, "clear", None)
    if clear:
        clear()


def _publish_detail_snapshot():
    """Publish C11's bounded detail lifecycle without job-level labels."""
    from src.registry import detail_work
    _clear(detail_queue_state)
    states = (
        "pending", "leased", "retry_wait", "complete_with_experience",
        "complete_checked_unstated", "posting_gone", "freshness_expired",
    )
    for provider in ("ats", "workday", "linkedin"):
        snapshot = detail_work.flow_snapshot(provider)
        for state in states:
            detail_queue_state.labels(provider, state).set(
                snapshot["states"].get(state, 0))
        detail_oldest_pending_age.labels(provider).set(
            snapshot["oldest_age_seconds"])
        detail_within_five_ratio.labels(provider).set(
            snapshot["within_five_ratio"])
        detail_late_ratio.labels(provider).set(snapshot["late_ratio"])
        if provider == "linkedin":
            phone_detail_debts_per_page.set(snapshot["debts_per_page"])


def _publish_registry_snapshot(snapshot, duration):
    """Replace every bounded child set only after the full SQLite read succeeded."""
    legacy = snapshot["legacy"]
    metrics_to_replace = (
        registry_boards, registry_boards_india, registry_boards_active,
        registry_boards_status, registry_india_jobs, registry_total_jobs,
        registry_due_backlog, registry_never_checked, registry_blocked,
        registry_failing, registry_oldest_check_age_seconds, provider_enabled,
        queue_units, queue_oldest_due, queue_last_good, maintenance_task_info,
        maintenance_overdue, maintenance_last_success, maintenance_failure_streak,
    )
    for metric in metrics_to_replace:
        _clear(metric)

    for labels, value in legacy["boards"].items():
        registry_boards.labels(kind=labels[0], ats=labels[1], poll_tier=labels[2]).set(value)
    for labels, value in legacy["india"].items():
        registry_boards_india.labels(kind=labels[0], ats=labels[1]).set(value)
    for labels, value in legacy["active"].items():
        registry_boards_active.labels(kind=labels[0], ats=labels[1]).set(value)
    for labels, value in legacy["status"].items():
        registry_boards_status.labels(kind=labels[0], last_status=labels[1]).set(value)
    for labels, value in legacy["india_jobs"].items():
        registry_india_jobs.labels(kind=labels[0], ats=labels[1]).set(value)
    for labels, value in legacy["total_jobs"].items():
        registry_total_jobs.labels(kind=labels[0], ats=labels[1]).set(value)
    for labels, value in legacy["due"].items():
        registry_due_backlog.labels(kind=labels[0], ats=labels[1]).set(value)
    for kind, value in legacy["never"].items():
        registry_never_checked.labels(kind=kind).set(value)
    for labels, value in legacy["blocked"].items():
        registry_blocked.labels(kind=labels[0], ats=labels[1]).set(value)
    for labels, value in legacy["failing"].items():
        registry_failing.labels(kind=labels[0], ats=labels[1]).set(value)
    for kind, value in legacy["oldest_due"].items():
        registry_oldest_check_age_seconds.labels(kind=kind).set(value)

    for (provider, lane), value in snapshot["enabled"].items():
        provider_enabled.labels(provider=provider, lane=lane).set(value)
    for (provider, lane, state), value in snapshot["queue"].items():
        queue_units.labels(provider=provider, lane=lane, state=state).set(value)
    for (provider, lane), value in snapshot["oldest_due"].items():
        queue_oldest_due.labels(provider=provider, lane=lane).set(value)
    for (provider, lane), value in snapshot["last_good"].items():
        queue_last_good.labels(provider=provider, lane=lane).set(value)

    now = int(snapshot["created_at"])
    for task, row in snapshot["maintenance"].items():
        if not row["enabled"]:
            state = "disabled"
        elif int(row["lease_until"] or 0) > now:
            state = "running"
        elif int(row["next_due_at"]) > now:
            state = "scheduled"
        elif int(row["retry_not_before"] or 0) > now:
            state = "retry_wait"
        else:
            state = "due"
        maintenance_task_info.labels(task=task, state=state).set(1)
        maintenance_overdue.labels(task=task).set(max(0, now - int(row["next_due_at"])))
        maintenance_last_success.labels(task=task).set(int(row["last_success_at"] or 0))
        maintenance_failure_streak.labels(task=task).set(int(row["failure_count"] or 0))
    _publish_wellfound_catalog_snapshot(now)
    registry_snapshot_duration.set(float(duration))
    registry_snapshot_completed.set(now)


def _publish_wellfound_catalog_snapshot(now):
    """Expose accepted age separately from last attempt; warn once/day after eight days."""
    global _wellfound_catalog_warning_day
    from src.registry import source_catalogs

    accepted = source_catalogs.load("wellfound_roles") or {}
    updated_at = int(accepted.get("updated_at") or 0)
    age = max(0, int(now) - updated_at) if updated_at else -1
    wellfound_catalog_age.set(age)
    attempt = source_catalogs.load_attempt("wellfound_roles") or {}
    wellfound_catalog_last_attempt.set(int(attempt.get("attempted_at") or 0))
    _clear(wellfound_catalog_refresh_state)
    if attempt:
        wellfound_catalog_refresh_state.labels(
            str(attempt.get("outcome") or "unknown")[:32],
            str(attempt.get("reason") or "unknown")[:64],
        ).set(1)
    if age >= 8 * 86400:
        day = int(now) // 86400
        if day != _wellfound_catalog_warning_day:
            _wellfound_catalog_warning_day = day
            from src.config import logger
            logger.warning("Wellfound role catalog is stale", extra={
                "event": "wellfound_catalog_stale", "service": "Registry",
                "catalog_age_seconds": age, "warn_after_seconds": 8 * 86400,
                "release_fail_after_seconds": 14 * 86400,
                "last_attempt_outcome": str(attempt.get("outcome") or "missing")[:32],
                "last_attempt_reason": str(attempt.get("reason") or "missing")[:64],
            })


def record_wellfound_catalog_refresh(outcome, reason):
    """Event counter kept separate from the last-attempt gauge."""
    wellfound_catalog_refreshes.labels(str(outcome)[:32], str(reason)[:64]).inc()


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


def record_gate(source: str, platform: str, seen: int, not_india: int) -> None:
    """Record the pre-pipeline gate outcome for ONE board. Called from the adapter, which is
    the only place that still holds the rejected rows -- by the time the pipeline runs they
    are gone. Fail-open: a metrics error must never cost a board's jobs."""
    try:
        if seen:
            raw_items_seen.labels(source, platform).inc(seen)
        if not_india:
            gate_rejected.labels(source, platform, "not_india").inc(not_india)
    except Exception:
        pass


def record_source_run(source: str, ok: bool, duration_seconds: float,
                      status: Optional[str] = None) -> None:
    """Count one run.  ``status`` overrides the ok/error word; the dispatcher passes
    ``partial`` for a degraded unit, which source health also does not treat as a failure."""
    source_runs.labels(source, status or ("success" if ok else "error")).inc()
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
