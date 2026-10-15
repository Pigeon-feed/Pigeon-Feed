"""JobSpy adapter — the LinkedIn / Indeed / Naukri tier, queue-backed.

This is the highest-value source: LinkedIn and Naukri are the #1 job platforms in India and
roughly 70-80% of companies post there. See docs/archive/jobspy-adapter-design.md.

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
import hashlib
import time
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
                 proxy_concurrency: Optional[int] = None, *, lane: str = "all",
                 claimed_targets=None, claim_owner: Optional[str] = None,
                 proxy_choice=None, claimed_scan_work=None):
        self.max_targets = int(max_targets if max_targets is not None
                               else _cfg("JOBSPY_MAX_TARGETS_PER_TICK", 21))
        self.proxied_per_tick = int(proxied_per_tick if proxied_per_tick is not None
                                    else _cfg("JOBSPY_PROXIED_PER_TICK", 34))
        self.proxy_concurrency = int(proxy_concurrency if proxy_concurrency is not None
                                     else _cfg("JOBSPY_PROXY_CONCURRENCY", 2))
        self.hours_old = hours_old
        self.results_per_query = results_per_query
        if lane not in {"all", "direct", "phone", "indeed", "linkedin", "naukri"}:
            raise ValueError(f"unknown JobSpy lane: {lane}")
        self.lane = lane
        self.claimed_targets = (list(claimed_targets)
                                if claimed_targets is not None else None)
        self.claim_owner = claim_owner
        self.proxy_choice = proxy_choice
        self.claimed_scan_work = claimed_scan_work
        self._pending_seen = []
        self._pending_results = []
        self._pending_scan = []
        self.run_outcome = "success"

    # ------------------------------------------------------------------ fetch

    def fetch(self) -> List[RawJob]:
        from src.registry import listings
        from src.sources import jobspy as js
        from src.sources.proxy_pool import get_pool

        pool = get_pool()

        if self.claimed_scan_work is not None:
            scan_item = self.claimed_scan_work
            continuation = dict(scan_item.get("continuation") or {})
            due = [dict(scan_item, id=scan_item["root_target_id"],
                        page=int(continuation.get("page") or 1),
                        _scan_continuation=continuation,
                        _scan_work_id=scan_item["work_id"])]
        else:
            due = (self.claimed_targets if self.claimed_targets is not None else
                   self._claim(listings, js, pool))
        out, attempted, ok_count, broken_count = [], 0, 0, 0
        per_site = {}
        blocked_any = False
        prox_attempts = prox_errors = 0
        fresh_rows = []
        linkedin_detail_candidates = []
        linkedin_pages_ok = 0
        # Each target is one durable dispatcher unit.  There is no private executor or
        # whole-source deadline: a unit finishes independently or its lease expires.
        results = []
        for target in due:
            rows, meta, label = self._fetch_one(target, listings, js, pool)
            results.append((target, rows, meta, label))

        for target, rows, meta, proxy_label in results:
            attempted += 1
            site = target["kind"]
            if site == "linkedin" and meta.get("verdict") in (js.OK, js.EMPTY):
                linkedin_pages_ok += 1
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
                if site == "linkedin" and r.get("detail_pending"):
                    self._prepare_linkedin_detail(r, target, out,
                                                  linkedin_detail_candidates)
                    continue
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
            result = {
                "target": target, "outcome": outcome, "failure_kind": failure_kind,
                "ok": outcome in {"changed", "empty"},
                "rows_seen": meta.get("rows_seen", 0), "new_rows": meta.get("new_rows", 0),
                "exhausted": False}
            if target.get("_scan_work_id"):
                if outcome in {"changed", "empty"}:
                    self._pending_scan.append((target["_scan_work_id"], result,
                                               meta.get("next_continuation"),
                                               meta.get("terminal_reason") or
                                               "provider_terminal"))
                else:
                    from src.registry import scans
                    scans.retry(target["_scan_work_id"], owner=self.claim_owner,
                                outcome=outcome, error=meta.get("blocked_reason"),
                                failure_kind=failure_kind,
                                retry_after_at=meta.get("retry_after_at"))
            else:
                self._pending_results.append(result)

            # verdict is already js.OK / EMPTY / BLOCKED / BROKEN — the bounded enum the
            # target_polls metric expects. This is what makes "LinkedIn is refusing us" a
            # graph rather than a log line you have to go looking for.
            metrics.record_target_poll("jobspy", SITE_SOURCE.get(site, site), verdict)

        self._enqueue_linkedin_details(linkedin_detail_candidates,
                                       successful_pages=linkedin_pages_ok)

        for site, agg in per_site.items():
            metrics.record_listing_rows("jobspy", SITE_SOURCE.get(site, site),
                                        agg["rows"], agg["new"])

        # The dispatcher owns fixed persisted phone/route budgets.  This aggregate remains useful
        # to the manual compatibility path and to provider-level diagnostics.
        active = listings.count_targets("jobspy", active_only=True)
        logger.info("JobSpy tick complete", extra={
            "event": "jobspy_tick_complete", "service": "JobSpy",
            "targets_due": len(due), "targets_ok": ok_count, "emitted": len(out),
            "per_site": per_site, "proxies": pool.stats(), "lane": self.lane,
            # Backlog: how much proxied work was due but did not fit this compatibility run.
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

    def _prepare_linkedin_detail(self, row, target, out, candidates):
        """Apply free truth gates before one paid/durable LinkedIn detail request."""
        from src.pipeline.freshness import evaluate as evaluate_freshness
        from src.pipeline.identity import native_key
        from src.pipeline.location_contract import parse_location

        raw = self._to_raw(row, target)
        if raw is None:
            return
        freshness = evaluate_freshness(raw)
        location = parse_location(
            raw.raw_location, structured_places=raw.structured_places,
            work_mode=raw.work_mode, remote_scope=raw.remote_scope,
            india_context=raw.india_context, location_source=raw.location_source,
        )
        listing_id = str(row.get("id") or "").strip()
        listing_key = native_key("linkedin.com", "linkedin", listing_id) if listing_id else None
        if (freshness.decision != "fresh" or location.india_eligibility != "eligible" or
                not listing_key):
            # Let the common pipeline persist the exact rejection reason/observation. No detail
            # request is useful for a row that cannot become deliverable.
            out.append(raw)
            self._pending_seen.append((row["url_hash"], row["url"]))
            return
        fingerprint = hashlib.sha256(
            repr((row.get("title"), row.get("location"), row.get("job_type"),
                  row.get("work_mode"), row.get("published"),
                  row.get("source_activity_version"), row.get("url"))).encode("utf-8")
        ).hexdigest()
        payload = {"job": row, "deliverable_until": freshness.deliverable_until.isoformat(),
                   "freshness_policy_version": freshness.freshness_policy_version,
                   "publication_precision": freshness.publication_precision,
                   "target": {
                       "id": target.get("id"), "slug": target.get("slug"),
                       "kind": target.get("kind"),
                       "vocabulary_version": target.get("vocabulary_version"),
                       "query_kind": target.get("query_kind"),
                       "canonical_role_id": target.get("canonical_role_id"),
                       "delivery_enabled": target.get("delivery_enabled", 1),
                   }}
        candidates.append({
            "source_listing_key": listing_key, "source": "linkedin.com",
            "source_account_id": "linkedin", "source_listing_id": listing_id,
            "raw_title": row.get("title"), "raw_location": row.get("location"),
            "raw_job_type": row.get("job_type"), "work_mode": row.get("work_mode"),
            "source_posted_value": row.get("published"), "raw_url": row.get("url"),
            "fingerprint": fingerprint, "payload": payload, "row": row,
        })

    def _enqueue_linkedin_details(self, candidates, *, successful_pages=0):
        from src.database.db import Database
        from src.registry import detail_work

        if candidates:
            try:
                needed = Database().filter_detail_candidates(candidates)
            except Exception:
                logger.exception("LinkedIn detail novelty lookup failed open", extra={
                    "event": "linkedin_detail_novelty_failed", "service": "JobSpy"})
                needed = {item["source_listing_key"] for item in candidates}
        else:
            needed = set()
        created = 0
        for item in candidates:
            if item["source_listing_key"] in needed:
                _, was_created = detail_work.enqueue(
                    "linkedin", item["source_listing_key"], item["fingerprint"],
                    item["payload"], return_created=True)
                created += int(was_created)
            else:
                row = item["row"]
                self._pending_seen.append((row["url_hash"], row["url"]))
        # One sample per successful search page keeps the rolling ratio honest even when a
        # page creates no detail work. Dispatcher units currently fetch one page, while this
        # also preserves the correct denominator for compatibility runs that fetch several.
        for page in range(max(0, int(successful_pages))):
            detail_work.record_page("linkedin", created if page == 0 else 0)

    # ------------------------------------------------------------------ helpers

    def _claim(self, listings, js, pool):
        """Lease work from an explicit direct or phone registry lane.

        The provider predicate is inside the SQLite selection, before ``LIMIT``.  A large phone
        backlog therefore cannot hide due Indeed rows (A12), and a dead phone never consumes a
        direct lease.  Fixed dispatcher/route caps replace the old process-local throttle.
        """
        if self.lane in {"direct", "indeed"}:
            providers, limit = "indeed", self.max_targets
        elif self.lane == "linkedin":
            providers, limit = "linkedin", self.proxied_per_tick
        elif self.lane == "naukri":
            providers, limit = "naukri", self.proxied_per_tick
        elif self.lane == "phone":
            providers, limit = ["linkedin", "naukri"], self.proxied_per_tick
        else:
            providers, limit = None, self.max_targets + self.proxied_per_tick

        allow_direct = bool(_cfg("JOBSPY_ALLOW_DIRECT", False))
        proxies_up = (pool.configured and not pool.all_benched()) or allow_direct
        if self.lane not in {"direct", "indeed"} and self.lane != "all" and not proxies_up:
            self._deferred_proxied = 1
            return []

        reserve = min(int(_cfg("JOBSPY_PROBE_TARGETS_PER_TICK", 2)),
                      max(0, int(limit) - 1))
        if self.claim_owner:
            due = listings.claim_due_targets(
                limit, owner=self.claim_owner, source="jobspy", provider=providers,
                probe_reserve=reserve,
            )
        else:
            # Compatibility path for the manual harness and focused adapter tests. Production
            # dispatch supplies an owner or an already-leased target.
            due = listings.get_due_targets(
                max(limit, (self.max_targets + self.proxied_per_tick) * 4),
                source="jobspy", provider=providers, probe_reserve=reserve,
            )
            if self.lane == "all":
                free_left, phone_left, selected = self.max_targets, self.proxied_per_tick, []
                for target in due:
                    if js.needs_proxy(target["kind"]):
                        if phone_left <= 0:
                            continue
                        phone_left -= 1
                    else:
                        if free_left <= 0:
                            continue
                        free_left -= 1
                    selected.append(target)
                due = selected
        picked, deferred_prox = [], 0
        for target in due:
            if js.needs_proxy(target["kind"]) and (
                    not proxies_up or self._site_cooling(target["kind"])):
                if self.claim_owner:
                    listings.release_target_claim(target["id"], owner=self.claim_owner)
                deferred_prox += 1
            else:
                picked.append(target)
        self._deferred_proxied = deferred_prox
        picked.sort(key=lambda target: js.needs_proxy(target["kind"]))
        return picked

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
        """Run one target on one route; retries return to the durable broker."""
        site = target["kind"]
        needs = js.needs_proxy(site)
        label, url = (None, None)
        if needs:
            label, url = self.proxy_choice or pool.choose(site=site)
            if not url:
                if not _cfg("JOBSPY_ALLOW_DIRECT", False):
                    return [], {"verdict": js.PROXY_ERROR, "rows_seen": 0, "new_rows": 0,
                                "blocked_reason": "no healthy proxy"}, None
                label = None

        t0 = time.perf_counter()
        try:
            base_hours = int(self.hours_old if self.hours_old is not None
                             else _cfg("JOBSPY_HOURS_OLD", 6))
            watermark = int(target.get("coverage_watermark_at") or 0)
            catchup_hours = base_hours
            if watermark:
                elapsed = max(0, int(time.time()) - watermark)
                catchup_hours = max(base_hours, (elapsed + 3599) // 3600 + 1)
            catchup_hours = min(
                catchup_hours, int(_cfg("JOBSPY_CATCHUP_MAX_HOURS", 14 * 24)))
            rows, meta = js.fetch_target(
                target, lambda hs: listings.filter_new("jobspy", hs), proxy_url=url,
                results=self.results_per_query, hours=catchup_hours,
                pace_fn=((lambda lb=label: pool.pace(lb)) if (needs and label) else None))
            meta["coverage_hours"] = catchup_hours
        except Exception as e:
            logger.exception("JobSpy target raised", extra={
                "event": "jobspy_target_failed", "service": "JobSpy", "site": site,
                "target": target["id"], "error_type": type(e).__name__})
            return [], {"verdict": js.BROKEN, "rows_seen": 0, "new_rows": 0,
                        "blocked_reason": f"{type(e).__name__}: {str(e)[:150]}"}, label
        meta["latency_ms"] = int((time.perf_counter() - t0) * 1000)

        if needs and label:
            verdict = meta.get("verdict")
            requests = max(1, meta.get("pages", 0) + meta.get("detail_calls", 0))
            pool.report(
                label,
                "blocked" if verdict == js.BLOCKED else
                "error" if verdict == js.PROXY_ERROR else "ok",
                site=site, requests=requests,
                latency_ms=(meta["latency_ms"] // requests
                            if meta.get("latency_ms") else None),
            )
        # A failure is persisted and retried later as a new unit.  Inline failover used two
        # phones while holding one worker, obscuring request accounting and route health.
        return rows, meta, label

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
        from src.pipeline.freshness import precision_from_source_value
        url, title = (r.get("url") or "").strip(), (r.get("title") or "").strip()
        if not url or not title:
            return None
        site = r.get("src", "")
        precision = r.get("publication_precision")
        if not precision and site == "linkedin":
            # Queued detail units written before precision was carried still contain the
            # original card text. Reclassify it on replay instead of dropping the unit.
            precision = precision_from_source_value(
                r.get("source_posted_value") or r.get("posted_text"))
            if precision == "unknown" and r.get("published") is not None:
                precision = "day"  # the HTML fallback is a date-only time attribute
        elif not precision and site == "indeed":
            from src.sources.indeed import publication_precision as indeed_precision
            precision = indeed_precision(r.get("published"))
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
            experience_raw=r.get("experience_raw") or r.get("experience"),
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
            source_posted_value=(str(r.get("source_posted_value") or r.get("posted_text"))
                                 if r.get("source_posted_value") or r.get("posted_text") else
                                 str(r.get("published")) if r.get("published") is not None else None),
            publication_precision=precision or ("exact" if site == "naukri" else "unknown"),
            publication_provenance=r.get("publication_provenance") or (
                "naukri.createdDate" if site == "naukri" else f"{site}.published"),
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
            if self._pending_scan:
                from src.registry import scans
                for work_id, result, continuation, terminal_reason in self._pending_scan:
                    scans.complete(
                        work_id, owner=self.claim_owner,
                        rows_seen=result.get("rows_seen", 0),
                        new_rows=result.get("new_rows", 0),
                        next_continuation=continuation,
                        terminal_reason=(terminal_reason if continuation is None else None),
                    )
        except Exception as e:
            logger.exception("JobSpy commit failed", extra={
                "event": "jobspy_commit_failed", "service": "JobSpy",
                "error_type": type(e).__name__, "error": str(e)[:200]})
        finally:
            self._pending_seen, self._pending_results, self._pending_scan = [], [], []
