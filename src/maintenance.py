"""Feed maintenance jobs executed through one durable, restart-safe lane."""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

from src.config import Config, logger, run_context
from src.registry import maintenance as schedule


_OWNER = f"maintenance-{uuid.uuid4().hex[:12]}"
_TASKS = {}


def run_janitor():
    from src.database.db import Database
    logger.info("Job janitor started", extra={
        "service": "JobJanitor", "event_category": "maintenance"})
    Database().cleanup_stuck_jobs(timeout_hours=1)
    logger.info("Job janitor complete", extra={
        "service": "JobJanitor", "event_category": "maintenance"})
    return True


def run_registry_reconcile():
    """Fingerprint-gated board reconciliation; exceptions belong to the durable runner."""
    from src.registry import boards
    from src.sources.ats import _boards_col
    from src.sources.workday import _wd_col
    if Config.ATS_INGESTER_ENABLED:
        boards.reconcile_from_mongo("ats", _boards_col())
    if Config.WORKDAY_ENABLED:
        boards.reconcile_from_mongo("workday", _wd_col())
    return True


def run_catalog_reconcile():
    from src.registry.catalogs import reconcile_code_catalogs
    reconcile_code_catalogs(
        include_niche=Config.NICHE_ENABLED,
        include_jobspy=Config.JOBSPY_ENABLED,
        include_wellfound=(Config.WELLFOUND_ENABLED or Config.WELLFOUND_FETCH_ONLY),
    )
    return True


def run_cutshort_catalog_refresh():
    from src.registry.catalogs import refresh_cutshort_catalog
    with _catalog_request_scope("listing:cutshort", 0.25):
        refresh_cutshort_catalog()
    return True


def run_wellfound_catalog_refresh():
    from src.registry.catalogs import refresh_wellfound_catalog
    with _catalog_request_scope("listing:wellfound", float(Config.WELLFOUND_START_GAP_S)):
        refresh_wellfound_catalog()
    return True


def _catalog_request_scope(route_key, host_gap):
    """Put slow catalog HTTP through the same persisted direct/global start contracts."""
    from src.dispatch.request_gate import request_scope
    from src.registry import health

    def wait_for_start():
        direct_rate = float(Config.DISPATCH_DIRECT_REQUESTS_PER_SECOND)
        global_gap = float(Config.DISPATCH_GLOBAL_START_GAP_S)
        claims = [
            {"scope_type": "direct_host", "scope_id": route_key, "capacity": 1,
             "refill_per_second": 1.0 / max(float(host_gap), 0.001),
             "min_start_gap_seconds": float(host_gap)},
            {"scope_type": "contract", "scope_id": "dispatcher:direct", "capacity": 1,
             "refill_per_second": direct_rate,
             "min_start_gap_seconds": 1.0 / direct_rate},
            {"scope_type": "contract", "scope_id": "dispatcher:global-start", "capacity": 1,
             "refill_per_second": 1.0 / max(global_gap, 0.001),
             "min_start_gap_seconds": global_gap},
        ]
        while True:
            allowed, wait = health.claim_rate_bundle(claims)
            if allowed:
                return
            time.sleep(max(0.01, min(float(wait or 0.01), 60.0)))

    return request_scope(wait_for_start, first_already_admitted=False,
                         decoded_limit=32 * 1024 * 1024)


def run_listing_prune():
    from src.registry import listings
    listings.prune_seen()
    return True


def run_listing_memory_purge():
    """Delete expired listing-memory rows (reads already ignore them) and publish its size."""
    from src import metrics
    from src.database.db import Database
    store = Database().listings
    deleted = store.purge_expired()
    try:
        stats = store.stats()
        metrics.listing_memory_purged.inc(deleted)
        metrics.listing_memory_rows.labels("listing_memory").set(stats["rows"])
        metrics.listing_memory_rows.labels("archive_hashes").set(stats["archive_rows"])
        metrics.listing_memory_bytes.set(stats["bytes"])
        metrics.listing_memory_file_bytes.labels("db").set(stats["bytes"])
        metrics.listing_memory_file_bytes.labels("wal").set(stats.get("wal_bytes", 0))
    except Exception:
        pass            # telemetry must never fail the maintenance job
    return True


