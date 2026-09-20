"""JobSpy adapter — the LinkedIn / Indeed / Naukri tier, queue-backed.

This is the highest-value source: LinkedIn and Naukri are the #1 job platforms in India and
roughly 70-80% of companies post there. See docs/jobspy-adapter-design.md.

A tick drains a bounded slice of the listing queue, exactly like the niche tier, with one
difference that shapes everything: **the two halves of this source consume different
resources.** Indeed answers a plain IP, so it costs only time. LinkedIn and Naukri go through a
single mobile phone, serially, so their budget is what keeps that IP from looking like a
scraper. They therefore get separate per-tick budgets and separate pace floors.

Three failure rules:

  * **A blocked site never fails the run.** LinkedIn and Naukri fingerprint TLS, headers and
    rhythm as well as IP, so blocks are a normal operating condition. A block demotes the site
    and reports; it does not stop the other sites or trip the breaker.
  * **A dead phone degrades to Indeed.** If every proxy is benched we keep fetching the boards
    that need none, rather than going silent.
  * **Nothing is skipped.** A failed query is a queue target, so it backs off and stays queued.
"""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import List, Optional

from src import metrics
from src.config import Config, logger
# Module-level: the metrics call sites need it too, not just _to_raw. Maps jobspy's site key
# to the domain the ingest metrics and Mongo already use, so one vendor is one name everywhere.
from src.sources.jobspy import SITE_SOURCE
from src.adapters.base import RawJob
from src.notifier.admin_alerts import try_admin_alert

# Site health has to outlive one tick, and the scheduler is a single long-lived process.
# {site: {"blocked_runs": int, "cooldown_until": float, "alerted": bool}}
_SITE_HEALTH = {}


def _cfg(name, default):
    return getattr(Config, name, default)


def _site_state(site):
    return _SITE_HEALTH.setdefault(site, {"blocked_runs": 0, "cooldown_until": 0.0,
                                          "alerted": False})


def reset_site_health():
    """Test hook."""
    _SITE_HEALTH.clear()


