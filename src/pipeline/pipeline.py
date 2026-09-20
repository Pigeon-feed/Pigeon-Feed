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
from src.pipeline.categorize import _is_blocked
from src.pipeline.ghost import hard_reject, dedup_key
from src.pipeline.quality import quality_tier as compute_quality_tier
from src.pipeline.role_evidence import extract_role_evidence
from src.pipeline.normalize import (normalize_location, normalize_experience,
                                    experience_band, normalize_job_type,
                                    canonical_job_types)


def _job_id(url: str) -> str:
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def to_schema(raw, *, status: str, expire_at: datetime,
              now: datetime, delivered: bool = False, quality: str = "likely_real") -> JobSchema:
    """Build a JobSchema from a RawJob + the pipeline's quality verdict."""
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
    raw_job_type = raw.job_type
    inferred_from_title = bool(title and canonical_job_types(None, title) == ["internship"])
    has_reported_type = isinstance(raw_job_type, str) and bool(raw_job_type.strip()) \
        and not raw_job_type.strip().isdigit()
    role_evidence = extract_role_evidence(
        getattr(raw, "role_evidence_raw", ""),
        source=getattr(raw, "role_evidence_source", None) or getattr(raw, "source", None),
        kind=getattr(raw, "role_evidence_kind", "description"),
        pending=bool(getattr(raw, "role_evidence_pending", False)),
    )
    return JobSchema(
        _id=_job_id(raw.url),
        title=title[:200],
        raw_title=(getattr(raw, "raw_title", None) or raw.title)[:300],
        company=(raw.company or "")[:120],
        location=loc[:120],
        raw_location=(getattr(raw, "raw_location", None) or raw.location or "")[:200] or None,
        location_source=getattr(raw, "location_source", None) or "source",
        job_type=normalize_job_type(raw.job_type, title),
        job_types=canonical_job_types(raw.job_type, title),
        job_type_raw=(str(raw_job_type)[:120] if raw_job_type is not None else None),
        job_type_source=("title" if inferred_from_title else
                         "source" if has_reported_type else None),
        job_type_confidence=("inferred" if inferred_from_title else
                             "reported" if has_reported_type else "unknown"),
        job_url=raw.url,
        source_url=raw.source_tag or raw.source,
        source=raw.source,
        published_time=raw.published,
        experience_required=exp_norm,
        experience_source=exp_source,
        # Owed when the source says a description is still outstanding AND what we have is not
        # grounded in one. It used to require `not exp_norm`, so a row whose experience was
        # INFERRED FROM ITS TITLE counted as settled and the repair sweep never revisited it --
        # which is exactly the population the audit found to be wrong. A title guess is now a
        # placeholder, not an answer.
        detail_status=("pending" if getattr(raw, "detail_pending", False)
                       and exp_source in (None, "title") else None),
        role_evidence_text=role_evidence.text,
        role_evidence_status=role_evidence.status,
        role_evidence_route=role_evidence.extraction_route,
        role_evidence_hash=role_evidence.content_hash,
        role_evidence_version=role_evidence.version,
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
        retrieval_target_id=getattr(raw, "retrieval_target_id", None),
        retrieval_query=getattr(raw, "retrieval_query", None),
        retrieval_query_kind=getattr(raw, "retrieval_query_kind", None),
        retrieval_vocabulary_version=getattr(raw, "retrieval_vocabulary_version", None),
        retrieval_role_id=getattr(raw, "retrieval_role_id", None),
        first_seen=now,
    )


