"""Orchestrator — runs enabled source adapters through the ingest pipeline.

Holds the SOURCES registry: the single place that declares which adapters exist,
their cadence, and which Config flag enables them (replacing the per-ingester wiring
that was scattered across main.py). Each source runs in ISOLATION -- one adapter
raising can't affect the others -- and per-source health is recorded to source_health.

Delivery is a separate worker (Stage G); the orchestrator only fetches + writes.
"""
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from src.config import Config, logger
from src.database.db import Database
from src.jobs.pipeline import pipeline
from src.jobs.adapters.ats import AtsAdapter
from src.jobs.adapters.jobspy import JobSpyAdapter
from src.jobs.adapters.niche import NicheAdapter
from src.jobs.adapters.naukri import NaukriAdapter
from src.jobs.adapters.workday import WorkdayAdapter
from src.jobs.adapters.wellfound import WellfoundAdapter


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
    SourceSpec("ats", lambda: AtsAdapter(), 3, "ATS_INGESTER_ENABLED", "ATS_DELIVER"),
    SourceSpec("jobspy", lambda: JobSpyAdapter(
        hours_old=(getattr(Config, "JOBSPY_HOURS_OLD", 48) if _fresh() else 336),
        results_per_query=(40 if _fresh() else 100)), 1, "JOBSPY_ENABLED", "JOBSPY_DELIVER"),
    SourceSpec("niche", lambda: NicheAdapter(fresh=_fresh()), 2, "NICHE_ENABLED", "NICHE_DELIVER"),
    SourceSpec("naukri", lambda: NaukriAdapter(pages=(3 if _fresh() else 8)), 3, "NAUKRI_ENABLED", "NAUKRI_DELIVER"),
    SourceSpec("workday", lambda: WorkdayAdapter(), 4, "WORKDAY_ENABLED", "WORKDAY_DELIVER"),
    SourceSpec("wellfound", lambda: WellfoundAdapter(), 3, "WELLFOUND_ENABLED", "WELLFOUND_DELIVER"),
]

SOURCES_BY_NAME: Dict[str, SourceSpec] = {s.name: s for s in SOURCES}


def enabled_sources() -> List[SourceSpec]:
    return [s for s in SOURCES if s.enabled]


def run_source(spec: SourceSpec, db=None) -> Optional[dict]:
    """Fetch from one adapter and run its RawJobs through the pipeline. Fully isolated:
    any exception is caught, logged, recorded to source_health, and returns None."""
    db = db or Database()
    try:
        adapter = spec.factory()
        raws = adapter.fetch()
        stats = pipeline.ingest(
            raws,
            source_scoped=getattr(adapter, "source_scoped", False),
            needs_enrichment=getattr(adapter, "needs_enrichment", False),
            deliverable=spec.deliver,
            db=db,
        )
        db.record_source_health(spec.name, ok=True, counts=stats)
        logger.info("Source run complete", extra={
            "service": "Orchestrator", "source": spec.name, "event_category": "job_lifecycle",
            "fetched": stats.get("fetched"), "candidates": stats.get("candidates"),
            "written": stats.get("written"), "deduped": stats.get("deduped"),
        })
        return stats
    except Exception as e:
        logger.exception("Source run failed", extra={
            "service": "Orchestrator", "source": spec.name,
            "error_type": type(e).__name__, "error": str(e)[:200]})
        try:
            db.record_source_health(spec.name, ok=False, error=str(e)[:300])
        except Exception:
            pass
        return None


def run_all(db=None) -> Dict[str, Optional[dict]]:
    """Run every enabled source once (each isolated). Returns {name: stats|None}."""
    db = db or Database()
    return {spec.name: run_source(spec, db=db) for spec in enabled_sources()}
