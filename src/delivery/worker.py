"""Delivery worker — the SINGLE component that pushes processed jobs to the bot.

Polls {status: processed, delivered: false} that are still FRESH (posted within
MAX_DELIVER_AGE_HOURS), posts each once via BotClient, marks delivered, paced.
Stale/unknown-date jobs are never delivered (the freshness filter excludes them; they
are cleaned by the TTL later). Role semantics run asynchronously on the bot through cached
hosted providers. Gated by DELIVERY_ENABLED (default OFF).
"""
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Optional

from src.config import Config, logger, run_context
from src.database.db import Database
from src import metrics
from src.delivery.bot_client import BotClient, job_payload


# How many candidates to read before interleaving. Reading exactly `max_deliver` would defeat
# the point: if the oldest 200 rows are all one source, there is nothing to interleave with.
# 5x is enough to reach several sources without turning the sweep into a full scan.
_OVERSAMPLE = 5


def _round_robin_by_source(docs, limit: int):
    """Take one job from each source in turn, preserving each source's own oldest-first order."""
    if not docs:
        return []
    by_source = {}
    for d in docs:
        by_source.setdefault(str(d.get("source") or "?"), []).append(d)
    out, sources = [], list(by_source)
    i = 0
    while len(out) < limit and any(by_source.values()):
        bucket = by_source[sources[i % len(sources)]]
        if bucket:
            out.append(bucket.pop(0))
        i += 1
        # every bucket empty -> nothing left to take
        if i > len(sources) * (limit + 1):
            break
    return out[:limit]