def run_resource_snapshot():
    from src.resource_snapshot import run_resource_snapshot as snapshot
    return snapshot()


def run_archive_upload():
    from src.archive import upload_closed_files
    return upload_closed_files()


def run_listing_memory_backup():
    from src.archive import backup_listing_memory
    return backup_listing_memory()


def run_registry_snapshot():
    from src.metrics import refresh_registry_gauges
    if refresh_registry_gauges() is False:
        raise RuntimeError("registry_snapshot_failed")
    return True


def run_registry_work_purge():
    """Drain one small batch of obsolete dispatcher history from each work table."""
    from src.registry import work_purge
    deleted = work_purge.purge_finished_work()
    logger.info("Registry work purge complete", extra={
        "event": "registry_work_purge", "service": "Maintenance", **deleted,
    })
    return True


def run_occupation_card_sync():
    from src.database.occupation_card_library import sync_pending_from_mongo
    return sync_pending_from_mongo(limit=64)


def run_occupation_card_backup():
    from src.database.occupation_card_library import verify_and_backup
    return verify_and_backup()


def _run_capacity_check_once():
    """Warn before Atlas M0 exceeds its projected TTL steady state."""
    if not getattr(Config, "CAPACITY_ALERT_ENABLED", True):
        return True
    from src.database.db import Database
    from src.database.schemas import _RETENTION_DAYS
    db = Database()
    stats = db.db.command("dbstats")
    mb = 1024 * 1024
    # Atlas M0 counts UNCOMPRESSED data plus indexes against its 512 MB, not the compressed
    # `storageSize` on disk. Measured 2026-09-29: dataSize 434 + index 90 = 524 MB (writes
    # blocked) while storageSize + index read 348 MB, so the old formula never warned.
    used_mb = (stats.get("dataSize", 0) + stats.get("indexSize", 0)) / mb
    limit_mb = float(getattr(Config, "CAPACITY_LIMIT_MB", 512))

    since = datetime.now(timezone.utc) - timedelta(days=1)
    ingest_24h = db.jobs.count_documents({"added_at": {"$gte": since}})
    n_jobs = db.jobs.count_documents({})
    jobs_mb = 0.0
    try:
        js = db.db.command("collstats", "jobs")
        jobs_mb = (js.get("size", 0) + js.get("totalIndexSize", 0)) / mb
    except Exception:
        pass
    kb_per_job = (jobs_mb * 1024 / n_jobs) if n_jobs else 1.12
    other_mb = max(0.0, used_mb - jobs_mb)
    projected_mb = other_mb + (ingest_24h * _RETENTION_DAYS * kb_per_job / 1024)
    pct_now = 100 * used_mb / limit_mb
    pct_proj = 100 * projected_mb / limit_mb

    logger.info("Capacity check", extra={
        "event": "capacity_check", "service": "Capacity", "event_category": "maintenance",
        "used_mb": round(used_mb, 1), "pct_now": round(pct_now, 1),
        "ingest_24h": ingest_24h, "kb_per_job": round(kb_per_job, 2),
        "projected_mb": round(projected_mb, 1), "pct_projected": round(pct_proj, 1),
        "retention_days": _RETENTION_DAYS})

    rate_limit = getattr(Config, "CAPACITY_ALERT_JOBS_PER_DAY", 30000)
    pct_limit = getattr(Config, "CAPACITY_ALERT_PROJECTED_PCT", 75)
    reason = None
    if pct_proj >= pct_limit:
        reason = f"projected {pct_proj:.0f}% of {limit_mb:.0f} MB"
    elif ingest_24h >= rate_limit:
        reason = f"ingest {ingest_24h:,}/day over {rate_limit:,}"
    if reason:
        from src.notifier.admin_alerts import try_admin_alert
        try_admin_alert(lambda c: c.send_capacity_alert(
            reason, ingest_24h, used_mb, pct_now, projected_mb, _RETENTION_DAYS))
    return True


