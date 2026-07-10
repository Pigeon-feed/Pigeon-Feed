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
from src.pipeline.categorize import classify_category, _is_blocked
from src.pipeline.ghost import hard_reject, ghost_tier, dedup_key, dedup_against_db
from src.pipeline.quality import quality_tier as compute_quality_tier
from src.pipeline.normalize import normalize_location, normalize_experience, experience_band


_INTERN_RE = re.compile(r"\bintern(ship)?\b", re.I)   # word-bounded: not "internal"/"international"


def _job_id(url: str) -> str:
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _summary(category: str, company: str) -> str:
    return f"{category.title()} role at {company}." if company else f"{category.title()} role."


def to_schema(raw, category: str, tier: str, *, status: str, expire_at: datetime,
              now: datetime, delivered: bool = False, quality: str = "likely_real") -> JobSchema:
    """Build a JobSchema from a RawJob + the pipeline's classify/ghost/quality verdicts."""
    title = raw.title.strip()
    return JobSchema(
        _id=_job_id(raw.url),
        title=title[:200],
        company=(raw.company or "")[:120],
        location=normalize_location(raw.location)[:120],
        job_type=("Internship" if _INTERN_RE.search(title) else (raw.job_type or "Full-time")),
        job_url=raw.url,
        source_url=raw.source_tag or raw.source,
        source=raw.source,
        category=category,
        published_time=raw.published,
        experience_required=normalize_experience(raw.experience, title),
        job_summary=_summary(category, raw.company),
        status=status,
        updated_at=now,
        delivered=delivered,
        expireAt=expire_at,
        dedup_key=dedup_key(title, raw.company),
        ghost_tier=tier,
        quality_tier=quality,
        first_seen=now,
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
        q_tier, _q_reasons = compute_quality_tier(getattr(r, "source", ""), tier)
        seen.add(url)
        schemas.append(to_schema(r, category, tier, status=status, expire_at=expire_at,
                                 now=now, delivered=delivered_flag, quality=q_tier))

    candidates = len(schemas)
    survivors, repost_keys = dedup_against_db(schemas, db.jobs)
    deduped = candidates - len(survivors)
    written = db.add_jobs(survivors)
    # reposts (dedup_key already in DB) bump repost_count on the existing docs -> the
    # age-laundering signal that demotes evergreen/pipeline jobs to low_signal.
    reposts = db.record_reposts(repost_keys) if repost_keys else 0

    # per-category / per-experience breakdown of what we actually wrote (survivors)
    per_category, per_experience = {}, {}
    for s in survivors:
        per_category[s.category] = per_category.get(s.category, 0) + 1
        band = experience_band(s.experience_required)
        per_experience[band] = per_experience.get(band, 0) + 1

    stats = {
        "fetched": len(raws),
        "candidates": candidates,
        "unique": candidates,          # survivors of within-batch + classify/ghost, pre-DB-dedup
        "deduped": deduped,
        "written": written,
        "reposts": reposts,
        "dropped": dropped,
        "per_category": per_category,
        "per_experience": per_experience,
    }
    logger.info("Pipeline ingest complete", extra={
        "event": "pipeline_ingest_complete", "service": "Pipeline",
        "fetched": len(raws), "candidates": candidates, "unique": candidates,
        "deduped": deduped, "written": written, "reposts": reposts,
        "dropped_nontech": dropped["nontech"], "dropped_scam": dropped["scam"],
        "dropped_ghost": dropped["ghost"], "per_category": per_category,
        "per_experience": per_experience, "status": status,
    })
    return stats
