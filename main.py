import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from src.config import Config, logger, run_context
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

# --- Job backbone (feed is jobs-only; insta/twitter tech-news split to ../pigeon-news-wip) ---
from src.maintenance import run_janitor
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


def run_registry_reconcile():
    """Auto-sync the SQLite polling engine from the durable Mongo catalog so a BigQuery
    refresh (which updates Mongo externally) reaches the running server with NO manual step.
    Cheap fingerprint-gated inside -> a near-free no-op when the catalog is unchanged."""
    from src.sources.ats import _boards_col
    from src.sources.workday import _wd_col
    from src.sources.oracle import _oc_col
    with run_context("registry_reconcile"):
        try:
            if Config.ATS_INGESTER_ENABLED:
                registry.reconcile_from_mongo("ats", _boards_col())
            if Config.WORKDAY_ENABLED:
                registry.reconcile_from_mongo("workday", _wd_col())
            if Config.ORACLE_ENABLED:
                registry.reconcile_from_mongo("oracle", _oc_col())
        except Exception:
            logger.exception("Registry reconcile failed",
                             extra={"event": "reconcile_failed", "service": "Registry"})


def run_capacity_check():
    """Warn (admin-only) before Atlas M0 runs out of room -- on a PROJECTION, not on today's disk.

    Every job written carries a 10-day TTL (schemas.py `_RETENTION_DAYS`), so the collection
    reaches a steady state of `retention_days x daily_ingest` rather than growing forever. That
    makes the ingest RATE the real limit: at the measured ~1.12 KB/job on disk, 512 MB is about
    456k jobs, i.e. ~40k/day. Alerting on current usage would fire only after writes had already
    begun failing, so we alert when the PROJECTED steady state crosses the threshold.

    Runs on the blocking pool; never raises (a monitoring failure must not stop ingestion).
    """
    if not getattr(Config, "CAPACITY_ALERT_ENABLED", True):
        return
    from datetime import datetime, timedelta, timezone as _tz
    with run_context("capacity_check"):
        try:
            from src.database.db import Database
            from src.database.schemas import _RETENTION_DAYS
            db = Database()
            stats = db.db.command("dbstats")
            mb = 1024 * 1024
            used_mb = (stats.get("storageSize", 0) + stats.get("indexSize", 0)) / mb
            limit_mb = float(getattr(Config, "CAPACITY_LIMIT_MB", 512))

            since = datetime.now(_tz.utc) - timedelta(days=1)
            ingest_24h = db.jobs.count_documents({"added_at": {"$gte": since}})
            n_jobs = db.jobs.count_documents({})
            # Per-job cost measured from THIS deployment, not a constant -- index and document
            # shape drift over time, and a hardcoded 1.12 KB would silently go stale.
            jobs_mb = 0.0
            try:
                js = db.db.command("collstats", "jobs")
                jobs_mb = (js.get("storageSize", 0) + js.get("totalIndexSize", 0)) / mb
            except Exception:
                pass
            kb_per_job = (jobs_mb * 1024 / n_jobs) if n_jobs else 1.12
            other_mb = max(0.0, used_mb - jobs_mb)
            projected_mb = other_mb + (ingest_24h * _RETENTION_DAYS * kb_per_job / 1024)
            pct_now = 100 * used_mb / limit_mb
            pct_proj = 100 * projected_mb / limit_mb

            # Rows with no vector. Nothing walks the collection on a schedule since the
            # embedding sweep was removed, and this job already does a periodic count, so the
            # gauge lives here. Any non-zero value is a defect, not a queue draining.
            try:
                from src.metrics import embedding_backlog
                embedding_backlog.set(db.jobs.count_documents(
                    {"embedding_status": {"$in": ["pending", "failed"]}}))
            except Exception:
                pass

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
        except Exception:
            logger.exception("Capacity check failed",
                             extra={"event": "capacity_check_failed", "service": "Capacity"})