def run_capacity_check():
    """Fail-open public wrapper; the durable lane records a False result as failure."""
    try:
        return _run_capacity_check_once()
    except Exception:
        logger.exception("Capacity check failed", extra={
            "event": "capacity_check_failed", "service": "Capacity"})
        return False


def task_definitions():
    """The complete bounded manifest for this configured deployment."""
    tasks = [
        # While the historical backlog drains this cheap bounded pass must run before the
        # expensive snapshot.  Once drained it is four indexed no-op deletes and both tasks
        # settle onto their one-minute cadence.
        {"task_name": "registry_work_purge", "schedule_version": "v1",
         "interval_seconds": 60, "priority": -1, "lease_seconds": 60,
         "handler": run_registry_work_purge},
        {"task_name": "registry_snapshot", "schedule_version": "v2", "interval_seconds": 60,
         "priority": 0, "lease_seconds": 60, "handler": run_registry_snapshot},
        {"task_name": "job_janitor", "schedule_version": "v1", "interval_seconds": 86400,
         "priority": 100, "lease_seconds": 900, "handler": run_janitor},
        {"task_name": "occupation_card_sync", "schedule_version": "v1",
         "interval_seconds": 300, "priority": 90, "lease_seconds": 120,
         "handler": run_occupation_card_sync},
        {"task_name": "occupation_card_backup", "schedule_version": "v1",
         "interval_seconds": 86400, "priority": 105, "lease_seconds": 300,
         "handler": run_occupation_card_backup},
    ]
    if Config.ATS_INGESTER_ENABLED or Config.WORKDAY_ENABLED:
        interval = max(60, int(float(getattr(Config, "REGISTRY_RECONCILE_H", 6)) * 3600))
        tasks.append({"task_name": "registry_reconcile", "schedule_version": "v1",
                      "interval_seconds": interval, "priority": 20,
                      "lease_seconds": 900, "handler": run_registry_reconcile})
    if (Config.NICHE_ENABLED or Config.JOBSPY_ENABLED or Config.WELLFOUND_ENABLED or
            Config.WELLFOUND_FETCH_ONLY):
        tasks.append({"task_name": "catalog_reconcile", "schedule_version": "v1",
                      "interval_seconds": 21600, "priority": 10,
                      "lease_seconds": 900, "handler": run_catalog_reconcile})
    if Config.NICHE_ENABLED:
        tasks.append({"task_name": "cutshort_catalog_refresh", "schedule_version": "v2",
                      "interval_seconds": 7 * 86400, "priority": 11,
                      "lease_seconds": 900, "handler": run_cutshort_catalog_refresh})
    if Config.WELLFOUND_ENABLED or Config.WELLFOUND_FETCH_ONLY:
        tasks.append({"task_name": "wellfound_catalog_refresh", "schedule_version": "v1",
                      "interval_seconds": 7 * 86400, "priority": 12,
                      "lease_seconds": 900, "handler": run_wellfound_catalog_refresh})
    if Config.NICHE_ENABLED or Config.JOBSPY_ENABLED:
        tasks.append({"task_name": "listing_seen_prune", "schedule_version": "v1",
                      "interval_seconds": 86400, "priority": 110,
                      "lease_seconds": 900, "handler": run_listing_prune})
    tasks.append({"task_name": "resource_snapshot", "schedule_version": "v1",
                  "interval_seconds": 300, "priority": 5, "lease_seconds": 120,
                  "handler": run_resource_snapshot})
    tasks.append({"task_name": "listing_memory_purge", "schedule_version": "v1",
                  "interval_seconds": 3600, "priority": 108, "lease_seconds": 900,
                  "handler": run_listing_memory_purge})
    if getattr(Config, "ARCHIVE_ENABLED", False):
        tasks.append({"task_name": "archive_upload", "schedule_version": "v1",
                      "interval_seconds": 300, "priority": 95, "lease_seconds": 900,
                      "handler": run_archive_upload})
    if getattr(Config, "LISTING_BACKUP_ENABLED", False):
        tasks.append({"task_name": "listing_memory_backup", "schedule_version": "v1",
                      "interval_seconds": 86400, "priority": 106, "lease_seconds": 1800,
                      "handler": run_listing_memory_backup})
    if getattr(Config, "CAPACITY_ALERT_ENABLED", True):
        interval = max(60, int(float(getattr(Config, "CAPACITY_CHECK_H", 24)) * 3600))
        tasks.append({"task_name": "capacity_check", "schedule_version": "v1",
                      "interval_seconds": interval, "priority": 120,
                      "lease_seconds": 900, "handler": run_capacity_check})
    return tasks


