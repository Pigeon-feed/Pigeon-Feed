"""Orchestrator — runs enabled source adapters through the ingest pipeline.

Holds the SOURCES registry: the single place that declares which adapters exist,
their cadence, and which Config flag enables them (replacing the per-ingester wiring
that was scattered across main.py). Each source runs in ISOLATION -- one adapter
raising can't affect the others -- and per-source health is recorded to source_health.

Delivery is a separate worker (Stage G); the orchestrator only fetches + writes.
"""
import time
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from src.config import Config, logger, run_context
from src.database.db import Database
from src import metrics
from src.notifier.admin_alerts import try_admin_alert
from src.pipeline import pipeline
from src.adapters.ats import AtsAdapter
from src.adapters.jobspy import JobSpyAdapter
from src.adapters.niche import NicheAdapter
from src.adapters.oracle import OracleAdapter
from src.adapters.workday import WorkdayAdapter
from src.adapters.wellfound import WellfoundAdapter


def _fresh() -> bool:
    return bool(getattr(Config, "FRESH_MODE", True))


def _cfg(name, default):
    return getattr(Config, name, default)


@dataclass
class SourceSpec:
    """How one source is scheduled.

    Every source is the same shape: a SMALL tick that drains a BOUNDED batch from a durable
    queue. That shape is the whole point, and it replaced an interval measured in hours.

    Why it changed. The ATS queue is oversubscribed. `bootstrap_from_mongo` inserts each board
    on the `new` tier (POLL_NEW_H = 3h), so 37,863 boards ask for ~12,600 fetches an hour while
    a 30-minute tick capped at 800 could deliver 1,600. `get_due_boards` therefore never
    returned a partial batch: every tick took the full 800 and pushed them through 32 threads
    at once. It did not occasionally spike -- it spiked at maximum, twice an hour, by
    construction, and Workday did the same on its own offset. That is the 15-20 minute CPU
    pattern on the server, and on a burstable shape the hypervisor answers a burst with steal
    time, so bursting also gets less work done.

    Shrinking the tick does not change throughput. 800 boards per 30 minutes and 80 per 2
    minutes are the same rate; only the peak differs. Peak concurrent requests drop from 56
    (32 ATS + 24 Workday) to about 12.

    `batch` is passed to the adapter, so there is ONE place that says how much work a tick
    does. `offset_seconds` staggers the sources so their ticks never land together.
    """
    name: str
    factory: Callable[[Optional[int]], object]   # batch -> a fresh adapter instance
    tick_minutes: float             # scheduler interval
    batch: Optional[int]            # work units per tick (boards / pages / queries)
    offset_seconds: int             # stagger, so two sources never fire on the same second
    enabled_flag: str               # Config attribute that gates this source
    deliver_flag: str               # Config attribute that gates DELIVERY of this source

    @property
    def enabled(self) -> bool:
        return bool(getattr(Config, self.enabled_flag, False))

    @property
    def deliver(self) -> bool:
        return bool(getattr(Config, self.deliver_flag, False))

    @property
    def cadence_h(self) -> float:
        return self.tick_minutes / 60.0


