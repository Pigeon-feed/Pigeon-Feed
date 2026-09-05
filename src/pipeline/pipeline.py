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
from src.database.schemas import JobSchema, _RETENTION_DAYS
from src.pipeline import precision
from src.pipeline.categorize import classify_category, _is_blocked, take_prose_counters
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
    # Parsed ONCE. It used to be called twice -- for the field and again for the detail_status
    # decision -- which is wasted work on every row and two call sites that could disagree the
    # moment the function stops being pure. It now also feeds the dedup key.
    exp_norm = normalize_experience(raw.experience, title)
    # Where the surviving number came from. The adapter says what IT had; if the adapter had
    # nothing and `normalize_experience` still produced a value, that value can only have come
    # from `guess_experience(title)` -- the weakest evidence there is, and the one the audit
    # showed disagreeing with the real description every single time it could be checked.
    exp_source = getattr(raw, "experience_source", None)
    if exp_norm and not exp_source:
        exp_source = "jd" if (raw.experience or "").strip() else "title"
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
        published_precision=precision.normalize(raw.published_precision)
        if raw.published else None,
        experience_required=exp_norm,
        experience_source=exp_source,
        # Owed when the source says a description is still outstanding AND what we have is not
        # grounded in one. It used to require `not exp_norm`, so a row whose experience was
        # INFERRED FROM ITS TITLE counted as settled and the repair sweep never revisited it --
        # which is exactly the population the audit found to be wrong. A title guess is now a
        # placeholder, not an answer.
        detail_status=("pending" if getattr(raw, "detail_pending", False)
                       and exp_source in (None, "title") else None),
        job_summary=_summary(category, raw.company),
        status=status,
        updated_at=now,
        delivered=delivered,
        expireAt=expire_at,
        # Company + title only. `loc` and `exp_norm` are passed for readability and are
        # deliberately ignored by the key -- see the reasoning in ghost.dedup_key: a field one
        # board omits splits the same job into two keys, which is the failure dedup exists to
        # prevent.
        dedup_key=dedup_key(title, raw.company, loc, experience=exp_norm),
        quality_tier=quality,
        staffing_shell=_is_blocked(raw.company),
        first_seen=now,
    )