def configure_maintenance(*, now=None):
    global _TASKS
    definitions = task_definitions()
    _TASKS = {item["task_name"]: item for item in definitions}
    schedule.reconcile(definitions, now=now)
    return list(_TASKS)


def _error_code(exc):
    text = str(exc).lower()
    if isinstance(exc, (ValueError, KeyError)):
        return "invalid_configuration", "permanent_failure"
    if "credential" in text or "unauthorized" in text or "forbidden" in text:
        return "credential", "permanent_failure"
    if "snapshot" in text:
        return "snapshot_failed", "transient_failure"
    return "execution_error", "transient_failure"


def _execute(claimed):
    name = claimed["task_name"]
    task = _TASKS.get(name)
    if task is None:
        schedule.finish(name, claimed["lease_token"], outcome="permanent_failure",
                        error_code="unknown_task")
        return False
    started = time.monotonic()
    try:
        with run_context(f"maintenance:{name}"):
            result = task["handler"]()
        if result is False:
            raise RuntimeError("handler_reported_failure")
        schedule.finish(name, claimed["lease_token"], outcome="success")
        elapsed = time.monotonic() - started
        try:
            from src import metrics
            metrics.maintenance_runs.labels(task=name, outcome="success", reason="none").inc()
            metrics.maintenance_run_seconds.labels(task=name).observe(elapsed)
        except Exception:
            pass
        logger.info("Maintenance task complete", extra={
            "event": "maintenance_complete", "service": "Maintenance",
            "task": name, "outcome": "success", "scheduled_due_at": claimed["next_due_at"],
            "duration_ms": int(elapsed * 1000),
        })
        return True
    except Exception as exc:
        code, outcome = _error_code(exc)
        schedule.finish(name, claimed["lease_token"], outcome=outcome, error_code=code)
        elapsed = time.monotonic() - started
        try:
            from src import metrics
            metrics.maintenance_runs.labels(task=name, outcome=outcome, reason=code).inc()
            metrics.maintenance_run_seconds.labels(task=name).observe(elapsed)
        except Exception:
            pass
        logger.exception("Maintenance task failed", extra={
            "event": "maintenance_failed", "service": "Maintenance", "task": name,
            "outcome": outcome, "error_code": code,
            "scheduled_due_at": claimed["next_due_at"],
            "duration_ms": int(elapsed * 1000),
        })
        return False


def run_due_maintenance_once(*, now=None):
    if not _TASKS:
        configure_maintenance(now=now)
    leases = {name: task["lease_seconds"] for name, task in _TASKS.items()}
    row = schedule.claim(_OWNER, now=now, lease_seconds=leases)
    return None if row is None else _execute(row)


def run_named_maintenance(task_name, *, now=None):
    if not _TASKS:
        configure_maintenance(now=now)
    task = _TASKS.get(task_name)
    if task is None:
        return None
    row = schedule.claim(_OWNER, now=now, lease_seconds=task["lease_seconds"],
                         task_name=task_name)
    return None if row is None else _execute(row)