def ingest(raws: List, *, needs_enrichment: bool = False,
           deliverable: bool = True, db=None, now: Optional[datetime] = None,
           # ONE definition of retention. This used to be a literal 10 here while
           # `schemas._RETENTION_DAYS` held its own 10, and the two are read by different
           # things: this one WRITES `expireAt` on every job, while the schema constant is what
           # the capacity projection in main.py multiplies by. Editing either alone left the
           # other stale, and nothing would have caught it -- the alert would simply have been
           # wrong about when Atlas fills up. The orchestrator never passes this argument, so
           # the default IS the production value.
           retention_days: int = _RETENTION_DAYS) -> Dict:
    """Run RawJobs through scam -> build -> ledger-dedup -> write. Returns stats.

    THERE IS NO CLASSIFY STAGE ANY MORE (2026-09-04). It dropped every job it could not file
    into one of eight tech buckets -- 41% of everything reaching it, ~2,954 jobs a day, and they
    were real: sales, HR, finance, civil and mechanical engineering. The bot targets on the
    user's ideal-role vector now, so a coarse eight-bucket filter upstream of a 384-dimensional
    one was the blunt instrument overruling the sharp one. `is_india` and the scam check are
    untouched -- this removed the CATEGORY gate, not the quality gates.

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
    dropped = {"scam": 0, "malformed": 0, "blank": 0, "dupe_url": 0}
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
            if hard_reject(f"{title} {r.extra} {r.company}"):
                dropped["scam"] += 1
                continue
            # scam is the ONLY hard drop now (ghost heuristics retired). quality_tier is a
            # source-trust label; repost/age-laundering is the gap-aware ledger (dedup_and_ledger).
            q_tier = compute_quality_tier(getattr(r, "source", ""))
            schema = to_schema(r, status=status, expire_at=expire_at,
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
        # Read the ledger now, but advance it only AFTER add_jobs returns. Advancing first makes
        # a transient Mongo write failure permanently suppress its own retry as a repost.
        try:
            survivors, reposts = db.dedup_and_ledger(schemas, now=now, record=False)
        except TypeError:
            # Narrow compatibility for small test fakes implementing the older two-argument API.
            survivors, reposts = db.dedup_and_ledger(schemas, now=now)
    deduped = candidates - len(survivors)

    # `per_platform_written` is filled in by add_jobs with rows ACTUALLY INSERTED, not
    # survivors. A survivor whose _id already exists is a `$setOnInsert` no-op, so the two
    # differ -- measured 278 vs 216 on one real run, i.e. the Grafana "written" panel was 29%
    # high. add_jobs tolerates a DB that does not support the kwarg (the test fakes).
    per_platform_written = {}
    inserted_ids = set()
    with metrics.pipeline_stage_seconds.labels("write").time():
        try:
            written = db.add_jobs(
                survivors, per_platform=per_platform_written, inserted_ids=inserted_ids
            )
        except TypeError:
            try:
                written = db.add_jobs(survivors, per_platform=per_platform_written)
            except TypeError:
                written = db.add_jobs(survivors)
            # Test/compatibility databases exposing the old API cannot identify individual
            # inserts. Only treat all survivors as inserted when their reported count agrees.
            if written == len(survivors):
                inserted_ids = {str(s.id) for s in survivors}
    record_seen = getattr(db, "record_seen_jobs", None)
    if callable(record_seen):
        # Record every candidate observed in this committed ingest, including rows rejected as
        # recent reposts. Stale/unknown-date rows update observation only; see Database.
        record_seen(schemas, now=now)

    # per-experience breakdown of what we actually wrote (survivors)
    per_experience = {}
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
            if (verdict == "fresh" and deliverable and str(s.id) in inserted_ids
                    and getattr(s, "detail_status", None) != "pending"):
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
        "per_experience": per_experience,
        "per_platform": per_platform,
        "per_platform_written": per_platform_written,
        "deliverability": deliverability,
        # Rows handed to the delivery pusher: fresh, and from a source allowed to deliver.
        # Distinct from `written`, which includes ingest-only sources and rows already too old.
        "pushed": len(pushable),
    }
    logger.info("Pipeline ingest complete", extra={
        "event": "pipeline_ingest_complete", "service": "Pipeline",
        "fetched": len(raws), "candidates": candidates, "unique": len(survivors),
        "deduped": deduped, "written": written, "reposts": reposts,
        "dropped_scam": dropped["scam"],
        "dropped_malformed": dropped["malformed"], "dropped_blank": dropped["blank"],
        "dropped_dupe_url": dropped["dupe_url"],
        # fetched MINUS everything accounted for. Should always be 0; a non-zero value means a
        # row left the funnel through a path with no counter.
        "unaccounted": len(raws) - candidates - sum(dropped.values()),
        "per_experience": per_experience, "status": status,
        "pushed": len(pushable),

    })

    # Hand the fresh, deliverable rows straight to the pusher. THIS is what removes the
    # 15-minute wait: they are written and inside the window, so nothing about them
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
