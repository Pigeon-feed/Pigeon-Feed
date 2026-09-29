import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from src.config import Config, logger, run_context
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

# --- Job backbone (feed is jobs-only; insta/twitter tech-news split to ../pigeon-news-wip) ---
from src.maintenance import (configure_maintenance, run_capacity_check, run_due_maintenance_once,
                             run_named_maintenance, run_registry_reconcile,
                             run_registry_snapshot)
from src.discovery.discoverer import JobDiscovererService     # RSS -> pending
from src.enrichment.worker import EnrichmentWorker            # pending -> processed (no push)
from src.orchestrator import SOURCES, run_source, misfire_grace_seconds  # adapters -> pipeline -> processed
from src.delivery.worker import run_delivery                  # processed -> bot (gated)
from src.registry import boards as registry                   # SQLite board polling engine


# --- RSS discoverer (produces pending jobs from Google-Alerts feeds) ---
try:
    job_discoverer = JobDiscovererService()
except Exception:
    logger.exception("Failed to initialize JobDiscovererService",
                     extra={"service": "JobDiscovererService", "event_category": "initialization"})
    job_discoverer = None


async def run_job_discoverer():
    if job_discoverer:
        with run_context("rss_discovery") as rid:
            try:
                await job_discoverer.run_once(rid)
            except Exception:
                logger.exception("Scheduled job discoverer failed",
                                 extra={"event": "rss_discovery_failed", "service": "JobDiscovererService"})


def run_detail_enrich_sweep():
    """Second-chance enrichment: fill in the experience for jobs whose job description a fetch
    tick could not reach (a slow or benched phone). Best-effort, off the ingest write path.

    Why it exists: an unknown experience is read by the bot's scorer as MATCH-ALL, so the job is
    sent to freshers and seniors alike. Nothing revisited those rows before -- the structured
    sources set needs_enrichment=False. Measured 2026-08-07: 85.0% of jobs banded on a healthy
    proxy against 65.3% when it was benched, from identical code minutes apart.
    """
    from src.database.db import Database
    from src.pipeline.enrich_detail import enrich_pending_details
    with run_context("detail_enrich"):
        res = enrich_pending_details(Database())
        if res.get("scanned"):
            logger.info("Detail enrich sweep", extra={
                "event": "detail_enrich_sweep", "service": "DetailEnrich", **res})


async def run_continuous_enrichment_loop():
    """Continuous RSS-enrichment processor: pending -> extraction -> processed.
    Does NOT push (the delivery worker does). Pauses when the queue is empty."""
    logger.info("Starting continuous enrichment loop...",
                extra={"service": "EnrichmentWorker", "event_category": "initialization"})
    # try INSIDE the loop: a single cycle (or worker-construction) failure must retry,
    # not kill the loop. This is main's foreground task -- if it returns, the process
    # exits and the scheduler (sources/delivery/discovery) dies with it.
    worker = None
    while True:
        try:
            if worker is None:
                worker = EnrichmentWorker()
            with run_context("enrichment"):
                processed = await worker.run_continuous_cycle()
            await asyncio.sleep(120 if processed == 0 else 1)
        except asyncio.CancelledError:
            logger.info("Enrichment loop cancelled.")
            raise
        except Exception:
            logger.exception("Enrichment cycle failed; retrying in 30s",
                             extra={"service": "EnrichmentWorker"})
            worker = None  # rebuild next iteration in case the client/session is wedged
            await asyncio.sleep(30)


def _grace(*, hours: float = 0.0, minutes: float = 0.0) -> int:
    """How late a scheduled job may start and still run, as ONE FULL CADENCE.

    APScheduler's default is 1 second, which on a shared pool means "skip whenever anything
    else is running". A whole cadence says the opposite and is the behaviour every one of these
    jobs actually wants: start late if you must, never skip. Capped at an hour, because a job
    that is more than an hour behind should wait for its next slot rather than pile up.
    """
    return max(60, min(int(hours * 3600 + minutes * 60), 3600))


