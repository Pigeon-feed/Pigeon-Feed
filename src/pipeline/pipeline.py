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
from src.pipeline.experience_contract import build_experience_facts
from src.pipeline.normalize import (normalize_experience,
                                    experience_band, normalize_job_type,
                                    canonical_job_types)
from src.pipeline.location_contract import parse_location
from src.pipeline.freshness import evaluate as evaluate_freshness
from src.pipeline.identity import (CLUSTER_VERSION, FINGERPRINT_VERSION,
                                   cluster_identities, derive as derive_identity,
                                   summary_fingerprint)
from src.sources.description_capabilities import evidence_metric_platform


def _job_id(url: str) -> str:
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _prepare(raw, now):
    """Compute the cheap A06/A07/freshness facts exactly once for this observation."""
    cached = getattr(raw, "_pipeline_facts", None)
    if cached:
        return cached
    location = parse_location(
        getattr(raw, "raw_location", None) if getattr(raw, "raw_location", None) is not None
        else getattr(raw, "location", None),
        structured_places=getattr(raw, "structured_places", None),
        work_mode=getattr(raw, "work_mode", None),
        remote_scope=getattr(raw, "remote_scope", None),
        allowed_country_codes=getattr(raw, "allowed_country_codes", None),
        india_context=bool(getattr(raw, "india_context", False)),
        location_source=getattr(raw, "location_source", None),
        detail_text=getattr(raw, "role_evidence_raw", ""),
    )
    freshness = evaluate_freshness(raw, now=now)
    identity = derive_identity(raw)
    location_payload = location.payload()
    freshness_payload = freshness.payload()
    fingerprint = (summary_fingerprint(raw, identity, location_payload, freshness_payload)
                   if identity.source_listing_key else None)
    # Content hashing scans and normalizes the duties text.  Keep it behind the durable bulk
    # novelty gate; unchanged global ATS listings must not spend the single CPU on description
    # work merely because their board was polled again.
    clusters = cluster_identities(raw, identity, location_payload, include_content=False)
    cached = (location, freshness, identity, fingerprint, clusters)
    setattr(raw, "_pipeline_facts", cached)
    return cached


def job_expiry(deliverable_until, *, now: datetime, ceiling: datetime) -> datetime:
    """When Mongo may delete a job document.

    A job can only be delivered until its ``deliverable_until`` (24-48 h after posting). It is
    kept JOB_KEEP_AFTER_DELIVERABLE_HOURS longer (the delivery retry sweep, detail repair and a
    late bot lookup still find it), never beyond ``ceiling`` (the old flat retention). A job
    that can never be delivered (no real date) is kept 1 day. The flat 10 days held ~30,000
    jobs/day x 10 on the 512 MB free Atlas tier; production writes were blocked (2026-09-29).
    """
    if deliverable_until is None:
        return min(ceiling, now + timedelta(days=1))
    if deliverable_until.tzinfo is None:
        deliverable_until = deliverable_until.replace(tzinfo=timezone.utc)
    keep = timedelta(hours=float(getattr(Config, "JOB_KEEP_AFTER_DELIVERABLE_HOURS", 24.0)))
    return min(ceiling, max(now, deliverable_until) + keep)


