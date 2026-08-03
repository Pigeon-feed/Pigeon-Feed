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
from src.adapters.naukri import NaukriAdapter
from src.adapters.workday import WorkdayAdapter
from src.adapters.wellfound import WellfoundAdapter


def _fresh() -> bool:
    return bool(getattr(Config, "FRESH_MODE", True))


@dataclass
class SourceSpec:
    name: str
    factory: Callable[[], object]   # returns a fresh adapter instance
    cadence_h: float                # scheduler interval (hours) at cutover
    enabled_flag: str               # Config attribute that gates this source
    deliver_flag: str               # Config attribute that gates DELIVERY of this source

    @property
    def enabled(self) -> bool:
        return bool(getattr(Config, self.enabled_flag, False))

    @property
    def deliver(self) -> bool:
        return bool(getattr(Config, self.deliver_flag, False))


# The single source registry. All ingestion + delivery gated OFF by default (Config flags).
SOURCES: List[SourceSpec] = [
    SourceSpec("ats", lambda: AtsAdapter(), 0.5, "ATS_INGESTER_ENABLED", "ATS_DELIVER"),  # 30-min tick; next_poll_at gates real per-board cadence
    SourceSpec("jobspy", lambda: JobSpyAdapter(
        hours_old=(getattr(Config, "JOBSPY_HOURS_OLD", 48) if _fresh() else 336),
        results_per_query=(40 if _fresh() else 100)), 1, "JOBSPY_ENABLED", "JOBSPY_DELIVER"),
    # Queue-backed, like ats/workday: the tick is a "who is due?" pump over the SQLite listing
    # queue, NOT a full walk. Minutes rather than hours because a 1h pace queue can only be
    # honoured if the pump runs far more often than the queue it drains.
    SourceSpec("niche", lambda: NicheAdapter(fresh=_fresh()),
               getattr(Config, "NICHE_TICK_MINUTES", 2.0) / 60.0,
               "NICHE_ENABLED", "NICHE_DELIVER"),
    SourceSpec("naukri", lambda: NaukriAdapter(pages=(3 if _fresh() else 8)), 3, "NAUKRI_ENABLED", "NAUKRI_DELIVER"),
    SourceSpec("workday", lambda: WorkdayAdapter(), 0.5, "WORKDAY_ENABLED", "WORKDAY_DELIVER"),  # 30-min tick; backoff polling gates real cadence
    SourceSpec("wellfound", lambda: WellfoundAdapter(), 3, "WELLFOUND_ENABLED", "WELLFOUND_DELIVER"),
]

SOURCES_BY_NAME: Dict[str, SourceSpec] = {s.name: s for s in SOURCES}


def enabled_sources() -> List[SourceSpec]:
    return [s for s in SOURCES if s.enabled]


def misfire_grace_seconds(spec: SourceSpec) -> int:
    """How late a source run may start and still run, instead of being dropped.

    APScheduler's default is ONE SECOND, so any run that can't be dispatched immediately -- the
    blocking pool has 3 workers shared with ats/workday/delivery/embed -- is skipped outright.
    That's harmless for the registry-backed sources (their tick is just a "who is due?" pump;
    `next_poll_at` is the durable schedule, so due boards roll to the next tick) but not for the
    sources with no per-item poll state, where the tick IS the fetch and a dropped tick loses
    that window entirely. One full cadence by default: start late, never skip.

    Niche has since moved to the registry-backed shape too (its SQLite listing queue holds
    `next_poll_at`), so a dropped tick there is now equally harmless -- but the grace is
    harmless in turn, and the rule stays uniform for the sources that still need it.
    """
    cycles = float(getattr(Config, "SOURCE_MISFIRE_GRACE_CYCLES", 1.0))
    return max(1, int(spec.cadence_h * 3600 * cycles))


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
            adapter = spec.factory()
            raws = adapter.fetch()
            fetch_ms = int((time.perf_counter() - t0) * 1000)
            per_platform = dict(Counter(getattr(r, "source", "?") for r in raws))

            t1 = time.perf_counter()
            stats = pipeline.ingest(
                raws,
                source_scoped=getattr(adapter, "source_scoped", False),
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