async def main():
    logger.info("Configuration validation started", extra={"event_category": "initialization"})
    Config.validate()
    logger.info("Configuration validation successful",
                extra={"event_category": "initialization", "status": "success"})

    # Phase 3b: expose /metrics for the host-native Grafana Alloy to scrape (feed is a
    # long-lived process, so an in-process pull endpoint is correct -- not pushgateway).
    from src.metrics import start_metrics_server
    metrics_port = getattr(Config, "METRICS_PORT", 9109)
    if start_metrics_server(metrics_port):
        logger.info("Metrics server started", extra={"event": "metrics_server_started", "port": metrics_port})

    # The scheduler pool serves maintenance, delivery retry, RSS and the explicit dispatcher-off
    # rollback path. Structured acquisition has its own globally bounded continuous dispatcher;
    # adapters no longer create nested request pools.
    executors = {"blocking_pool": ThreadPoolExecutor(max_workers=5)}
    scheduler = AsyncIOScheduler(executors=executors)

    # --- RSS discovery (async). Gated by RSS_ENABLED so a structured-only run (e.g. ATS-only)
    # skips the legacy Google-Alerts path. ---
    if Config.RSS_ENABLED:
        scheduler.add_job(run_job_discoverer, trigger="interval", minutes=20, id="job_discoverer",
                          misfire_grace_time=_grace(minutes=20),
                          coalesce=True, max_instances=1)

    # --- Board registry: bootstrap the local SQLite polling engine from the durable Mongo
    # catalog when empty (fresh box / wiped volume). No-op once populated -- never clobbers
    # live polling state. Only for the registry-backed sources that are enabled. ---
    from src.sources.ats import _boards_col
    from src.sources.workday import _wd_col
    if Config.ATS_INGESTER_ENABLED:
        registry.bootstrap_from_mongo(
            "ats", _boards_col(),
            allow_cold_recovery=Config.REGISTRY_ALLOW_COLD_RECOVERY,
        )
    if Config.WORKDAY_ENABLED:
        registry.bootstrap_from_mongo(
            "workday", _wd_col(),
            allow_cold_recovery=Config.REGISTRY_ALLOW_COLD_RECOVERY,
        )

    # --- Aggregator catalogs: validate and atomically reconcile each real provider ONCE before
    # any request work is claimed. Last-known-good generations remain runnable if another
    # provider's candidate is invalid; adapters never mutate catalogs in their hot fetch path. ---
    # --- Durable maintenance. Every known task is due-time/lease state in the named SQLite
    # registry, so deploys cannot reset a six-hour or daily clock. Catalog adoption is a boot
    # contract and the first exact metrics snapshot is built before source work becomes visible.
    # Remaining overdue tasks share one low-priority scheduler lane and execute one at a time.
    # One-time copy of the old Atlas listing memory into SQLite (no-op once done). Background:
    # it reads ~170k rows from M0 and must not delay the health gate.
    try:
        from src.database.db import Database
        Database().start_listing_memory_import()
    except Exception:
        logger.exception("Listing memory import could not start", extra={
            "event": "listing_memory_import_failed", "service": "ListingMemory"})

    configure_maintenance()
    run_named_maintenance("catalog_reconcile")
    if run_named_maintenance("registry_snapshot") is None:
        # Prometheus state is process-local. Republish durable truth on every boot without
        # pretending the scheduled maintenance boundary was due or moving that boundary.
        try:
            run_registry_snapshot()
        except Exception:
            logger.exception("Initial registry snapshot failed", extra={
                "event": "registry_snapshot_boot_failed", "service": "Maintenance"})
    scheduler.add_job(run_due_maintenance_once, trigger="interval", seconds=30,
                      id="maintenance_lane", executor="blocking_pool",
                      misfire_grace_time=60, coalesce=True, max_instances=1,
                      start_date=datetime.now(timezone.utc) + timedelta(seconds=5))

    # --- Structured sources. Registry-backed work, including browserless Wellfound, runs
    # through one long-lived dispatcher.
    # Each runs fetch -> pipeline -> processed, fully isolated (a broken source can't
    # affect the others). All gated OFF by default (per-source *_ENABLED flags). ---
    # APScheduler's default misfire_grace_time is ONE SECOND, so a run that can't start within a
    # second of its slot -- the blocking pool holds 5 workers shared by 12 jobs -- is dropped, not
    # deferred.
    # For the queue-backed sources that is harmless: their tick is only a "who is due?" pump and
    # SQLite's next_poll_at is the durable schedule, so due work is simply picked up by the next
    # tick. For a source with no per-item poll state the tick IS the fetch, so a dropped tick
    # silently loses that window. Grace = one full cadence: start late if we must, never skip.
    #
    # `start_date` staggers the sources and `jitter` keeps them from re-converging. Without
    # both, ats and niche (each on a 2-minute interval) would fire on the same second forever
    # and rebuild in miniature exactly the simultaneous burst this design removes.
    _now = datetime.now(timezone.utc)
    source_dispatcher = None
    dispatcher_enabled = bool(getattr(Config, "DISPATCHER_ENABLED", True))
    if dispatcher_enabled:
        from src.dispatch.continuous import get_dispatcher
        source_dispatcher = get_dispatcher()
        source_dispatcher.start()
    for spec in SOURCES:
        if spec.enabled and not dispatcher_enabled:
            grace = misfire_grace_seconds(spec)
            scheduler.add_job(run_source, trigger="interval", minutes=spec.tick_minutes,
                              id=f"src_{spec.name}", args=[spec], executor="blocking_pool",
                              misfire_grace_time=grace, coalesce=True, max_instances=1,
                              start_date=_now + timedelta(seconds=spec.offset_seconds))
            logger.info("Source scheduled", extra={"event_category": "initialization",
                        "source": spec.name, "tick_minutes": spec.tick_minutes,
                        "batch": spec.batch, "offset_s": spec.offset_seconds,
                        "jitter_s": 0, "deliver": spec.deliver,
                        "misfire_grace_s": grace})

    # Legacy recovery only.  In dispatcher mode a new LinkedIn job is withheld until its
    # durable `detail_work` unit reaches a terminal outcome; scheduling this Mongo scan as well
    # would duplicate the same phone request and bypass the shared broker.
    if not dispatcher_enabled:
        _enrich_min = float(getattr(Config, "DETAIL_ENRICH_MINUTES", 4))
        scheduler.add_job(run_detail_enrich_sweep, trigger="interval", minutes=_enrich_min,
                          id="detail_enrich_job", executor="blocking_pool",
                          misfire_grace_time=_grace(minutes=_enrich_min),
                          coalesce=True, max_instances=1,
                          start_date=_now + timedelta(seconds=75))

    # --- Delivery ---
    #
    # The PRIMARY path is now a push: `pipeline.ingest` hands each fresh batch to the pusher
    # thread the moment it is written, so nothing waits on a schedule.
    #
    # This tick is the RETRY SWEEP: it picks up only what the push could not deliver -- a bot
    # restart, a failed POST, a full hand-off queue, rows written before this change. Same
    # query, same `delivered=false` flag.
    #
    # `misfire_grace_time` matters here and was missing (B22). APScheduler's default is ONE
    # SECOND, and the blocking pool has 5 shared workers, so a tick that could not be dispatched
    # instantly was DROPPED rather than deferred -- silently losing that whole window.
    if getattr(Config, "DELIVERY_ENABLED", False):
        from src.delivery.pusher import get_pusher
        get_pusher().start()

    _retry_min = float(getattr(Config, "DELIVERY_RETRY_MINUTES", 15))
    scheduler.add_job(run_delivery, trigger="interval", minutes=_retry_min, id="delivery_job",
                      executor="blocking_pool",
                      misfire_grace_time=int(_retry_min * 60), coalesce=True, max_instances=1,
                      start_date=_now + timedelta(seconds=105))

    # --- What is actually on. One list, three readers. ---
    # The old banner named only the ENABLED sources and printed to stdout, so a switch that
    # failed to arrive was invisible: an absent name reads the same as a source nobody turned
    # on. Now every switch is reported with its value AND the layer that supplied it, as
    # gauges (Grafana, and what deploy.yml prints in the Action log) and as one log event.
    from src.config_report import switch_rows, render_text
    from src.metrics import publish_config_flags
    _rows = switch_rows()
    publish_config_flags(_rows)
    logger.info("Resolved configuration", extra={
        "event": "config_snapshot", "service": "Config", "event_category": "initialization",
        "switches": {name: ("on" if on else "off") for name, on, _ in _rows},
        "from_vault": sorted(n for n, _, src in _rows if src == "vault"),
        "scheduled_sources": [s.name for s in SOURCES if s.enabled]})
    print(render_text(_rows))
    print(f"  scheduled : {[s.name for s in SOURCES if s.enabled] or 'no sources enabled'}"
          f" · delivery tick every 15 min")
    print(f"  delivery  : PUSH on ingest · retry sweep every {_retry_min:g} min")
    print("  matching  : hosted job-centric matcher on bot (Groq + Voyage)")
    print("=" * 62)

    try:
        if Config.RSS_ENABLED:
            logger.info("Initial RSS discoverer run", extra={"event_category": "initialization"})
            await run_job_discoverer()
        scheduler.start()
        if Config.RSS_ENABLED:
            await run_continuous_enrichment_loop()   # foreground: enrichment + keep-alive
        else:
            logger.info("RSS disabled (RSS_ENABLED=0) -- structured sources only; process stays up "
                        "for the scheduler", extra={"event_category": "initialization"})
            await asyncio.Event().wait()             # keep the process alive for the scheduled jobs
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown signal received", extra={"event_category": "shutdown"})
        _shutdown(scheduler, source_dispatcher)
    except Exception:
        logger.exception("Unhandled exception in main", extra={"event_category": "error"})
        _shutdown(scheduler, source_dispatcher)


