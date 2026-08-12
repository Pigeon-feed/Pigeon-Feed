"""Ingest pipeline — the single writer of the `jobs` collection.

Consumes [RawJob] from any adapter and runs the uniform gauntlet:
  normalize -> classify -> scam-reject -> quality-tier (source-trust) -> build JobSchema
  (status/delivered/expireAt) -> gap-aware ledger dedup -> bulk write.
Returns stats. Delivery is a SEPARATE worker that polls the DB — the pipeline NEVER
pushes to the bot.

The India filter is NOT here: global adapters (ATS/Workday) apply it themselves;
India-native sources must not be filtered (their "Remote" == India-remote).

Scam (hard_reject) is the ONLY hard drop; ghost heuristics were retired (framework §9.5) and
repost/age-laundering is now the gap-aware seen_jobs ledger (db.dedup_and_ledger).
"""
import hashlib
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

from src import metrics
from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.pipeline.categorize import classify_category, _is_blocked
from src.pipeline.embed import embed_schemas_inline
from src.pipeline.ghost import hard_reject, dedup_key
from src.pipeline.quality import quality_tier as compute_quality_tier
from src.pipeline.normalize import (normalize_location, normalize_experience,
                                    experience_band, normalize_job_type,
                                    canonical_job_types)


def _job_id(url: str) -> str:
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _summary(category: str, company: str) -> str:
    return f"{category.title()} role at {company}." if company else f"{category.title()} role."


def to_schema(raw, category: str, *, status: str, expire_at: datetime,
              now: datetime, delivered: bool = False, quality: str = "likely_real") -> JobSchema:
    """Build a JobSchema from a RawJob + the pipeline's classify/quality verdicts."""
    title = raw.title.strip()
    loc = normalize_location(raw.location)
    return JobSchema(
        _id=_job_id(raw.url),
        title=title[:200],
        company=(raw.company or "")[:120],
        location=loc[:120],
        job_type=normalize_job_type(raw.job_type, title),
        job_types=canonical_job_types(raw.job_type, title),
        job_url=raw.url,
        source_url=raw.source_tag or raw.source,
        source=raw.source,
        category=category,
        published_time=raw.published,
        experience_required=normalize_experience(raw.experience, title),
        # Only 'owed' when the source says so AND the title could not place it either.
        detail_status=("pending" if getattr(raw, "detail_pending", False)
                       and not normalize_experience(raw.experience, title) else None),
        job_summary=_summary(category, raw.company),
        status=status,
        updated_at=now,
        delivered=delivered,
        expireAt=expire_at,
        dedup_key=dedup_key(title, raw.company, loc),
        quality_tier=quality,
        staffing_shell=_is_blocked(raw.company),
        first_seen=now,
    )


