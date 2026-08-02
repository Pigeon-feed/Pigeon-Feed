"""Niche India sources adapter — Unstop / Cutshort / Internshala (HTTP fetchers).
Each fetcher tags its own `src`; date parsing (ISO, Unstop's GMT-offset stamp, or
'posted X ago') is reused via `_pub`."""
import time
from typing import List, Optional

from src import metrics
from src.config import logger
from src.adapters.base import RawJob


class NicheAdapter:
    name = "niche"
    needs_enrichment = False
    # NOT source-scoped. Each job now carries its platform's own skill / work-function text in
    # RawJob.extra, so `classify_category` can judge it on real signal. The previous blanket
    # `source_scoped = True` asserted the whole batch was already tech-filtered, which is simply
    # untrue for Unstop -- its API has no category filter (category=, specialization= and course=
    # are all ignored) and the fetcher applies none -- so every title NON_TECH_RE happened to miss
    # was kept and relabelled "software engineering and development". Measured on a live run that
    # was 30% of intake: telecalling, telesales, personal-assistant and patent-filing roles.
    # With `extra` populated the classifier keeps the real tech (VLSI, robotics, data-governance)
    # and drops the rest on its own merits. Internshala's slugs and Cutshort's skill pages are
    # genuinely tech-scoped, so they lose almost nothing (100 -> 97 on a 100-job sample).
    source_scoped = False

    def __init__(self, sources: Optional[list] = None, fresh: bool = True):
        self.sources = sources or ["unstop", "cutshort", "internshala"]
        self.fresh = fresh

    def _depth(self, src: str) -> dict:
        """Per-source depth. `fresh` no longer means "read only the first few pages": none of
        the three listings is recency-ordered, so a shallow read cannot see a new posting at all
        (it is invisible, not merely late). Depth is bounded by the NICHE_*_MAX_PAGES rails in
        config; `fresh` only trims Cutshort's detail-date budget, which is the one genuinely
        expensive part of the run."""
        if src == "cutshort" and not self.fresh:
            return {"detail_budget": 0}   # deep backfill: skip the per-job date pass
        return {}

    def fetch(self) -> List[RawJob]:
        from src.sources.niche import FETCHERS, SRC_DOMAIN, SourceUnreachable, _session, _pub

        session = _session()
        out, seen = [], set()
        outcomes = {}

        for src in self.sources:
            t0 = time.perf_counter()
            try:
                rows = FETCHERS[src](session, **self._depth(src))
            except SourceUnreachable:
                # The source answered nothing at all. Distinguished from "answered, had no rows"
                # so a real outage cannot hide behind a quiet day -- the same empty-vs-unreachable
                # split the ATS/Workday fetchers make.
                outcomes[src] = "unreachable"
                metrics.source_runs.labels(f"niche:{src}", "unreachable").inc()
                logger.warning("Niche source unreachable", extra={
                    "event": "niche_source_failed", "service": "Niche", "source": src,
                    "outcome": "unreachable"})
                continue
            except Exception as e:
                outcomes[src] = "error"
                metrics.source_runs.labels(f"niche:{src}", "error").inc()
                logger.exception("Niche source failed", extra={
                    "event": "niche_source_failed", "service": "Niche", "source": src,
                    "outcome": "error", "error_type": type(e).__name__, "error": str(e)[:200]})
                continue

            kept = dated = 0
            for r in rows:
                if not isinstance(r, dict):
                    continue
                url = (r.get("url") or "").strip()
                title = (r.get("title") or "").strip()
                if not url or not title or url in seen:
                    continue
                seen.add(url)
                tag = r.get("src", src)
                published = _pub(r.get("published"))
                if published is not None:
                    dated += 1
                kept += 1
                out.append(RawJob(
                    title=title,
                    url=url,
                    company=(r.get("company") or "").strip(),
                    location=r.get("location") or "India",
                    # A fetcher may KNOW the employment type from context the title doesn't carry
                    # -- everything under Internshala's /internships/ tree is an internship even
                    # when the title reads "Android App Development". Otherwise default to
                    # Full-time and let the pipeline's word-bounded title check decide.
                    job_type=r.get("job_type") or "Full-time",
                    published=published,
                    experience=r.get("exp"),
                    source=SRC_DOMAIN.get(tag, tag),
                    source_tag=f"niche:{tag}",
                    extra=(r.get("extra") or "")[:400],
                ))

            outcomes[src] = "ok"
            metrics.source_runs.labels(f"niche:{src}", "ok").inc()
            logger.info("Niche source complete", extra={
                "event": "niche_source_complete", "service": "Niche", "source": src,
                "outcome": "ok" if kept else "empty", "fetched": len(rows), "kept": kept,
                "dated": dated, "undated": kept - dated,
                "fetch_ms": int((time.perf_counter() - t0) * 1000)})

        # A partial outage still returns what the healthy sources produced -- but a TOTAL one must
        # surface as a run failure, or `run_source` records ok=True, the circuit breaker never
        # counts it, and the zero-fetch alert is the only (much later) signal.
        if self.sources and not any(v == "ok" for v in outcomes.values()):
            raise RuntimeError(f"all niche sources failed: {outcomes}")
        return out