def to_schema(raw, *, status: str, expire_at: datetime,
              now: datetime, delivered: bool = False, quality: str = "likely_real") -> JobSchema:
    """Build a JobSchema from a RawJob + the pipeline's quality verdict."""
    title = raw.title.strip()
    location_facts, freshness, identity, fingerprint, clusters = _prepare(raw, now)
    loc = location_facts.display
    # Parsed ONCE. It used to be called twice -- for the field and again for the detail_status
    # decision -- which is wasted work on every row and two call sites that could disagree the
    # moment the function stops being pure. It now also feeds the dedup key.
    experience = build_experience_facts(
        jd_text=getattr(raw, "role_evidence_raw", ""),
        source_value=raw.experience,
        source_raw=getattr(raw, "experience_raw", None),
        source_provenance=getattr(raw, "experience_source", None),
        title=title,
    )
    exp_norm = normalize_experience(experience.normalized, title)
    exp_source = experience.provenance
    if exp_norm and exp_source == "unknown" and not str(raw.experience or "").strip():
        exp_source = "title"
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
    evidence_route = ((role_evidence.extraction_route or "").rsplit(":", 1)[-1]
                      if role_evidence.extraction_route else role_evidence.status)
    metrics.role_evidence_outcomes.labels(
        evidence_metric_platform(getattr(raw, "role_evidence_source", None) or raw.source),
        role_evidence.status,
        evidence_route,
    ).inc()
    # The selected row is now known to be new/material.  Only here scan the duties for a
    # content fingerprint and campaign identity.
    clusters = cluster_identities(raw, identity, location_facts.payload())
    return JobSchema(
        _id=_job_id(identity.source_listing_key or raw.url),
        title=title[:200],
        raw_title=(getattr(raw, "raw_title", None) or raw.title)[:300],
        company=(raw.company or "")[:120],
        location=loc[:120],
        raw_location=location_facts.raw_location,
        location_source=location_facts.location_source,
        location_contract_version=location_facts.location_contract_version,
        places=[p for p in location_facts.payload()["places"]],
        work_mode=location_facts.work_mode,
        remote_scope=location_facts.remote_scope,
        allowed_country_codes=list(location_facts.allowed_country_codes),
        location_scope=location_facts.location_scope,
        india_eligibility=location_facts.india_eligibility,
        india_eligibility_reason=location_facts.india_eligibility_reason,
        location_resolution=location_facts.location_resolution,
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
        published_time=freshness.published_time,
        first_published_at=freshness.first_published_at,
        source_activity_at=freshness.source_activity_at,
        source_created_at=freshness.source_created_at,
        source_refreshed_at=freshness.source_refreshed_at,
        source_posted_value=freshness.source_posted_value,
        publication_precision=freshness.publication_precision,
        publication_provenance=freshness.publication_provenance,
        freshness_policy=freshness.freshness_policy,
        freshness_policy_version=freshness.freshness_policy_version,
        freshness_basis=freshness.freshness_basis,
        deliverable_until=freshness.deliverable_until,
        freshness_decision=freshness.decision,
        experience_required=exp_norm,
        experience_source=exp_source,
        experience_checked=bool(getattr(raw, "experience_checked", False)),
        experience_raw=experience.raw,
        experience_min=experience.minimum,
        experience_max=experience.maximum,
        experience_semantic=experience.semantic,
        experience_provenance=exp_source,
        experience_explicit_zero=experience.explicit_zero,
        experience_conflict=experience.conflict,
        experience_maximum_hard=experience.maximum_hard,
        experience_display=experience.display,
        # Owed when the source says a description is still outstanding AND what we have is not
        # grounded in one. It used to require `not exp_norm`, so a row whose experience was
        # INFERRED FROM ITS TITLE counted as settled and the repair sweep never revisited it --
        # which is exactly the population the audit found to be wrong. A title guess is now a
        # placeholder, not an answer.
        detail_status=("pending" if getattr(raw, "detail_pending", False)
                       and exp_source not in {"jd_numeric", "structured_numeric",
                                              "jd", "structured"} else None),
        role_evidence_text=role_evidence.text,
        role_evidence_units=list(role_evidence.units),
        role_evidence_status=role_evidence.status,
        role_evidence_route=role_evidence.extraction_route,
        role_evidence_hash=role_evidence.content_hash,
        role_evidence_version=role_evidence.version,
        role_evidence_unavailable_reason=(
            str(getattr(raw, "role_evidence_unavailable_reason", None))[:96]
            if getattr(raw, "role_evidence_unavailable_reason", None) else None
        ),
        status=status,
        updated_at=now,
        delivered=(delivered or location_facts.india_eligibility != "eligible" or
                   freshness.decision != "fresh" or identity.identity_status != "resolved"),
        expireAt=job_expiry(freshness.deliverable_until, now=now, ceiling=expire_at),
        # Company + title only. `loc` and `exp_norm` are passed for readability and are
        # deliberately ignored by the key -- see the reasoning in ghost.dedup_key: a field one
        # board omits splits the same job into two keys, which is the failure dedup exists to
        # prevent.
        dedup_key=dedup_key(title, raw.company, loc, experience=exp_norm),
        source_listing_id=identity.source_listing_id,
        source_account_id=identity.source_account_id,
        source_listing_key=identity.source_listing_key,
        source_listing_ref=identity.source_listing_ref,
        identity_method=identity.identity_method,
        identity_confidence=identity.identity_confidence,
        identity_status=identity.identity_status,
        identity_contract_version=identity.identity_contract_version,
        canonical_job_url=identity.canonical_job_url,
        canonical_apply_url=identity.canonical_apply_url,
        employer_requisition_id=identity.employer_requisition_id,
        delivery_identity=clusters["delivery_identity"],
        delivery_identity_version=CLUSTER_VERSION,
        content_fingerprint=clusters["content_fingerprint"],
        content_fingerprint_version=clusters["content_fingerprint_version"],
        opening_id=clusters["opening_id"],
        campaign_episode_id=clusters["campaign_episode_id"],
        summary_fingerprint=fingerprint,
        summary_fingerprint_version=FINGERPRINT_VERSION,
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

    schemas, seen, prepared = [], set(), []
    # `blank` and `dupe_url` were added 2026-08-14. Rows failing the guard below were skipped
    # with no counter at all, so `fetched` and `candidates + dropped` did not reconcile and the
    # difference was invisible. Measured on one real niche run: 619 fetched, 357 candidates,
    # 83 counted as dropped -- 179 rows (28.9%) unaccounted for. A source that suddenly starts
    # emitting blank titles looked identical to a source that had gone quiet.
    dropped = {"scam": 0, "malformed": 0, "blank": 0, "dupe_url": 0,
               "non_india": 0, "location_unknown": 0, "no_date": 0, "stale": 0,
               "identity_unresolved": 0, "unchanged": 0}
    malformed_logged = 0

    _t_classify = time.perf_counter()
    # Cheap stubs first. No experience/evidence normalization or JobSchema construction happens
    # until location, time, identity and one bulk novelty read say the row is useful.
    for r in raws:
        try:
            url = (getattr(r, "url", "") or "").strip()
            title = (getattr(r, "title", "") or "").strip()
            if not url or not title:
                dropped["blank"] += 1
                continue
            location_facts, freshness, identity, fingerprint, clusters = _prepare(r, now)
            observation_key = identity.source_listing_key or f"unresolved:{_job_id(url)}"
            if observation_key in seen:
                dropped["dupe_url"] += 1
                continue
            seen.add(observation_key)
            prepared.append((r, location_facts, freshness, identity, fingerprint,
                             clusters, observation_key))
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

    stubs = [{
        "observation_key": observation_key,
        "source": getattr(r, "source", None),
        "source_listing_key": identity.source_listing_key,
        "source_listing_id": identity.source_listing_id,
        "source_account_id": identity.source_account_id,
        "identity_status": identity.identity_status,
        "identity_contract_version": identity.identity_contract_version,
        "india_eligibility": location_facts.india_eligibility,
        "freshness_decision": freshness.decision,
        "summary_fingerprint": fingerprint,
        "summary_fingerprint_version": FINGERPRINT_VERSION,
        "delivery_identity": clusters["delivery_identity"],
        "opening_id": clusters["opening_id"],
        "campaign_episode_id": clusters["campaign_episode_id"],
        "content_fingerprint": clusters["content_fingerprint"],
        "raw_job_type": getattr(r, "job_type", None),
        "work_mode": getattr(r, "work_mode", None),
        "source_posted_value": getattr(r, "source_posted_value", None),
        # Protected review evidence, never metric labels. Terminal unknown/unresolved rows do
        # not enter the deliverable jobs corpus, but their source observation remains auditable.
        "raw_title": str(getattr(r, "title", "") or "")[:300],
        "raw_location": location_facts.raw_location,
        "raw_url": str(getattr(r, "url", "") or "")[:1000],
    } for r, location_facts, freshness, identity, fingerprint, clusters, observation_key in prepared]

    classify_stubs = getattr(db, "classify_listing_stubs", None)
    if callable(classify_stubs):
        try:
            decisions = classify_stubs(stubs, now=now)
        except Exception:
            # Lookup failure is fail-open for recall: useful resolved rows take the slower full
            # path. Terminal truth gates remain terminal and do not become deliverable.
            logger.exception("Source-listing novelty lookup failed", extra={
                "event": "novelty_lookup_failed", "service": "Pipeline"})
            decisions = {}
    else:
        # Compatibility for test doubles and phased migration. The production Database always
        # supplies the bulk classifier.
        decisions = {s["observation_key"]: "new" for s in stubs}

    for r, location_facts, freshness, identity, fingerprint, clusters, observation_key in prepared:
        decision = decisions.get(observation_key)
        if decision is None:
            if identity.identity_status != "resolved":
                decision = "identity_unresolved"
            elif location_facts.india_eligibility == "ineligible":
                decision = "non_india"
            elif location_facts.india_eligibility != "eligible":
                decision = "location_unknown"
            elif freshness.decision == "no_date":
                decision = "no_date"
            elif freshness.decision != "fresh":
                decision = "stale"
            else:
                decision = "lookup_failed"
        if decision in dropped:
            dropped[decision] += 1
            continue
        try:
            if hard_reject(f"{r.title} {r.extra} {r.company}"):
                dropped["scam"] += 1
                continue
            q_tier = compute_quality_tier(getattr(r, "source", ""))
            schema = to_schema(r, status=status, expire_at=expire_at,
                               now=now,
                               delivered=(delivered_flag or decision in {
                                   "confirmed_same_opening", "confirmed_repost_campaign"}),
                               quality=q_tier)
            schema.listing_decision = decision
            schemas.append(schema)
        except Exception as e:
            dropped["malformed"] += 1
            metrics.errors_total.labels("Pipeline", "malformed_job").inc()
            if malformed_logged < 5:
                logger.warning("Skipped malformed job", extra={
                    "event": "job_malformed", "service": "Pipeline", "url": str(r.url)[:200],
                    "source": str(getattr(r, "source", "?")),
                    "error_type": type(e).__name__, "error": str(e)[:200]})
                malformed_logged += 1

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
    accepted_ids = set()
    revised_ids = set()
    new_episode_ids = set()
    with metrics.pipeline_stage_seconds.labels("write").time():
        try:
            written = db.add_jobs(
                survivors, per_platform=per_platform_written, inserted_ids=inserted_ids,
                accepted_ids=accepted_ids, revised_ids=revised_ids,
                new_episode_ids=new_episode_ids,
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
                accepted_ids = set(inserted_ids)
    mark_processed = getattr(db, "mark_source_listings_processed", None)
    if callable(mark_processed):
        processed_ids = accepted_ids | revised_ids
        mark_processed([s for s in survivors if str(s.id) in processed_ids], now=now)
    material_revision_ids = {
        str(s.id) for s in survivors
        if getattr(s, "listing_decision", None) == "material_revision"
    }
    metrics.listing_storage_dispositions.labels("inserted").inc(len(inserted_ids))
    metrics.listing_storage_dispositions.labels("material_revision_stored").inc(
        len(revised_ids))
    metrics.listing_storage_dispositions.labels("material_revision_suppressed").inc(
        len(material_revision_ids))
    metrics.listing_storage_dispositions.labels("revision_missing").inc(
        len(material_revision_ids - revised_ids))
    metrics.listing_storage_dispositions.labels("new_delivery_episode").inc(
        len(new_episode_ids))
    record_seen = getattr(db, "record_seen_jobs", None)
    if callable(record_seen):
        # Advance the cross-source delivery clock only for rows whose durable storage action
        # succeeded. A failed insert/episode must remain retryable, and an exact repeat poll must
        # not keep a campaign alive forever. Cheap observation state already lives in
        # source_listings and was written during classification.
        ledger_ids = accepted_ids | revised_ids
        record_seen([s for s in survivors if str(s.id) in ledger_ids], now=now)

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
        boundary = getattr(s, "deliverable_until", None)
        if pt is None or boundary is None:
            verdict = "no_date"
        else:
            if pt.tzinfo is None:
                pt = pt.replace(tzinfo=timezone.utc)
            if boundary.tzinfo is None:
                boundary = boundary.replace(tzinfo=timezone.utc)
            age = (now - pt).total_seconds()
            # Observed straight into the histogram rather than accumulated into `stats`: a run
            # can survive thousands of jobs, and that list would be persisted into the
            # source_health document for no reason.
            metrics.job_age_at_write_seconds.labels(p).observe(max(0.0, age))
            verdict = "fresh" if pt - timedelta(minutes=5) <= now <= boundary else "too_old"
            if (verdict == "fresh" and deliverable and str(s.id) in accepted_ids
                    and not bool(getattr(s, "delivered", False))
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

    # Defence in depth at the irreversible handoff: permission from add_jobs is necessary but
    # the durable row is authoritative. One bounded read catches contract regressions without
    # returning to per-job database round trips.
    durable_collection = getattr(db, "jobs", None)
    if pushable and durable_collection is not None:
        push_ids = [str(s.id) for s in pushable]
        durable_ids = {
            str(row["_id"]) for row in durable_collection.find(
                {"_id": {"$in": push_ids}}, {"_id": 1})
        }
        missing = [s for s in pushable if str(s.id) not in durable_ids]
        if missing:
            metrics.listing_storage_dispositions.labels(
                "push_without_durable_job").inc(len(missing))
            logger.error("Immediate delivery blocked for non-durable jobs", extra={
                "event": "push_without_durable_job", "service": "Pipeline",
                "count": len(missing), "sample_job_id": str(missing[0].id)})
            pushable = [s for s in pushable if str(s.id) in durable_ids]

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