def ingest(raws: List, *, source_scoped: bool, needs_enrichment: bool = False,
           deliverable: bool = True, db=None, now: Optional[datetime] = None,
           # ONE definition of retention. This used to be a literal 10 here while
           # `schemas._RETENTION_DAYS` held its own 10, and the two are read by different
           # things: this one WRITES `expireAt` on every job, while the schema constant is what
           # the capacity projection in main.py multiplies by. Editing either alone left the
           # other stale, and nothing would have caught it -- the alert would simply have been
           # wrong about when Atlas fills up. The orchestrator never passes this argument, so
           # the default IS the production value.
           retention_days: int = _RETENTION_DAYS, extra_is_prose: bool = False) -> Dict:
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
    # `blank` and `dupe_url` were added 2026-08-14. Rows failing the guard below were skipped
    # with no counter at all, so `fetched` and `candidates + dropped` did not reconcile and the
    # difference was invisible. Measured on one real niche run: 619 fetched, 357 candidates,
    # 83 counted as dropped -- 179 rows (28.9%) unaccounted for. A source that suddenly starts
    # emitting blank titles looked identical to a source that had gone quiet.
    dropped = {"nontech": 0, "scam": 0, "malformed": 0, "blank": 0, "dupe_url": 0}
    malformed_logged = 0

    _t_classify = time.perf_counter()
    for r in raws:
        try:
            url = (getattr(r, "url", "") or "").strip()
            title = (getattr(r, "title", "") or "").strip()
            if not url or not title:
                dropped["blank"] += 1
                continue
            if url in seen:
                dropped["dupe_url"] += 1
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

    # Shadow numbers for CATEGORY_PROSE_STRICT (off by default). `prose_only_keeps` counts rows
    # whose TITLE said nothing technical, so the ONLY thing that kept them was their job
    # description; `prose_only_no_tech_name` is the subset whose description does not name any
    # technology either -- i.e. exactly what the switch would drop. Reset per run, so these are
    # this run's numbers and they add up across runs.
    prose_only_keeps, prose_only_no_tech_name = take_prose_counters()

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
    # Best-effort by contract: a row whose vector could not be built is marked
    # `embedding_status: "failed"` and written anyway. Losing a vector is recoverable; losing
    # the job is not.
    #
    # NOTE, and this is the whole cost of the design: NOTHING revisits a failed row. The
    # embedding sweep was deleted on 2026-08-10 and no re-embed query replaced it, so a failure
    # here is permanent for that job. (An earlier version of this comment claimed the rows stay
    # `pending` and "the retry sweep settles them" -- neither half was true.) The safety net is
    # the `embedding_backlog` gauge in the capacity check: it counts pending+failed rows and
    # should always read zero. It currently does, on both clusters.
    with metrics.pipeline_stage_seconds.labels("embed").time():
        emb = embed_schemas_inline(survivors)

    # `per_platform_written` is filled in by add_jobs with rows ACTUALLY INSERTED, not
    # survivors. A survivor whose _id already exists is a `$setOnInsert` no-op, so the two
    # differ -- measured 278 vs 216 on one real run, i.e. the Grafana "written" panel was 29%
    # high. add_jobs tolerates a DB that does not support the kwarg (the test fakes).
    per_platform_written = {}
    with metrics.pipeline_stage_seconds.labels("write").time():
        try:
            written = db.add_jobs(survivors, per_platform=per_platform_written)
        except TypeError:
            written = db.add_jobs(survivors)

    # per-category / per-experience breakdown of what we actually wrote (survivors)
    per_category, per_experience = {}, {}
    # Per-VENDOR splits. `RawJob.source` / `JobSchema.source` is the board domain
    # (greenhouse.io, lever.co, ...) -- a bounded ~11-value enum, so it is label-safe.
    per_platform = {}
    for r in raws:
        p = str(getattr(r, "source", "") or "?")
        per_platform[p] = per_platform.get(p, 0) + 1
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
        # This row's vendor. Must be recomputed here: the `per_platform` loop above walks
        # `raws`, and Python leaks its loop variable, so relying on that `p` would silently
        # attribute EVERY survivor to whichever source happened to come last in the fetch.
        p = str(getattr(s, "source", "") or "?")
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
        # `unique` is the count AFTER the ledger collapsed within-batch duplicates and dropped
        # recent reposts. It used to be set to `candidates` -- the same number, with a comment
        # claiming it was "survivors of within-batch", which happens LATER, inside
        # dedup_and_ledger. So `unique + deduped == candidates` was false by construction and
        # the panel showed the pre-dedup number under a post-dedup label.
        "unique": len(survivors),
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
        "prose_only_keeps": prose_only_keeps,
        "prose_only_no_tech_name": prose_only_no_tech_name,
    }
    logger.info("Pipeline ingest complete", extra={
        "event": "pipeline_ingest_complete", "service": "Pipeline",
        "fetched": len(raws), "candidates": candidates, "unique": len(survivors),
        "deduped": deduped, "written": written, "reposts": reposts,
        "dropped_nontech": dropped["nontech"], "dropped_scam": dropped["scam"],
        "dropped_malformed": dropped["malformed"], "dropped_blank": dropped["blank"],
        "dropped_dupe_url": dropped["dupe_url"],
        # fetched MINUS everything accounted for. Should always be 0; a non-zero value means a
        # row left the funnel through a path with no counter.
        "unaccounted": len(raws) - candidates - sum(dropped.values()),
        "per_category": per_category,
        "per_experience": per_experience, "status": status,
        "embedded": emb["embedded"], "embed_failed": emb["failed"],
        "pushed": len(pushable),
        "prose_only_keeps": prose_only_keeps,
        "prose_only_no_tech_name": prose_only_no_tech_name,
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