class JobSpyAdapter:
    name = "jobspy"
    needs_enrichment = False
    # NOT source-scoped. The search terms are tech terms, but a board search for "software
    # engineer" still returns recruiter and sales roles, and asserting otherwise tells the
    # classifier to keep anything it cannot place -- the same mistake the niche tier made.
    # `extra` here is free job-description prose, not a structured work-function or skills list.
    # Measured on 2,879 live Indeed jobs: treating it as structured dropped 80 real tech jobs on
    # one incidental word ("Jr. Software Dev Engineer" on *compliance*) and mis-filed 113 more.

    def __init__(self, max_targets: Optional[int] = None, proxied_per_tick: Optional[int] = None,
                 hours_old: Optional[int] = None, results_per_query: Optional[int] = None,
                 proxy_concurrency: Optional[int] = None):
        self.max_targets = int(max_targets if max_targets is not None
                               else _cfg("JOBSPY_MAX_TARGETS_PER_TICK", 21))
        self.proxied_per_tick = int(proxied_per_tick if proxied_per_tick is not None
                                    else _cfg("JOBSPY_PROXIED_PER_TICK", 34))
        self.proxy_concurrency = int(proxy_concurrency if proxy_concurrency is not None
                                     else _cfg("JOBSPY_PROXY_CONCURRENCY", 2))
        self.hours_old = hours_old
        self.results_per_query = results_per_query
        self._pending_seen = []
        self._pending_results = []
        self.run_outcome = "success"

    # ------------------------------------------------------------------ fetch

    def fetch(self) -> List[RawJob]:
        from src.registry import listings
        from src.sources import jobspy as js
        from src.sources.proxy_pool import get_pool

        from src.sources.proxy_pool import get_throttle

        pool, throttle = get_pool(), get_throttle()

        due = self._claim(listings, js, pool, throttle)
        out, attempted, ok_count, broken_count = [], 0, 0, 0
        per_site = {}
        blocked_any = False
        prox_attempts = prox_errors = 0
        fresh_rows = []
        # A proxied call measured 8-80s through a phone, so a count alone can overrun the tick.
        # Stop starting new work once most of the interval is spent; whatever was not started is
        # still queued and simply goes next tick.
        deadline = time.monotonic() + float(_cfg("JOBSPY_TICK_MINUTES", 2.0)) * 60 * 0.75

        # Indeed runs sequentially and first (cheap, and it cannot block). The proxied boards run
        # concurrently through the one phone, because their cost is latency we can overlap rather
        # than CPU we cannot. Every result is collected here and applied below on THIS thread, so
        # nothing in the adapter's own state is touched from a worker.
        results = self._gather(due, listings, js, pool, throttle, deadline)

        for target, rows, meta, proxy_label in results:
            attempted += 1
            site = target["kind"]
            if js.needs_proxy(site):
                prox_attempts += 1
                if meta.get("verdict") in (js.PROXY_ERROR, js.BROKEN):
                    prox_errors += 1
            agg = per_site.setdefault(site, {"targets": 0, "rows": 0, "new": 0, "blocked": 0})
            agg["targets"] += 1
            agg["rows"] += meta.get("rows_seen", 0)
            agg["new"] += meta.get("new_rows", 0)
            # Second-stage detail fetches, where a site has them (LinkedIn). `deferred` is the
            # one to watch and it is a QUALITY number, not a pacing one: those rows went out
            # with an unknown experience, and the scorer treats unknown as match-all -- so the
            # job reaches freshers and seniors alike. Non-zero here means the feed got noisier.
            for k, mk in (("detail", "detail_calls"), ("detail_skipped", "detail_skipped"),
                          ("detail_deferred", "detail_deferred")):
                if meta.get(mk):
                    agg[k] = agg.get(k, 0) + meta[mk]

            verdict = meta.get("verdict")
            if verdict in (js.OK, js.EMPTY):
                ok_count += 1
                self._note_site_ok(site)
            elif verdict == js.BLOCKED:
                agg["blocked"] += 1
                blocked_any = True
                self._note_site_blocked(site, meta, proxy_label, pool)
            elif verdict == js.BROKEN:
                broken_count += 1
                self._note_site_broken(site, meta)

            for r in rows:
                job = self._to_raw(r, target)
                if job is not None:
                    out.append(job)
                    fresh_rows.append(r)
                    self._pending_seen.append((r["url_hash"], r["url"]))

            # A block or an error is NOT exhaustion -- the query is still valid, the board just
            # refused us. `ok=False` backs the target off and keeps it queued.
            if verdict == js.OK:
                outcome, failure_kind = "changed", None
            elif verdict == js.EMPTY:
                outcome, failure_kind = "empty", None
            elif verdict == js.BLOCKED:
                outcome, failure_kind = "failed", "policy"
            elif verdict == js.BROKEN:
                outcome, failure_kind = "failed", "schema"
            elif verdict == js.PROXY_ERROR:
                # No usable phone means the work was never attempted.  It is capacity
                # deferral, not evidence that the target itself is broken.
                no_route = not pool.configured or pool.all_benched()
                outcome = "deferred" if no_route else "failed"
                failure_kind = "capacity" if no_route else "transient"
            else:
                outcome, failure_kind = "failed", "transient"
            self._pending_results.append({
                "target": target, "outcome": outcome, "failure_kind": failure_kind,
                "ok": outcome in {"changed", "empty"},
                "rows_seen": meta.get("rows_seen", 0), "new_rows": meta.get("new_rows", 0),
                "exhausted": False})

            # verdict is already js.OK / EMPTY / BLOCKED / BROKEN — the bounded enum the
            # target_polls metric expects. This is what makes "LinkedIn is refusing us" a
            # graph rather than a log line you have to go looking for.
            metrics.record_target_poll("jobspy", SITE_SOURCE.get(site, site), verdict)

        for site, agg in per_site.items():
            metrics.record_listing_rows("jobspy", SITE_SOURCE.get(site, site),
                                        agg["rows"], agg["new"])

        # The throttle is the only thing that adapts to capacity, so it is fed once per tick from
        # the tick's own outcome rather than per request. It is given the ERROR RATE as well as
        # the block flag: measured, LinkedIn never blocked at any concurrency, while the mobile
        # link went from 1 failure in 20 to 12 in 12 within half an hour. A block-only controller
        # would hold full rate straight through that.
        throttle.note_tick(blocked=blocked_any, attempts=prox_attempts, errors=prox_errors)

        active = listings.count_targets("jobspy", active_only=True)
        logger.info("JobSpy tick complete", extra={
            "event": "jobspy_tick_complete", "service": "JobSpy",
            "targets_due": len(due), "targets_ok": ok_count, "emitted": len(out),
            "per_site": per_site, "proxies": pool.stats(), "throttle": throttle.stats(),
            # Backlog: how much proxied work was due but did not fit. If this stays high while
            # the throttle sits at 1.0, the budget itself is the limit and should be raised.
            "proxied_deferred": getattr(self, "_deferred_proxied", 0),
            # Honest freshness: measured against the ORIGINAL posting date, over
            # listings that were never refreshed. See _freshness.
            **self._freshness(fresh_rows),
            "queue_active": active})

        # Provider-local failures are persisted on their targets.  They must not trip the
        # adapter-wide breaker and pause a healthy provider (for example Indeed because
        # LinkedIn changed schema).  The orchestrator records this as degraded/deferred while
        # still committing every completed target.
        if attempted and ok_count < attempted:
            self.run_outcome = "degraded"
        elif not attempted and getattr(self, "_deferred_proxied", 0):
            self.run_outcome = "deferred"
        else:
            self.run_outcome = "success"
        return out

    # ------------------------------------------------------------------ helpers

    def _claim(self, listings, js, pool, throttle):
        """Take the due targets, applying the two budgets separately.

        Proxied and non-proxied work draw on different resources, so one queue with one cap
        would let a backlog of LinkedIn targets crowd out Indeed entirely (or the reverse).

        The proxied budget is the CONFIGURED maximum scaled by the throttle, which is what
        discovers the phones' real ceiling. Coverage is never reduced to fit capacity -- the
        rate is.
        """
        want = (self.max_targets + self.proxied_per_tick) * 4     # over-fetch, then split
        due = listings.get_due_targets(
            want, source="jobspy",
            probe_reserve=int(_cfg("JOBSPY_PROBE_TARGETS_PER_TICK", 2)))
        free_budget = self.max_targets
        prox_budget = throttle.budget(self.proxied_per_tick)
        # JOBSPY_ALLOW_DIRECT is off in prod, so no usable phone means the proxied boards simply
        # do not run. See the config note: the server's IP is fixed, and we cannot rotate it back.
        allow_direct = bool(_cfg("JOBSPY_ALLOW_DIRECT", False))
        proxies_up = (pool.configured and not pool.all_benched()) or allow_direct
        picked, deferred_prox = [], 0
        for t in due:
            if js.needs_proxy(t["kind"]):
                # Degrade rather than fail: with no usable phone we simply do not schedule the
                # proxied boards this tick, and Indeed keeps producing.
                if not proxies_up or self._site_cooling(t["kind"]):
                    deferred_prox += 1
                    continue
                if prox_budget <= 0:
                    deferred_prox += 1
                    continue
                prox_budget -= 1
            else:
                if free_budget <= 0:
                    continue
                free_budget -= 1
            picked.append(t)
        if pool.configured and not proxies_up:
            logger.warning("All proxies benched; running unproxied boards only", extra={
                "event": "jobspy_degraded", "service": "JobSpy", "proxies": pool.stats()})
        self._deferred_proxied = deferred_prox
        # Cheap, reliable work first. Measured 2026-08-05: ONE call to an unreachable phone takes
        # ~65s, because jobspy retries internally on a 10s connect timeout and we then try the
        # second phone. In queue order a single such target sits in front of the Indeed work and
        # pushes it past the tick's wall-clock guard -- so a dead phone would quietly cost us the
        # board that never needed one. Indeed costs ~1.6s a call and cannot block, so it goes
        # first and the proxied boards get whatever time is left.
        picked.sort(key=lambda t: js.needs_proxy(t["kind"]))
        return picked

    def _gather(self, due, listings, js, pool, throttle, deadline):
        """Fetch every claimed target -> [(target, rows, meta, proxy_label)].

        Two halves with different shapes. Indeed is sequential: it is ~1.6s a call, it cannot
        block, and running it first means a sick phone can never eat the time budget of the board
        that needs no phone. The proxied boards run concurrently, because their cost is latency
        through a mobile link -- time spent waiting, which overlaps -- rather than work we do.

        Concurrency comes from the throttle, so a degrading link narrows it automatically. That is
        the measured failure mode: on a good link concurrency 2 roughly doubled throughput with no
        errors, and on a bad one concurrency 3 turned a 42% failure rate into 100%.
        """
        free = [t for t in due if not js.needs_proxy(t["kind"])]
        prox = [t for t in due if js.needs_proxy(t["kind"])]
        results = []

        for target in free:
            if time.monotonic() > deadline:
                self._note_timeboxed(len(free) - len(results))
                break
            rows, meta, label = self._fetch_one(target, listings, js, pool)
            results.append((target, rows, meta, label))

        if not prox:
            return results

        conc = max(1, min(int(throttle.concurrency(self.proxy_concurrency)), len(prox)))
        if conc == 1:
            for target in prox:
                if time.monotonic() > deadline:
                    self._note_timeboxed(len(prox))
                    break
                rows, meta, label = self._fetch_one(target, listings, js, pool)
                results.append((target, rows, meta, label))
            return results

        started = []
        with ThreadPoolExecutor(max_workers=conc, thread_name_prefix="jobspy") as ex:
            futures = {}
            for target in prox:
                # Checked before SUBMIT, not inside the worker: a target that never starts must
                # stay queued and untouched rather than be recorded as a failed attempt.
                if time.monotonic() > deadline:
                    self._note_timeboxed(len(prox) - len(started))
                    break
                futures[ex.submit(self._fetch_one, target, listings, js, pool)] = target
                started.append(target)
            for fut, target in futures.items():
                try:
                    rows, meta, label = fut.result()
                except Exception as e:      # a worker must never take the tick down
                    logger.exception("JobSpy proxied worker raised", extra={
                        "event": "jobspy_worker_failed", "service": "JobSpy",
                        "target": target["id"], "error_type": type(e).__name__})
                    rows, meta, label = [], {"verdict": js.BROKEN, "rows_seen": 0, "new_rows": 0,
                                             "blocked_reason": type(e).__name__}, None
                results.append((target, rows, meta, label))
        return results

    @staticmethod
    def _freshness(rows, now=None):
        """How fresh this tick's jobs really are -> {lag_p50_min, lag_min_min, recycled}.

        Measured against `published` (the employer's ORIGINAL posting date), never against
        `source_refreshed_at`, and only over listings that were never refreshed -- the two dates are
        equal there, so the number cannot be flattered by a repost.

        This distinction is not academic. Measured 2026-08-05 over 432 live Indeed jobs:

            now - source_refreshed_at                      median 208 min   <- flattering
            now - published, never-refreshed only     median 358 min   <- honest

        Reporting the first would have claimed we catch jobs in ~3.5h when the true figure for a
        newly posted job is ~6h. A refreshed listing looks minutes old on `source_refreshed_at` while
        the job itself has been open for days.

        `recycled` is the other half of the same fact: 11.3% of a tick was listings refreshed more
        than a week after they were posted. Those are already excluded from delivery, because
        `published` is the original date and the delivery gate drops anything past its age limit --
        a direct consequence of choosing datePublished over dateOnIndeed.
        """
        now = now or datetime.now(timezone.utc)
        lags, recycled, dated = [], 0, 0
        for r in rows:
            pub, seen = r.get("published"), r.get("source_refreshed_at")
            if not isinstance(pub, datetime) or not isinstance(seen, datetime):
                continue
            dated += 1
            gap = (seen - pub).total_seconds()
            if gap > 7 * 86400:
                recycled += 1
            if abs(gap) < 60:                      # never refreshed: an honest sample
                lags.append((now - pub).total_seconds() / 60.0)
        if not dated:
            return {}
        out = {"recycled_pct": round(100.0 * recycled / dated, 1), "dated_rows": dated}
        if lags:
            lags.sort()
            out["lag_p50_min"] = int(lags[len(lags) // 2])
            out["lag_min_min"] = int(lags[0])
            out["lag_samples"] = len(lags)
        return out

    def _note_timeboxed(self, left):
        logger.info("JobSpy tick hit its time budget", extra={
            "event": "jobspy_tick_timeboxed", "service": "JobSpy", "left": left})

    def _site_cooling(self, site, now=None):
        return (now or time.time()) < _site_state(site)["cooldown_until"]

    def _fetch_one(self, target, listings, js, pool):
        """One target, with a single retry on the OTHER proxy when the first one is refused."""
        site = target["kind"]
        needs = js.needs_proxy(site)
        tried = None

        for attempt in (1, 2):
            label, url = (None, None)
            if needs:
                # `site` matters: a phone cooling because Naukri refused it is still
                # a good phone for LinkedIn.
                label, url = pool.choose(exclude=tried, site=site)
                if not url:
                    # With JOBSPY_ALLOW_DIRECT the caller has accepted using the plain IP for
                    # these boards, so a missing phone degrades to direct instead of failing.
                    if not _cfg("JOBSPY_ALLOW_DIRECT", False):
                        return [], {"verdict": js.PROXY_ERROR, "rows_seen": 0, "new_rows": 0,
                                    "blocked_reason": "no healthy proxy"}, None
                    label = None
                # NOTE: no pool.pace() here any more. It used to be called ONCE per target,
                # which spaced target STARTS but not the requests inside them -- so at
                # concurrency 2 the phone emitted ~80 requests/minute against the ~38/minute the
                # harvest demonstrated safe. The pacer is now handed to the fetcher so it fires
                # before EVERY request through that phone. See linkedin._externally_paced.

            t0 = time.perf_counter()
            try:
                # Both overrides default to None, which lets the source pick per site --
                # Indeed pages deep for free, LinkedIn does not. See js.results_for.
                rows, meta = js.fetch_target(
                    target, lambda hs: listings.filter_new("jobspy", hs), proxy_url=url,
                    results=self.results_per_query, hours=self.hours_old,
                    # Per-PHONE, shared across every target in flight. A per-IP rate limit can
                    # only be honoured by a pacer the whole pool shares.
                    pace_fn=((lambda lb=label: pool.pace(lb)) if (needs and label) else None))
            except Exception as e:
                logger.exception("JobSpy target raised", extra={
                    "event": "jobspy_target_failed", "service": "JobSpy", "site": site,
                    "target": target["id"], "error_type": type(e).__name__})
                return [], {"verdict": js.BROKEN, "rows_seen": 0, "new_rows": 0,
                            "blocked_reason": f"{type(e).__name__}: {str(e)[:150]}"}, label
            meta["latency_ms"] = int((time.perf_counter() - t0) * 1000)

            if needs and label:
                v = meta.get("verdict")
                pool.report(label, "blocked" if v == js.BLOCKED
                            else "error" if v == js.PROXY_ERROR else "ok",
                            # Scope a BLOCK to this board. A transport error is reported without
                            # a site inside `report` and stays device-wide.
                            site=site,
                            # The real number of HTTP calls, not 1 per target -- the hourly
                            # allowance is about requests, and a target may page several times.
                            requests=max(1, meta.get("pages", 0) + meta.get("detail_calls", 0)),
                            # Per-TARGET wall clock over the requests it made, so the pool
                            # compares like with like: a target that paged twice and enriched
                            # ten rows is not "slower" than one that did two requests.
                            latency_ms=(meta["latency_ms"] //
                                        max(1, meta.get("pages", 0) + meta.get("detail_calls", 0))
                                        if meta.get("latency_ms") else None))

            # Retry once on the other phone, but only for failures an IP change could fix --
            # and only if we were on a phone at all. Retrying a direct call just repeats it.
            if needs and label and attempt == 1 and meta.get("verdict") in (js.BLOCKED,
                                                                           js.PROXY_ERROR):
                tried = label
                continue
            return rows, meta, label
        return [], {"verdict": js.PROXY_ERROR, "rows_seen": 0, "new_rows": 0,
                    "blocked_reason": "both proxies refused"}, tried

    def _note_site_ok(self, site):
        st = _site_state(site)
        st["blocked_runs"] = 0
        st["alerted"] = False

    def _note_site_blocked(self, site, meta, proxy_label, pool):
        """A block demotes the SITE, not just the target.

        Both proxies failing the same query means it is not an IP problem, so switching phones
        will not help -- we stop asking this board for a while instead of burning both devices.
        """
        st = _site_state(site)
        st["blocked_runs"] += 1
        st["cooldown_until"] = time.time() + float(_cfg("PROXY_BLOCKED_COOLDOWN_S", 3600))
        logger.warning("JobSpy site blocked", extra={
            "event": "jobspy_site_blocked", "service": "JobSpy", "site": site,
            "consecutive_runs": st["blocked_runs"], "proxy": proxy_label,
            "reason": meta.get("blocked_reason", "")[:200]})
        # How many consecutive blocked runs before the founder is told. Five is right for a
        # board that refuses a BURST -- LinkedIn recovers on its own within a tick or two, and
        # crying wolf there costs a real interruption for nothing.
        #
        # Naukri is the opposite and gets its own threshold of ONE. Its refusal is a cumulative
        # per-IP VOLUME limit, and it was measured not to clear on its own for hours: over a
        # 3-hour watch a phone that had spent 400 requests never stabilised, and one that had
        # spent ~2,000 was still refused. Nothing we do recovers that IP -- only a new IP does,
        # and getting one means the founder physically toggling airplane mode on that phone.
        #
        # So waiting for five runs would burn an hour of a board that is 80% of the Indian
        # market before saying anything, when the only available fix needs a human anyway.
        # Tell them on the first block, and name the phone so the action is unambiguous.
        per_site = (_cfg("PROXY_BLOCK_ALERT_RUNS_PER_SITE", {}) or {})
        threshold = int(per_site.get(site, _cfg("PROXY_BLOCK_ALERT_RUNS", 5)))
        if st["blocked_runs"] >= threshold and not st["alerted"]:
            st["alerted"] = True         # once per block episode, not once per tick
            try_admin_alert(lambda c: c.send_site_blocked_alert(
                site, st["blocked_runs"], meta.get("blocked_reason", ""), pool.stats()))

    def _note_site_broken(self, site, meta):
        """Not a refusal. Either our config is wrong or the site's shape changed under jobspy."""
        logger.error("JobSpy site returned an unexpected failure", extra={
            "event": "jobspy_site_broken", "service": "JobSpy", "site": site,
            "reason": meta.get("blocked_reason", "")[:200]})
        st = _site_state(site)
        if not st["alerted"]:
            st["alerted"] = True
            try_admin_alert(lambda c: c.send_scraper_broken_alert(
                site, meta.get("blocked_reason", "")))

    def _to_raw(self, r, target=None) -> Optional[RawJob]:
        from src.sources.jobspy import SITE_SOURCE, _pub
        url, title = (r.get("url") or "").strip(), (r.get("title") or "").strip()
        if not url or not title:
            return None
        site = r.get("src", "")
        # The India-native tier gets no `is_india` gate, on purpose: for these boards a bare
        # "Remote" means India-remote and re-filtering would discard real jobs. `is_foreign` is
        # the other half of that pair -- it only fires on a location that NAMES a country or
        # capital outside India and carries no India marker, so it cannot drop an India job.
        # Measured 2026-08-27: ~60 live rows advertised work in Germany, Oman, Dubai, Malaysia,
        # Qatar, Saudi Arabia, Canada, Singapore, Nigeria, Uganda, Japan and Australia, and 189
        # of the 224 non-India rows in the corpus were delivered to users.
        loc = r.get("location") or None
        return RawJob(
            title=title, url=url,
            company=(r.get("company") or "").strip(),
            location=loc,
            job_type=r.get("job_type"),
            published=_pub(r.get("published")),
            # Read from the FULL description at fetch time, before it was truncated. Indeed
            # publishes no structured experience field, so without this 64% of its jobs would
            # reach the scorer with nothing at all. See _row_to_dict.
            experience=r.get("experience"),
            experience_source=r.get("experience_source"),
            source=SITE_SOURCE.get(site, site),
            source_tag=r.get("source_tag") or f"jobspy:{site}",
            extra=(r.get("extra") or "")[:400],
            role_evidence_raw=(r.get("role_evidence_raw") or "")[:8000],
            role_evidence_kind=r.get("role_evidence_kind") or "description",
            role_evidence_source=r.get("role_evidence_source") or f"{site}_source",
            role_evidence_pending=bool(r.get("role_evidence_pending")),
            # Owed a job description. The re-enrich sweep picks these up.
            detail_pending=bool(r.get("detail_pending")),
            raw_title=title, raw_location=r.get("location"), location_source="source",
            structured_places=r.get("structured_places"),
            work_mode=r.get("work_mode"), remote_scope=r.get("remote_scope"),
            india_context=bool(r.get("india_context", False)),
            source_listing_id=(str(r.get("id")) if r.get("id") is not None else None),
            source_account_id=site, identity_required=True,
            source_posted_value=(str(r.get("published"))
                                 if r.get("published") is not None else None),
            publication_precision="exact",
            publication_provenance=("naukri.createdDate" if site == "naukri"
                                    else f"{site}.published"),
            source_activity_version=r.get("source_activity_version"),
            retrieval_target_id=(target or {}).get("id"),
            retrieval_query=((target or {}).get("slug") or "").partition("|")[0] or None,
            retrieval_query_kind=(target or {}).get("query_kind"),
            retrieval_vocabulary_version=(target or {}).get("vocabulary_version"),
            retrieval_role_id=(target or {}).get("canonical_role_id"),
        )

    # ------------------------------------------------------------------ commit

    def commit(self, stats=None):
        """Persist queue + cache state AFTER the pipeline accepted this tick's rows.

        Marking a URL seen at fetch time would mean a failed ingest leaves those jobs
        'already processed' forever without ever having been written.
        """
        from src.registry import listings
        try:
            if self._pending_seen:
                listings.mark_seen("jobspy", self._pending_seen)
            if self._pending_results:
                listings.record_target_results(self._pending_results)
        except Exception as e:
            logger.exception("JobSpy commit failed", extra={
                "event": "jobspy_commit_failed", "service": "JobSpy",
                "error_type": type(e).__name__, "error": str(e)[:200]})
        finally:
            self._pending_seen, self._pending_results = [], []