async def run_continuous_enrichment_loop():
    """Continuous RSS-enrichment processor: pending -> Jina+Groq+embed -> processed.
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

    # Five, raised from three on 2026-08-08 when the JobSpy tier grew a second paced stage.
    #
    # These slots are held by jobs that are almost entirely ASLEEP, not busy. A LinkedIn tick
    # holds one for up to 90s of its 120s interval and the detail-enrich sweep for ~64s of its
    # 240s -- both spend over 90% of that waiting out a 1.6s-per-request pace, because the limit
    # they respect is LinkedIn's, not this box's. Measured duty cycle across every scheduled job
    # is ~150% of one slot, so three is enough on AVERAGE and not at the peak: when those two
    # overlap, two of three slots are gone and ats/niche/embed contend for the last one.
    #
    # A sleeping thread costs a stack and nothing else -- no CPU, no sockets, no memory worth
    # counting on a 2 GiB box. The thing that would actually hurt this shape is CONCURRENT WORK,
    # and that is bounded elsewhere: each source's own fetch pool (ATS 8, Workday 4), the
    # proxy pacer, and the per-tick batches. Raising this number adds waiting room, not load.
    executors = {"blocking_pool": ThreadPoolExecutor(max_workers=5)}
    scheduler = AsyncIOScheduler(executors=executors)

    # --- RSS discovery (async). Gated by RSS_ENABLED so a structured-only run (e.g. ATS-only)
    # skips the legacy Google-Alerts path. ---
    if Config.RSS_ENABLED:
        scheduler.add_job(run_job_discoverer, trigger="interval", minutes=20, id="job_discoverer",
                          misfire_grace_time=_grace(minutes=20),
                          coalesce=True, max_instances=1)

    # --- Janitor: reset stuck jobs (expiry handled by the Mongo TTL index) ---
    #
    # `_grace()` on every blocking-pool job below. APScheduler's default misfire_grace_time is
    # ONE SECOND: a job that cannot be dispatched within a second of its slot is DISCARDED, not
    # deferred. The pool has 5 workers shared with 12 jobs, and a source tick really does hold
    # one for 9-56 s (measured p50/p99 on the server), so anything with the default grace was
    # being dropped whenever a tick was in flight. B22 fixed exactly this for `delivery_job`
    # and the fix was never applied to the other five -- including `detail_enrich_job`, the
    # second-chance experience sweep whose whole value depends on running often.
    scheduler.add_job(run_janitor, trigger="interval", hours=24, id="janitor_job",
                      executor="blocking_pool", misfire_grace_time=_grace(hours=24),
                      coalesce=True, max_instances=1)

    # --- Atlas M0 capacity watch: admin-only alert on the PROJECTED steady state. ---
    if getattr(Config, "CAPACITY_ALERT_ENABLED", True):
        _cap_h = getattr(Config, "CAPACITY_CHECK_H", 24)
        scheduler.add_job(run_capacity_check, trigger="interval", hours=_cap_h,
                          id="capacity_check", executor="blocking_pool",
                          misfire_grace_time=_grace(hours=_cap_h),
                          coalesce=True, max_instances=1)

    # --- Board registry: bootstrap the local SQLite polling engine from the durable Mongo
    # catalog when empty (fresh box / wiped volume). No-op once populated -- never clobbers
    # live polling state. Only for the registry-backed sources that are enabled. ---
    from src.sources.ats import _boards_col
    from src.sources.workday import _wd_col
    from src.sources.oracle import _oc_col
    if Config.ATS_INGESTER_ENABLED:
        registry.bootstrap_from_mongo("ats", _boards_col())
    if Config.WORKDAY_ENABLED:
        registry.bootstrap_from_mongo("workday", _wd_col())
    if Config.ORACLE_ENABLED:
        registry.bootstrap_from_mongo("oracle", _oc_col())

    # --- Listing queue: seed the niche work units (one per listing page / skill slug). Runs on
    # every boot because it is INSERT OR IGNORE -- it picks up slugs added since the last
    # deploy and never resets live polling state. Depth beyond page 1 is discovered at runtime
    # from a full slate, so this seeds only the entry points. ---
    if Config.NICHE_ENABLED:
        from src.registry import listings as _listings
        from src.sources import niche as _niche
        _specs = _niche.seed_specs()
        _seeded = _listings.seed_targets(_specs)
        # A slug removed from the code must also leave the queue, or its already-discovered
        # pages keep coming due and keep being fetched.
        _retired = _listings.retire_unlisted_targets(_specs)
        logger.info("Listing queue ready", extra={
            "event_category": "initialization", "service": "Niche", "seeded": _seeded,
            "retired": _retired, "targets_total": _listings.count_targets(),
            "targets_active": _listings.count_targets(active_only=True)})

        def _prune_seen_listings():
            _listings.prune_seen()

        # Daily: expire cache entries not seen for LISTING_SEEN_TTL_DAYS, so every job is
        # re-parsed at least weekly (picks up edits, bounds the table).
        scheduler.add_job(_prune_seen_listings, trigger="interval", hours=24,
                          id="listing_seen_prune", executor="blocking_pool",
                          misfire_grace_time=_grace(hours=24),
                          coalesce=True, max_instances=1)

    # --- Registry reconcile: keep SQLite in sync with the Mongo catalog on an interval, so a
    # BigQuery refresh (updates Mongo from a laptop) auto-propagates to the running server --
    # adds new boards, retires dropped ones, never touches live polling state. No-op when the
    # catalog fingerprint is unchanged, so it's cheap to run often. ---
    if Config.ATS_INGESTER_ENABLED or Config.WORKDAY_ENABLED:
        _rec_h = getattr(Config, "REGISTRY_RECONCILE_H", 6)
        scheduler.add_job(run_registry_reconcile, trigger="interval", hours=_rec_h,
                          id="registry_reconcile", executor="blocking_pool",
                          misfire_grace_time=_grace(hours=_rec_h),
                          coalesce=True, max_instances=1)

        # Publish registry state (poll_tier / has_india / last_status counts) to Prometheus.
        # This is the ONLY way to see those numbers: they are computed into local SQLite and
        # never written back to Mongo, so `has_india` in Atlas is 0 for every board forever.
        # Reads local SQLite only -- no Atlas round-trip, no M0 storage cost. 5 min because it
        # is a snapshot of slow-moving state, not an event stream.
        def _registry_gauges():
            from src.metrics import refresh_registry_gauges
            refresh_registry_gauges()

        scheduler.add_job(_registry_gauges, trigger="interval", minutes=5,
                          id="registry_gauges", executor="blocking_pool",
                          misfire_grace_time=_grace(minutes=5),
                          coalesce=True, max_instances=1)

    # --- Structured sources: one scheduled job per ENABLED adapter, via the orchestrator.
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
    # --- Load the embedding model BEFORE any source tick can run. ---
    #
    # Embedding is on the ingest path and has no sweep behind it, so the model failing to load is
    # the one embedding failure that would affect every job at once. Doing it here turns that into
    # a single loud line at boot instead of a quiet failure inside whichever source ticked first
    # -- where it reads as "that source is broken". It also keeps the ~0.4 s ONNX load out of a
    # tick's budget. Never fatal: a feed that cannot embed must still fetch and deliver.
    from src.pipeline.embed import preload as _embed_preload
    _embed_ready = _embed_preload()

    # `start_date` staggers the sources and `jitter` keeps them from re-converging. Without
    # both, ats and niche (each on a 2-minute interval) would fire on the same second forever
    # and rebuild in miniature exactly the simultaneous burst this design removes.
    _now = datetime.now(timezone.utc)
    for spec in SOURCES:
        if spec.enabled:
            grace = misfire_grace_seconds(spec)
            jitter = max(1, int(spec.tick_minutes * 60 * 0.05))     # +/-5% of the interval
            scheduler.add_job(run_source, trigger="interval", minutes=spec.tick_minutes,
                              id=f"src_{spec.name}", args=[spec], executor="blocking_pool",
                              misfire_grace_time=grace, coalesce=True, max_instances=1,
                              jitter=jitter,
                              start_date=_now + timedelta(seconds=spec.offset_seconds))
            logger.info("Source scheduled", extra={"event_category": "initialization",
                        "source": spec.name, "tick_minutes": spec.tick_minutes,
                        "batch": spec.batch, "offset_s": spec.offset_seconds,
                        "jitter_s": jitter, "deliver": spec.deliver,
                        "misfire_grace_s": grace})

    # Second-chance detail enrichment. Runs OFTEN, because the delivery worker only holds an
    # unplaced job for DELIVER_DETAIL_GRACE_MINUTES before sending it anyway -- this has to win
    # that race most of the time to be worth anything.
    _enrich_min = float(getattr(Config, "DETAIL_ENRICH_MINUTES", 4))
    scheduler.add_job(run_detail_enrich_sweep, trigger="interval", minutes=_enrich_min,
                      id="detail_enrich_job", executor="blocking_pool", jitter=15,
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
                      executor="blocking_pool", jitter=30,
                      misfire_grace_time=int(_retry_min * 60), coalesce=True, max_instances=1)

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
    print(f"  embedding : INLINE in the pipeline (no sweep) · model "
          f"{'ready' if _embed_ready else 'UNAVAILABLE - jobs will ship with no vector'}")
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
        _shutdown(scheduler)
    except Exception:
        logger.exception("Unhandled exception in main", extra={"event_category": "error"})
        _shutdown(scheduler)


def _shutdown(scheduler) -> None:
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


if __name__ == "__main__":
    asyncio.run(main())