def _shutdown(scheduler, source_dispatcher=None) -> None:
    """Stop the scheduler, then give the pusher a moment to finish what it is holding.

    `DeliveryPusher.stop()` existed and was called from nowhere -- I grepped main.py and all of
    src/delivery and found zero call sites. The thread is a daemon, so the process exited with
    whatever was queued still in memory. Nothing was LOST (those rows are still
    `delivered=false` and the sweep re-sends them), but on a redeploy it meant up to a queue's
    worth of jobs waited a further 15 minutes for no reason. Draining first turns that into a
    few seconds. Bounded and best-effort: shutdown must never hang.
    """
    try:
        scheduler.shutdown()
    except Exception:
        logger.exception("Scheduler shutdown failed", extra={"event_category": "shutdown"})
    if source_dispatcher is not None:
        try:
            source_dispatcher.stop(timeout=15.0)
        except Exception:
            logger.exception("Source dispatcher shutdown failed",
                             extra={"event_category": "shutdown"})
    try:
        from src.delivery.pusher import get_pusher
        pusher = get_pusher()
        pending = pusher.qsize()
        pusher.stop(timeout=10.0)
        logger.info("Delivery pusher stopped", extra={
            "event": "pusher_stopped", "event_category": "shutdown",
            "queued_at_shutdown": pending, "left": pusher.qsize()})
    except Exception:
        logger.exception("Delivery pusher shutdown failed", extra={"event_category": "shutdown"})
    try:
        # Write the archive's in-memory buffer to the spool; the next boot uploads it.
        from src.archive import flush
        flush()
    except Exception:
        logger.exception("Archive flush at shutdown failed", extra={"event_category": "shutdown"})


if __name__ == "__main__":
    asyncio.run(main())
