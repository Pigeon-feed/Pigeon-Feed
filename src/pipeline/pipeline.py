"""Ingest pipeline — the single writer of the `jobs` collection.

Consumes [RawJob] from any adapter and runs the uniform gauntlet:
  normalize -> classify -> ghost (hard_reject + tier) -> build JobSchema
  (status/delivered/expireAt) -> dedup vs DB -> bulk write.
Returns stats. Delivery is a SEPARATE worker (Stage G) that polls the DB — the
pipeline NEVER pushes to the bot.

The India filter is NOT here: global adapters (ATS/Workday) apply it themselves;
India-native sources must not be filtered (their "Remote" == India-remote).

Shared classifier/ghost/dedup functions are imported from their current src.sources
homes; they physically move into this package at the Stage J cutover (when the old
ingesters are deleted).
"""
import re
import hashlib
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

from src.config import logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.pipeline.categorize import classify_category, guess_experience, _is_blocked
from src.pipeline.ghost import hard_reject, ghost_tier, dedup_key, dedup_against_db


_INTERN_RE = re.compile(r"\bintern(ship)?\b", re.I)   # word-bounded: not "internal"/"international"


def _job_id(url: str) -> str:
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _summary(category: str, company: str) -> str:
    return f"{category.title()} role at {company}." if company else f"{category.title()} role."


def to_schema(raw, category: str, tier: str, *, status: str, expire_at: datetime,
              now: datetime, delivered: bool = False) -> JobSchema:
    """Build a JobSchema from a RawJob + the pipeline's classify/ghost verdicts."""
    title = raw.title.strip()
    return JobSchema(
        _id=_job_id(raw.url),
        title=title[:200],
        company=(raw.company or "")[:120],
        location=(raw.location or "India")[:120],
        job_type=("Internship" if _INTERN_RE.search(title) else (raw.job_type or "Full-time")),
        job_url=raw.url,
        source_url=raw.source_tag or raw.source,
        source=raw.source,
        category=category,
        published_time=raw.published,
        experience_required=(raw.experience or guess_experience(title)),
        job_summary=_summary(category, raw.company),
        status=status,
        updated_at=now,
        delivered=delivered,
        expireAt=expire_at,
        dedup_key=dedup_key(title, raw.company),
        ghost_tier=tier,
    )


def ingest(raws: List, *, source_scoped: bool, needs_enrichment: bool = False,
           deliverable: bool = True, db=None, now: Optional[datetime] = None,
           retention_days: int = 14) -> Dict:
    """Run RawJobs through classify -> ghost -> build -> dedup -> write. Returns stats.

    status is 'pending' when needs_enrichment (RSS -> enrichment worker) else 'processed'.
    When `deliverable` is False the job is written with delivered=True so the delivery
    worker skips it (the source is ingested-but-not-delivered).
    """
    db = db or Database()
    now = now or datetime.now(timezone.utc)
    status = "pending" if needs_enrichment else "processed"
    expire_at = now + timedelta(days=retention_days)
    # delivered=True means "no delivery pending" -> the delivery worker skips it
    delivered_flag = not deliverable

    schemas, seen = [], set()
    dropped = {"nontech": 0, "scam": 0, "ghost": 0}

    for r in raws:
        url = (getattr(r, "url", "") or "").strip()
        title = (getattr(r, "title", "") or "").strip()
        if not url or not title or url in seen:
            continue
        category = classify_category(title, extra=r.extra, source_scoped=source_scoped)
        if not category:
            dropped["nontech"] += 1
            continue
        if hard_reject(f"{title} {r.extra} {r.company}"):
            dropped["scam"] += 1
            continue
        tier, _score, _reasons = ghost_tier(title, r.published, now, description=r.extra,
                                            is_staffing=_is_blocked(r.company))
        if tier == "likely_ghost":
            dropped["ghost"] += 1
            continue
        seen.add(url)
        schemas.append(to_schema(r, category, tier, status=status, expire_at=expire_at,
                                 now=now, delivered=delivered_flag))

    candidates = len(schemas)
    survivors = dedup_against_db(schemas, db.jobs)
    deduped = candidates - len(survivors)
    written = db.add_jobs(survivors)

    stats = {
        "fetched": len(raws),
        "candidates": candidates,
        "deduped": deduped,
        "written": written,
        "dropped": dropped,
    }
    logger.info("Pipeline ingest complete", extra={
        "service": "Pipeline", "event_category": "job_lifecycle",
        "fetched": len(raws), "candidates": candidates, "deduped": deduped, "written": written,
        "dropped_nontech": dropped["nontech"], "dropped_scam": dropped["scam"],
        "dropped_ghost": dropped["ghost"], "status": status,
    })
    return stats
