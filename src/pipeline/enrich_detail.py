"""Second-chance enrichment: finish the jobs a fetch tick could not.

**The problem this exists for.** LinkedIn publishes the experience requirement only in the job
description, which costs one extra request per job. When a phone is slow, benched, or drops
requests mid-tick, some rows are written with `experience_required = None` -- and the bot's
scorer reads an unknown experience as MATCH-ALL, so those jobs are sent to a fresher and to a
ten-year engineer alike. The reader opens one, reads to the requirements, finds it is out of
their league, and comes back.

Before this module nothing ever revisited them. The structured sources set
`needs_enrichment = False`, so the RSS enrichment worker skips them by design, and the row kept
its unknown experience for its whole 14-day life.

Measured on 2026-08-07, the same code on the same board, minutes apart:

    healthy proxy (1.3 s), every detail request completed    85.0% of jobs banded
    proxy benched mid-run, fallback 9x slower                65.3% banded

That 20-point swing was not a parsing difference. The requests were simply never made. This
module decouples the two, so **freshness stays a property of the fetch and quality stops being
a property of whether a phone was awake.**

The order matters and is deliberate: the row is written IMMEDIATELY (being early is the whole
product) and enriched afterwards, rather than held back until it is complete.
"""
import re
import time

from src.config import Config, logger

# LinkedIn's own job id is the trailing number of its canonical url:
#   https://in.linkedin.com/jobs/view/software-engineer-at-cisco-4450283552
# Storing it separately would be a second source of truth for the same fact.
_LI_ID_RE = re.compile(r"(\d{8,})(?:\?|$)")

PENDING = "pending"
DONE = "done"
UNAVAILABLE = "unavailable"


def _cfg(name, default):
    return getattr(Config, name, default)


def _linkedin_job_id(url):
    m = _LI_ID_RE.search((url or "").split("?")[0])
    return m.group(1) if m else None