def deliver_pending(db=None, client=None, max_deliver: Optional[int] = None,
                    pace_seconds: Optional[float] = None, max_age_hours: Optional[float] = None,
                    now: Optional[datetime] = None) -> Dict:
    """Deliver fresh, processed, undelivered jobs. Returns {delivered, failed}."""
    db = db or Database()
    client = client or BotClient()
    max_deliver = max_deliver if max_deliver is not None else getattr(Config, "DELIVERY_MAX_PER_RUN", 200)
    pace_seconds = pace_seconds if pace_seconds is not None else getattr(Config, "DELIVERY_PACE_SECONDS", 0.2)
    max_age_hours = max_age_hours if max_age_hours is not None else getattr(Config, "MAX_DELIVER_AGE_HOURS", 24)
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)

    # Materialize the batch FIRST: we flip `delivered` inside the loop, and iterating a
    # live cursor over the same field it filters on can skip/re-yield docs; the per-job
    # pace sleep would also risk a server-side cursor timeout on a long run.
    # Oldest-fresh first (sort +1): don't starve jobs that are about to age past cutoff.
    # quality gate: suppress low_signal; $ne is fail-open on docs with no quality_tier. NOTE:
    # the pipeline no longer PRODUCES low_signal/likely_ghost (ghost retired, framework §9.5) — so
    # this gate now only filters LEGACY docs; per-user quality is the bot's source_bar.
    t0 = time.perf_counter()
    # A job still OWED its description is held back briefly. Its experience is unknown, and the
    # bot's scorer reads unknown as MATCH-ALL -- so sending it now means a fresher and a
    # ten-year engineer both receive it, and one of them opens something out of their league.
    # The enrichment sweep runs every few minutes, so the wait is short.
    #
    # It is a GRACE PERIOD, not a gate: past it the job is delivered anyway, unplaced. Being
    # slightly less well targeted beats never being sent, and this source's whole value is being
    # early. `$or` keeps every doc that never owed anything (detail_status missing or null).
    grace = now - timedelta(minutes=float(getattr(Config, "DELIVER_DETAIL_GRACE_MINUTES", 20)))
    deliverable_q = {
        "status": "processed", "delivered": {"$ne": True},
        "delivery_episode_state": {"$ne": "pending"},
        "quality_tier": {"$ne": "low_signal"},
        "$and": [
            {"$or": [
                {"freshness_policy_version": {"$exists": True},
                 "deliverable_until": {"$gte": now},
                 "published_time": {"$lte": now + timedelta(minutes=5)}},
                {"freshness_policy_version": {"$exists": False},
                 "published_time": {"$gte": cutoff}},
            ]},
            {"$or": [
                {"location_contract_version": {"$exists": False}},
                {"location_contract_version": "job-location/v1",
                 "india_eligibility": "eligible"},
            ]},
            {"$or": [
                {"identity_contract_version": {"$exists": False}},
                {"identity_status": "resolved"},
            ]},
            {"$or": [{"detail_status": {"$ne": "pending"}},
                     {"first_seen": {"$lte": grace}},
                     {"first_seen": {"$exists": False}}]},
        ],
    }
    # Oversample, then INTERLEAVE BY SOURCE.
    #
    # Oldest-first alone let a single source own every batch: one real run was 200/200 Naukri,
    # and Internshala (1,289 jobs), Unstop (522) and SmartRecruiters (143) had delivered exactly
    # zero jobs between them. Freshness ordering is still respected WITHIN each source, so a job
    # about to age past the cutoff is still preferred -- what changes is that one source's
    # backlog can no longer starve every other source's fresh rows.
    pool = list(db.jobs.find(deliverable_q).sort("published_time", 1)
                .limit(max_deliver * _OVERSAMPLE))
    docs = _round_robin_by_source(pool, max_deliver)
    # Count the WHOLE deliverable set, not this batch. Setting the gauge to len(docs) made it
    # saturate at max_deliver (200), so the one number that had to be uncapped -- "is the
    # pusher falling behind?" -- could never report a backlog. Best-effort: a count failure
    # must not stop the delivery run.
    try:
        metrics.delivery_queue_depth.set(db.jobs.count_documents(deliverable_q))
    except Exception:
        metrics.delivery_queue_depth.set(len(docs))

    delivered, failed = 0, 0
    for doc in docs:
        try:
            ok = client.post_job_alert(job_payload(doc))
        except Exception:
            # one wedged post must not abort the rest of the batch
            logger.exception("Delivery post raised", extra={
                "event": "delivery_post_failed", "service": "Delivery", "job_id": doc.get("_id")})
            ok = False
        if ok:
            # delivered_at is what makes OUR latency measurable at all. Without it the only
            # timing signal was published_time -> now, which is dominated by board-polling lag
            # and says nothing about how fast the pusher is moving.
            db.jobs.update_one({"_id": doc["_id"]},
                               {"$set": {"delivered": True, "delivered_at": now}})
            delivered += 1
            metrics.jobs_delivered.labels("delivered").inc()
            pt = doc.get("published_time")
            if pt is not None:
                if pt.tzinfo is None:
                    pt = pt.replace(tzinfo=timezone.utc)
                # AGE of the posting at delivery (board-polling lag + our lag). Normally hours.
                metrics.delivery_latency_seconds.observe(max(0.0, (now - pt).total_seconds()))
            fs = doc.get("first_seen")
            if fs is not None:
                if fs.tzinfo is None:
                    fs = fs.replace(tzinfo=timezone.utc)
                # The part WE control: row landed in Mongo -> bot accepted it. Normally minutes.
                metrics.pipeline_latency_seconds.observe(max(0.0, (now - fs).total_seconds()))
        else:
            failed += 1
            metrics.jobs_delivered.labels("failed").inc()
            metrics.errors_total.labels("Delivery", "post_failed").inc()
        if pace_seconds:
            time.sleep(pace_seconds)

    oldest_age_min = None
    if docs and docs[0].get("published_time"):
        pt = docs[0]["published_time"]
        if pt.tzinfo is None:
            pt = pt.replace(tzinfo=timezone.utc)
        oldest_age_min = int((now - pt).total_seconds() / 60)

    stats = {"considered": len(docs), "delivered": delivered, "failed": failed}
    logger.info("Delivery run complete", extra={
        "event": "delivery_run_complete", "service": "Delivery",
        "outcome": "error" if (failed and not delivered) else "ok",
        "considered": len(docs), "delivered": delivered, "failed": failed,
        "oldest_age_min": oldest_age_min, "duration_ms": int((time.perf_counter() - t0) * 1000)})
    return stats


def run_delivery():
    """Scheduled entrypoint. Gated by DELIVERY_ENABLED (default OFF)."""
    if not getattr(Config, "DELIVERY_ENABLED", False):
        return
    with run_context("delivery"):
        deliver_pending()