# The single source registry. All ingestion + delivery gated OFF by default (Config flags).
#
# Capacity check for the two that matter, at the defaults below:
#   ats   80 boards x 720 ticks/day = 57,600/day  vs  37,863 boards (24h floor) -> 1.5x headroom
#   niche  8 pages  x 720 ticks/day =  5,760/day  vs  ~4,000/day of tiered demand
# Raise the batch, not the tick, if the registry grows -- a longer tick brings the burst back.
SOURCES: List[SourceSpec] = [
    SourceSpec("ats", lambda b: AtsAdapter(max_boards=b),
               _cfg("ATS_TICK_MINUTES", 2.0), _cfg("ATS_MAX_BOARDS_PER_RUN", 80), 0,
               "ATS_INGESTER_ENABLED", "ATS_DELIVER"),
    SourceSpec("niche", lambda b: NicheAdapter(fresh=_fresh(), max_targets=b),
               _cfg("NICHE_TICK_MINUTES", 2.0), _cfg("NICHE_MAX_TARGETS_PER_TICK", 8), 20,
               "NICHE_ENABLED", "NICHE_DELIVER"),
    # Only 76 boards, so this needs a fraction of the ATS rate. A longer tick is fine here
    # BECAUSE the batch is small -- the burst risk is batch x concurrency, not the interval.
    SourceSpec("workday", lambda b: WorkdayAdapter(max_boards=b),
               _cfg("WORKDAY_TICK_MINUTES", 10.0), _cfg("WORKDAY_MAX_BOARDS_PER_RUN", 8), 40,
               "WORKDAY_ENABLED", "WORKDAY_DELIVER"),
    # Oracle Recruiting Cloud. Same population and cadence logic as Workday -- a small set of
    # large enterprises -- and a separate offset so their ticks never land together.
    SourceSpec("oracle", lambda b: OracleAdapter(max_boards=b),
               _cfg("ORACLE_TICK_MINUTES", 10.0), _cfg("ORACLE_MAX_BOARDS_PER_RUN", 8), 80,
               "ORACLE_ENABLED", "ORACLE_DELIVER"),
    # Queue-backed. `batch` is the NON-proxied budget; the adapter carries a second, smaller one
    # for LinkedIn/Naukri because those share a single mobile phone and are limited by that IP
    # rather than by time. See docs/jobspy-adapter-design.md.
    SourceSpec("jobspy", lambda b: JobSpyAdapter(max_targets=b),
               _cfg("JOBSPY_TICK_MINUTES", 2.0), _cfg("JOBSPY_MAX_TARGETS_PER_TICK", 20), 60,
               "JOBSPY_ENABLED", "JOBSPY_DELIVER"),
    # Naukri used to sit here as its own headed-browser source. It was REMOVED 2026-08-08:
    # `jobapi/v3/search` turned out to gate on a single computable header, so Naukri now runs
    # inside the JobSpy tier through src/sources/naukri.py -- with the queue, the verdicts, the
    # proxy pool and the tiering it never had here. Keeping both would have fetched Naukri twice
    # and cost a Chromium, an xvfb display and a second server for the privilege.
    #
    # WIP browser sources. They keep a whole-run cadence until each is hardened and moved onto
    # the queue (a target there is one listing page). `batch=None` means "adapter default".
    SourceSpec("wellfound", lambda b: WellfoundAdapter(),
               180.0, None, 100, "WELLFOUND_ENABLED", "WELLFOUND_DELIVER"),
]

SOURCES_BY_NAME: Dict[str, SourceSpec] = {s.name: s for s in SOURCES}


def enabled_sources() -> List[SourceSpec]:
    return [s for s in SOURCES if s.enabled]


def misfire_grace_seconds(spec: SourceSpec) -> int:
    """How late a source run may start and still run, instead of being dropped.

    APScheduler's default is ONE SECOND, so any run that can't be dispatched immediately -- the
    blocking pool has 5 workers shared by 12 jobs (sources, delivery, enrich, gauges,
    janitor, capacity, prune, reconcile) -- is skipped outright.
    That's harmless for the registry-backed sources (their tick is just a "who is due?" pump;
    `next_poll_at` is the durable schedule, so due boards roll to the next tick) but not for the
    sources with no per-item poll state, where the tick IS the fetch and a dropped tick loses
    that window entirely. One full cadence by default: start late, never skip.

    Niche has since moved to the registry-backed shape too (its SQLite listing queue holds
    `next_poll_at`), so a dropped tick there is now equally harmless -- but the grace is
    harmless in turn, and the rule stays uniform for the sources that still need it.
    """
    cycles = float(getattr(Config, "SOURCE_MISFIRE_GRACE_CYCLES", 1.0))
    return max(1, int(spec.tick_minutes * 60 * cycles))


def _breaker_kwargs() -> dict:
    return {"fail_threshold": getattr(Config, "CIRCUIT_FAIL_THRESHOLD", 3),
            "cooldown_minutes": getattr(Config, "CIRCUIT_COOLDOWN_MINUTES", 60)}