def enrich_pending_details(db, limit=None, http=None, now=None):
    """Fill in the experience for jobs whose description was owed. Never raises.

    Best-effort by contract, exactly like the embedding sweep: this is enrichment, not a
    dependency, and a failure here must never touch ingestion or delivery.

    Returns {scanned, enriched, unavailable, still_pending}.
    """
    limit = int(limit if limit is not None else _cfg("DETAIL_ENRICH_PER_SWEEP", 40))
    out = {"scanned": 0, "enriched": 0, "unavailable": 0, "still_pending": 0}
    try:
        docs = list(db.jobs.find(
            {"detail_status": PENDING},
            {"job_url": 1, "title": 1, "source": 1},
        ).limit(limit))
        out["scanned"] = len(docs)
        if not docs:
            return out

        from src.sources import linkedin as li
        from src.sources.proxy_pool import get_pool

        pool = get_pool()
        session = None
        if http is None:
            label, url = pool.choose()
            if not url and not _cfg("JOBSPY_ALLOW_DIRECT", False):
                # No usable phone. Leave every row pending -- they are owed, not failed, and the
                # next sweep will try again. Silently marking them done would lose the debt.
                out["still_pending"] = len(docs)
                logger.info("Detail enrichment skipped; no healthy proxy", extra={
                    "event": "detail_enrich_skipped", "service": "DetailEnrich",
                    "pending": len(docs)})
                return out
            session = li._session(url)
            # The POOL's pacer, not a private one. This sweep and the JobSpy tick both talk to
            # the same phone, and LinkedIn rate-limits an IP -- so two independent pacers means
            # two independent 37.5 req/min streams through one device, ~75/min combined, double
            # the rate the harvest demonstrated safe. Only a shared pacer can honour a shared
            # limit. Same reason the adapter hands its pacer to the fetcher.
            http = li._externally_paced(
                li._default_http(session, float(_cfg("LINKEDIN_TIMEOUT_SECONDS", 25))),
                lambda lb=label: pool.pace(lb))

        misses = 0
        # Only report health for a proxy we actually chose. With an injected `http` (tests) or
        # a direct run there is no phone to attribute anything to.
        if session is not None:
            def report(outcome, ms=None):
                pool.report(label, outcome, latency_ms=ms)
        else:
            def report(outcome, ms=None):
                return None
        try:
            for d in docs:
                jid = _linkedin_job_id(d.get("job_url"))
                if not jid:
                    # Nothing to fetch with. Mark it so the sweep does not re-scan it forever.
                    db.jobs.update_one({"_id": d["_id"]},
                                       {"$set": {"detail_status": UNAVAILABLE}})
                    out["unavailable"] += 1
                    continue
                t0 = time.perf_counter()
                try:
                    status, body = http(li.DETAIL_URL.format(jid), None)
                except Exception as e:
                    # The pool has to SEE these. Without it a phone that dies mid-sweep is never
                    # benched and its latency average never moves, so `choose` keeps handing
                    # work to a dead device -- the same failure the jobspy path had.
                    report("error")
                    logger.warning("Detail enrichment fetch failed", extra={
                        "event": "detail_enrich_failed", "service": "DetailEnrich",
                        "job_id": d["_id"], "error_type": type(e).__name__})
                    misses += 1
                    out["still_pending"] += 1
                    if misses >= int(_cfg("DETAIL_ENRICH_MISS_LIMIT", 3)):
                        break
                    continue
                if status != 200:
                    # A 404/410 is the POSTING being gone, which says nothing about the phone.
                    # Anything else is the board refusing us, and that is the proxy's problem.
                    report("ok" if status in (404, 410) else "blocked")
                    # 410/404 means the posting is gone -- there is no description to get, ever.
                    # A refusal is temporary, so that row stays pending.
                    if status in (404, 410):
                        db.jobs.update_one({"_id": d["_id"]},
                                           {"$set": {"detail_status": UNAVAILABLE}})
                        out["unavailable"] += 1
                        misses = 0
                    else:
                        misses += 1
                        out["still_pending"] += 1
                        if misses >= int(_cfg("DETAIL_ENRICH_MISS_LIMIT", 3)):
                            break
                    continue
                misses = 0
                report("ok", int((time.perf_counter() - t0) * 1000))
                _apply(db, d, li._parse_detail(body), out)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass

        if out["enriched"] or out["still_pending"]:
            logger.info("Detail enrichment sweep complete", extra={
                "event": "detail_enrich_complete", "service": "DetailEnrich", **out})
        return out
    except Exception as e:                          # best-effort by contract
        logger.exception("Detail enrichment sweep failed", extra={
            "event": "detail_enrich_error", "service": "DetailEnrich",
            "error_type": type(e).__name__})
        out["error"] = type(e).__name__
        return out


def _apply(db, doc, detail, out):
    """Write back whatever the description yielded, and settle the debt either way."""
    from src.pipeline.experience import extract_experience_from_jd, smartrecruiters_exp
    from src.pipeline.normalize import normalize_experience, normalize_job_type, \
        canonical_job_types

    title = doc.get("title") or ""
    desc = detail.get("description") or ""
    raw_exp = extract_experience_from_jd(desc) if desc else None
    if not raw_exp:
        sen = (detail.get("seniority") or "").strip()
        if sen:
            raw_exp = smartrecruiters_exp(sen)

    update = {"detail_status": DONE}
    banded = normalize_experience(raw_exp, title) if raw_exp else None
    if banded:
        update["experience_required"] = banded
    emp = (detail.get("employment_type") or "").strip()
    if emp:
        update["job_type"] = normalize_job_type(emp, title)
        update["job_types"] = canonical_job_types(emp, title)
        update["job_type_raw"] = emp[:120]
        update["job_type_source"] = "source"
        update["job_type_confidence"] = "reported"

    db.jobs.update_one({"_id": doc["_id"]}, {"$set": update})
    if banded:
        out["enriched"] += 1
    else:
        # The description was read and genuinely says nothing. That is a real answer, and
        # re-reading it would never change. Settled, not owed.
        out["unavailable"] += 1