def ingest(raws: List, *, source_scoped: bool, needs_enrichment: bool = False,
           deliverable: bool = True, db=None, now: Optional[datetime] = None,
           retention_days: int = 10, extra_is_prose: bool = False) -> Dict:
    """Run RawJobs through classify -> scam -> build -> ledger-dedup -> write. Returns stats.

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
    dropped = {"nontech": 0, "scam": 0, "malformed": 0}
    malformed_logged = 0

    _t_classify = time.perf_counter()
    for r in raws:
        try:
            url = (getattr(r, "url", "") or "").strip()
            title = (getattr(r, "title", "") or "").strip()
            if not url or not title or url in seen:
                continue
            category = classify_category(title, extra=r.extra, source_scoped=source_scoped,
                                         extra_is_prose=extra_is_prose)
            if not category:
                dropped["nontech"] += 1
                continue
            if hard_reject(f"{title} {r.extra} {r.company}"):
                dropped["scam"] += 1
                continue
            # scam is the ONLY hard drop now (ghost heuristics retired). quality_tier is a
            # source-trust label; repost/age-laundering is the gap-aware ledger (dedup_and_ledger).
            q_tier = compute_quality_tier(getattr(r, "source", ""))
            schema = to_schema(r, category, status=status, expire_at=expire_at,
                               now=now, delivered=delivered_flag, quality=q_tier)
        except Exception as e:
            # A single malformed job (e.g. a source returning a non-string field like Keka's
            # numeric jobType) must NEVER abort the whole batch -- one bad record used to kill
            # an entire source run and eventually trip its circuit breaker. Skip it, count it,
            # and NAME it (url + source) so the offending board is findable in the logs.
            dropped["malformed"] += 1
            metrics.errors_total.labels("Pipeline", "malformed_job").inc()
            if malformed_logged < 5:
                logger.warning("Skipped malformed job", extra={
                    "event": "job_malformed", "service": "Pipeline",
                    "url": str(getattr(r, "url", "?"))[:200], "source": str(getattr(r, "source", "?")),
                    "error_type": type(e).__name__, "error": str(e)[:200]})
                malformed_logged += 1
            continue
        seen.add(url)
        schemas.append(schema)

    metrics.pipeline_stage_seconds.labels("classify").observe(time.perf_counter() - _t_classify)

    candidates = len(schemas)
    # gap-aware ledger dedup: collapse within-batch (prefer ATS), drop a key seen RECENTLY
    # (a continuous repost), keep a key unseen or last seen long ago (new / new-cycle fresh).
    with metrics.pipeline_stage_seconds.labels("dedup").time():
        survivors, reposts = db.dedup_and_ledger(schemas, now=now)
    deduped = candidates - len(survivors)

    # Embed BEFORE the write, so a row reaches Mongo already carrying its vector.
    #
    # This used to be a 3-minute sweep running after the write. Nothing ordered that sweep before
    # delivery, so a job could be pushed to the bot with no vector and be scored with the semantic
    # signal -- 40% of the match score -- silently absent. Doing it here makes the ordering
    # structural rather than a race, and it costs ~25 s on the largest burst ever recorded (901
    # rows in one minute) against the 3 minutes it removes.
    #
    # Best-effort by contract: on any failure the rows stay `embedding_status: pending`, are
    # written anyway, and the retry sweep settles them. Losing a vector is recoverable; losing
    # the job is not.
    with metrics.pipeline_stage_seconds.labels("embed").time():
        emb = embed_schemas_inline(survivors)

    with metrics.pipeline_stage_seconds.labels("write").time():
        written = db.add_jobs(survivors)

    # per-category / per-experience breakdown of what we actually wrote (survivors)
    per_category, per_experience = {}, {}
    # Per-VENDOR splits. `RawJob.source` / `JobSchema.source` is the board domain
    # (greenhouse.io, lever.co, ...) -- a bounded ~11-value enum, so it is label-safe.
    per_platform = {}
    for r in raws:
        p = str(getattr(r, "source", "") or "?")
        per_platform[p] = per_platform.get(p, 0) + 1
    per_platform_written = {}
    # Deliverability verdict, decided by the SAME rule the delivery worker applies later
    # (published_time present AND within MAX_DELIVER_AGE_HOURS). Counting it here is the only
    # place we still know which vendor a job came from and how stale it was on arrival.
    #
    # NESTED {platform: {verdict: n}}, never {(platform, verdict): n}. This whole stats dict is
    # persisted verbatim by db.record_source_health(counts=stats), and BSON documents must have
    # STRING keys -- a tuple key raises InvalidDocument, which fails the health write AFTER the
    # jobs are already committed. That looks like "Source run failed" on a run that actually
    # succeeded, and three of them in a row trip the source's circuit breaker.
    max_age_h = getattr(Config, "MAX_DELIVER_AGE_HOURS", 24)
    deliverability = {}
    pushable = []          # rows this run may deliver AND that are still inside the window
    for s in survivors:
        per_category[s.category] = per_category.get(s.category, 0) + 1
        band = experience_band(s.experience_required)
        per_experience[band] = per_experience.get(band, 0) + 1
        p = str(getattr(s, "source", "") or "?")
        per_platform_written[p] = per_platform_written.get(p, 0) + 1
        pt = getattr(s, "published_time", None)
        if pt is None:
            verdict = "no_date"
        else:
            if pt.tzinfo is None:
                pt = pt.replace(tzinfo=timezone.utc)
            age = (now - pt).total_seconds()
            # Observed straight into the histogram rather than accumulated into `stats`: a run
            # can survive thousands of jobs, and that list would be persisted into the
            # source_health document for no reason.
            metrics.job_age_at_write_seconds.labels(p).observe(max(0.0, age))
            verdict = "too_old" if age > max_age_h * 3600 else "fresh"
            if verdict == "fresh" and deliverable:
                # Collected HERE rather than recomputed: this loop already decides freshness by
                # the same rule the delivery sweep applies, and two copies of that rule would
                # eventually disagree about which jobs are sendable.
                pushable.append(s)
        # A not-for-delivery source is never "fresh" in the sense the panel means; keep the
        # verdict honest rather than inflating the deliverable rate with ingest-only sources.
        if not deliverable:
            verdict = "not_delivered_source"
        deliverability.setdefault(p, {})
        deliverability[p][verdict] = deliverability[p].get(verdict, 0) + 1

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
        "per_platform": per_platform,
        "per_platform_written": per_platform_written,
        "deliverability": deliverability,
        "embedded": emb["embedded"],
        "embed_failed": emb["failed"],
        # Rows handed to the delivery pusher: fresh, and from a source allowed to deliver.
        # Distinct from `written`, which includes ingest-only sources and rows already too old.
        "pushed": len(pushable),
    }
    logger.info("Pipeline ingest complete", extra={
        "event": "pipeline_ingest_complete", "service": "Pipeline",
        "fetched": len(raws), "candidates": candidates, "unique": candidates,
        "deduped": deduped, "written": written, "reposts": reposts,
        "dropped_nontech": dropped["nontech"], "dropped_scam": dropped["scam"],
        "dropped_malformed": dropped["malformed"],
        "per_category": per_category,
        "per_experience": per_experience, "status": status,
        "embedded": emb["embedded"], "embed_failed": emb["failed"],
        "pushed": len(pushable),
    })

    # Hand the fresh, deliverable rows straight to the pusher. THIS is what removes the
    # 15-minute wait: they are written, embedded and inside the window, so nothing about them
    # justifies holding them any longer.
    #
    # It does not POST here. `submit` drops the batch on a queue and returns immediately,
    # because a POST is remote and unbounded while this is a blocking-pool worker the next
    # source tick needs back. The pusher thread owns the waiting.
    #
    # Last statement in the function, after the stats log, so that a delivery problem can never
    # affect the ingest that has already succeeded.
    if pushable:
        try:
            from src.delivery import pusher
            dump = getattr(db, "_dump_model", None)
            docs = [dump(s) for s in pushable] if callable(dump) else None
            if docs:
                pusher.submit(docs)
        except Exception:
            logger.exception("Could not hand the batch to the delivery pusher", extra={
                "event": "push_handoff_failed", "service": "Pipeline"})

    return stats