def run_source(spec: SourceSpec, db=None) -> Optional[dict]:
    """Fetch from one adapter and run its RawJobs through the pipeline. Fully isolated:
    any exception is caught, logged (canonical `source_run_complete`/`source_run_failed`),
    recorded to source_health, and returns None. A circuit breaker skips a source that has
    failed repeatedly, and alerts the admin the run it trips."""
    db = db or Database()
    with run_context(f"src_{spec.name}"):
        # circuit breaker: skip a source that's in cooldown -- don't waste the fetch.
        if db.is_source_in_cooldown(spec.name):
            logger.warning("Source skipped: circuit breaker open", extra={
                "event": "source_skipped_cooldown", "service": "Orchestrator", "source": spec.name})
            return None

        t0 = time.perf_counter()
        try:
            adapter = spec.factory(spec.batch)
            raws = adapter.fetch()
            fetch_ms = int((time.perf_counter() - t0) * 1000)
            per_platform = dict(Counter(getattr(r, "source", "?") for r in raws))

            t1 = time.perf_counter()
            stats = pipeline.ingest(
                raws,
                source_scoped=getattr(adapter, "source_scoped", False),
                extra_is_prose=getattr(adapter, "extra_is_prose", False),
                needs_enrichment=getattr(adapter, "needs_enrichment", False),
                deliverable=spec.deliver,
                db=db,
            )
            pipeline_ms = int((time.perf_counter() - t1) * 1000)

            # Post-ingest commit hook. A queue-backed adapter (niche) holds its "I have
            # processed this URL" and "this target is done" writes until the pipeline has
            # actually accepted the batch -- otherwise a failed ingest would leave those jobs
            # marked seen forever without having been written anywhere. Adapters that keep no
            # durable state simply don't define it.
            commit = getattr(adapter, "commit", None)
            if callable(commit):
                commit(stats)

            db.record_source_health(spec.name, ok=True, counts=stats, **_breaker_kwargs())
            metrics.record_ingest(spec.name, stats)
            # An adapter that gates (ATS/Workday) counts what it READ itself, because by the
            # time we get here the rejected rows are gone. One that does not gate passes every
            # row through, so its fetch counts ARE its read counts. Doing this centrally means
            # a new India-native adapter joins the supply funnel with no extra wiring -- and
            # without it "postings read" would be an ATS-only number sitting underneath a
            # "written" number that counted every source.
            if not getattr(adapter, "applies_gate", False):
                metrics.record_ungated_seen(spec.name, stats.get("per_platform"))
            metrics.record_source_run(spec.name, ok=True, duration_seconds=time.perf_counter() - t0)

            fetched = stats.get("fetched", 0) or 0
            logger.info("Source run complete", extra={
                "event": "source_run_complete", "service": "Orchestrator", "source": spec.name,
                "outcome": "ok" if fetched else "empty",
                "fetched": fetched, "per_platform": per_platform,
                "candidates": stats.get("candidates"), "unique": stats.get("unique"),
                "duplicates": stats.get("deduped"), "reposts": stats.get("reposts"),
                "written": stats.get("written"), "dropped": stats.get("dropped"),
                "per_category": stats.get("per_category"), "per_experience": stats.get("per_experience"),
                "deliverable": spec.deliver, "fetch_ms": fetch_ms, "pipeline_ms": pipeline_ms,
            })
            if not fetched:
                # visible signal for the Grafana "0-for-N-runs" alert (not a breaker trip).
                logger.warning("Source returned zero jobs", extra={
                    "event": "source_zero_fetch", "service": "Orchestrator", "source": spec.name})
            return stats

        except Exception as e:
            fetch_ms = int((time.perf_counter() - t0) * 1000)
            metrics.record_source_run(spec.name, ok=False, duration_seconds=time.perf_counter() - t0)
            metrics.errors_total.labels("Orchestrator", type(e).__name__).inc()
            res = {}
            try:
                res = db.record_source_health(spec.name, ok=False, error=str(e)[:300], **_breaker_kwargs())
            except Exception:
                logger.exception("record_source_health failed", extra={"source": spec.name})
            logger.exception("Source run failed", extra={
                "event": "source_run_failed", "service": "Orchestrator", "source": spec.name,
                "outcome": "error", "error_type": type(e).__name__, "error": str(e)[:200],
                "consecutive_failures": res.get("consecutive_failures"), "fetch_ms": fetch_ms})
            if res.get("tripped"):
                try_admin_alert(lambda c: c.send_source_down_alert(
                    spec.name, res.get("consecutive_failures"), res.get("disabled_until"), str(e)[:300]))
            return None


def run_all(db=None) -> Dict[str, Optional[dict]]:
    """Run every enabled source once (each isolated). Returns {name: stats|None}."""
    db = db or Database()
    return {spec.name: run_source(spec, db=db) for spec in enabled_sources()}
