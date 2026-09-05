"""Niche India sources adapter — Unstop / Cutshort / Internshala (HTTP fetchers).

This adapter does NOT walk the listings. It drains a few units of work from the durable
queue in `src/registry/listings.py` on every tick, which is what makes the load flat: the
same coverage that used to arrive as a ~400-request burst every two hours now arrives as a
handful of requests every couple of minutes.

Three properties fall out of that, and each one fixed a real problem:

  * **A dropped tick costs nothing.** `next_poll_at` in SQLite is the schedule, so an
    undispatched tick just means the due targets are picked up by the next one. Previously
    the tick WAS the fetch, so a missed one silently lost that entire window.
  * **Work is not repeated.** The seen-cache is consulted between the cheap URL extraction
    and the expensive field extraction, so a page whose 50 listings are all known costs
    ~3 ms instead of ~116 ms, and produces no pipeline work and no Atlas writes at all.
    (`add_jobs` upserts with `$setOnInsert`, so re-ingesting a known job was always a no-op
    write — ~35k of them per sweep.)
  * **Memory is flat.** A tick holds a few hundred rows, not the whole corpus.

Gated by NICHE_ENABLED / NICHE_DELIVER.
"""
import time
from typing import List, Optional

from src import metrics
from src.config import Config, logger
from src.adapters.base import RawJob
from src.notifier.admin_alerts import try_admin_alert
from src.registry import pacing
from src.sources.jobspy import verdict_for_exception
# Module-level: the metrics call sites need it too, not just _to_raw. Maps the internal tag
# (unstop/cutshort/internshala) to the domain the ingest metrics and Mongo already use, so a
# vendor reads identically on every panel instead of appearing as three different names.
from src.sources.niche import SRC_DOMAIN


def _cfg(name, default):
    return getattr(Config, name, default)


class NicheAdapter:
    name = "niche"
    needs_enrichment = False
    # NOT source-scoped. Each job carries its platform's own skill / work-function text in
    # RawJob.extra, so `classify_category` can judge it on real signal. A blanket
    # `source_scoped = True` asserts the whole batch is already tech-filtered, which is simply
    # untrue for Unstop -- its API has no category filter (category=, specialization= and
    # course= are all ignored) and the fetcher applies none. Measured on a live run, 30% of
    # intake was telecalling, telesales, personal-assistant and patent-filing roles.
    source_scoped = False
    # Unstop/Cutshort/Internshala `extra` is a STRUCTURED field -- a work-function or a
    # skills list -- so a non-tech word in it really does describe the job and is allowed
    # to veto. That is the opposite of jobspy's free JD prose.
    extra_is_prose = False

    def __init__(self, sources: Optional[list] = None, fresh: bool = True,
                 max_targets: Optional[int] = None, detail_budget: Optional[int] = None):
        # The queue is shared with every other listing source, so this is not cosmetic: it is
        # the filter that keeps this adapter inside its own three platforms. See fetch().
        self.sources = list(sources) if sources else list(SRC_DOMAIN)
        self.fresh = fresh
        self.max_targets = int(max_targets if max_targets is not None
                               else _cfg("NICHE_MAX_TARGETS_PER_TICK", 8))
        self.detail_budget = int(detail_budget if detail_budget is not None
                                 else _cfg("NICHE_CUTSHORT_DETAIL_PER_TICK", 3))
        # Filled by fetch(), applied by commit() -- see commit() for why the split exists.
        self._pending_seen = []
        self._pending_results = []
        self._pending_resolved = []

    # ------------------------------------------------------------------ fetch

    def fetch(self) -> List[RawJob]:
        from src.registry import listings
        from src.sources import niche as ns

        # Idempotent: INSERT OR IGNORE, so it costs nothing on a warm queue and picks up any
        # slug added since the last boot without touching live polling state.
        if listings.count_targets("unstop") + listings.count_targets("internshala") == 0:
            listings.seed_targets(ns.seed_specs())

        # ALWAYS filtered to this adapter's own platforms. `listing_targets` is shared with
        # JobSpy (and, later, the browser sources), and an unfiltered drain takes whatever is
        # due -- then fails on it, and marks it failed. Measured 2026-08-06: 43 x
        # `ValueError: unknown listing source: 'jobspy'`, with 23 jobspy rows backed off by an
        # adapter that cannot fetch them. Latent in production only because no jobspy targets
        # were seeded there yet.
        due = listings.get_due_targets(self.max_targets, source=self.sources)
        session = ns._session()
        out, attempted, ok_count = [], 0, 0
        per_source = {}

        for target in due:
            attempted += 1
            src, kind = target["source"], target["kind"]
            t0 = time.perf_counter()
            try:
                rows, deferred, meta = ns.fetch_target(
                    session, target, lambda hs, s=src: listings.filter_new(s, hs))
            except Exception as e:
                logger.exception("Niche target failed", extra={
                    "event": "niche_target_failed", "service": "Niche", "source": src,
                    "target": target["id"], "error_type": type(e).__name__,
                    "error": str(e)[:200]})
                # Classified, not collapsed: a fetcher that raised a timeout must cost this
                # target one cycle, while one that raised on a shape change must cost it a day.
                # See src/registry/pacing.py for what a single boolean here cost Indeed.
                self._pending_results.append({
                    "target": target,
                    "outcome": pacing.outcome_for_verdict(verdict_for_exception(e))})
                continue

            if not meta.get("ok"):
                outcome = meta.get("outcome") or pacing.TRANSPORT
                self._pending_results.append({"target": target, "outcome": outcome})
                metrics.record_target_poll("niche", SRC_DOMAIN.get(src, src), outcome)
                continue
            ok_count += 1

            # Two-step rows are recorded immediately: nothing is being ingested for them yet,
            # so there is no ordering hazard, and recording them is what stops the same
            # listing being re-queued on every single tick.
            if deferred:
                listings.mark_seen(src, deferred, resolved=False)

            for r in rows:
                job = self._to_raw(r, src)
                if job is not None:
                    out.append(job)
                    self._pending_seen.append((src, r["url_hash"], r["url"]))

            self._pending_results.append({
                "target": target, "outcome": pacing.OK, "rows_seen": meta.get("rows_seen", 0),
                "new_rows": meta.get("new_rows", 0), "exhausted": meta.get("exhausted", False)})

            # A full slate means the listing continues past this page, so make sure the next
            # one exists. Depth is discovered rather than configured.
            if meta.get("full_slate"):
                listings.ensure_next_page(
                    dict(target, floor_tier=ns.floor_tier_for(src, kind, int(target["page"]) + 1)),
                    ns.max_pages_for(src, kind))

            agg = per_source.setdefault(src, {"targets": 0, "rows": 0, "new": 0})
            agg["targets"] += 1
            agg["rows"] += meta.get("rows_seen", 0)
            agg["new"] += meta.get("new_rows", 0)
            # `empty` and `ok` are different health states: a target that answered with zero NEW
            # rows is working correctly and being correctly de-prioritised by the tier policy,
            # while zero rows SEEN means the page itself gave us nothing.
            metrics.record_target_poll(
                "niche", SRC_DOMAIN.get(src, src),
                "ok" if meta.get("rows_seen", 0) else "empty")
            logger.debug("Niche target complete", extra={
                "event": "niche_target_complete", "service": "Niche", "source": src,
                "target": target["id"], "rows_seen": meta.get("rows_seen", 0),
                "new_rows": meta.get("new_rows", 0),
                "fetch_ms": int((time.perf_counter() - t0) * 1000)})

        out.extend(self._resolve_deferred(session, listings, ns))

        total_rows = total_new = 0
        for src, agg in per_source.items():
            metrics.record_listing_rows("niche", SRC_DOMAIN.get(src, src),
                                        agg["rows"], agg["new"])
            total_rows += agg["rows"]
            total_new += agg["new"]
        logger.info("Niche tick complete", extra={
            "event": "niche_tick_complete", "service": "Niche",
            "targets_due": len(due), "targets_ok": ok_count, "emitted": len(out),
            "rows_seen": total_rows, "rows_new": total_new, "per_source": per_source,
            "queue_active": listings.count_targets(active_only=True)})
        self._check_starvation(listings, total_rows, total_new)

        # Every target we tried failed -> a real run failure the circuit breaker can see.
        # An EMPTY queue is not a failure (nothing was due); only attempted-and-all-failed is.
        if attempted and not ok_count:
            raise RuntimeError(f"all {attempted} niche targets failed this tick")
        return out

    # ------------------------------------------------------------------ helpers

    def _check_starvation(self, listings, rows_seen, new_rows):
        """Warn when the tier is reading listings but never finding anything new.

        This is the one way the seen-cache can fail invisibly: if it wrongly answers "already
        seen", every fetch still succeeds, nothing errors, no board is marked down, and the
        feed just quietly stops producing. `source_zero_fetch` cannot catch it either, because
        rows ARE being fetched. So the streak is tracked in SQLite across ticks and warned on
        once it is long enough to be implausible rather than merely quiet.
        """
        streak = listings.note_tick_yield(rows_seen, new_rows)
        threshold = int(_cfg("NICHE_ZERO_NEW_ALERT_TICKS", 120))
        # `== threshold`, not `>=`: fire ONCE when the streak crosses, not on every tick after.
        if streak and streak == threshold:
            hours = streak * float(_cfg("NICHE_TICK_MINUTES", 2.0)) / 60.0
            logger.warning("Listing tier has produced nothing new for many ticks", extra={
                "event": "listing_starvation_suspected", "service": "Niche",
                "consecutive_zero_new_ticks": streak, "rows_seen_this_tick": rows_seen,
                "hours": round(hours, 1),
                "hint": "listings are being read but nothing is new -- suspect the seen-cache"})
            try_admin_alert(lambda c: c.send_listing_starvation_alert(streak, rows_seen, hours))

    def _resolve_deferred(self, session, listings, ns):
        """Spend this tick's detail budget on listings whose date we still do not have."""
        if self.detail_budget <= 0:
            return []
        rows, resolved = ns.resolve_cutshort_dates(session, self.detail_budget)
        out = []
        for r in rows:
            job = self._to_raw(r, "cutshort")
            if job is not None:
                out.append(job)
        self._pending_resolved.extend(resolved)
        return out

    def _to_raw(self, r, src) -> Optional[RawJob]:
        from src.sources.niche import SRC_DOMAIN, _pub_precise
        url = (r.get("url") or "").strip()
        title = (r.get("title") or "").strip()
        if not url or not title:
            return None
        tag = r.get("src", src)
        # See the same guard in adapters/jobspy.py: the India-native tier is exempt from the
        # positive `is_india` gate, so it needs the negative one.
        from src.pipeline.categorize import is_foreign
        loc = r.get("location") or "India"
        if is_foreign(loc):
            metrics.errors_total.labels("NicheAdapter", "foreign_location").inc()
            return None
        published, published_precision = _pub_precise(r.get("published"))
        return RawJob(
            title=title,
            url=url,
            company=(r.get("company") or "").strip(),
            location=loc,
            # A fetcher may KNOW the employment type from context the title does not carry --
            # everything under Internshala's /internships/ tree is an internship even when the
            # title reads "Android App Development".
            job_type=r.get("job_type") or "Full-time",
            published=published,
            # Unstop states an exact stamp, Cutshort an ISO datetime, Internshala
            # "3 days ago" -- and the last one parses to today's time of day, which is
            # ours and not the board's. See src/pipeline/precision.py.
            published_precision=published_precision,
            experience=r.get("exp"),
            # A niche board states the requirement on the card itself (Internshala's chip,
            # Unstop's field), so a value here is the board's own structured claim.
            experience_source=("structured" if r.get("exp") else None),
            source=SRC_DOMAIN.get(tag, tag),
            source_tag=f"niche:{tag}",
            extra=(r.get("extra") or "")[:400],
        )

    # ------------------------------------------------------------------ commit

    def commit(self, stats=None):
        """Persist queue + cache state AFTER the pipeline has accepted this tick's rows.

        The split matters. If a URL were marked seen at fetch time and the ingest then failed,
        that job would be "already processed" forever without ever having been written --
        silently lost until the cache TTL expired days later. Deferring to here means a failed
        ingest simply leaves the targets due and the URLs unseen, so the next tick retries
        them. Best-effort: a failure here costs a duplicate fetch next tick, never a lost job,
        so it must not turn a successful ingest into a failed run.
        """
        from src.registry import listings
        try:
            by_source = {}
            for src, h, u in self._pending_seen:
                by_source.setdefault(src, []).append((h, u))
            for src, entries in by_source.items():
                listings.mark_seen(src, entries)
            if self._pending_resolved:
                listings.mark_resolved(self._pending_resolved)
            if self._pending_results:
                listings.record_target_results(self._pending_results)
        except Exception as e:
            logger.exception("Niche commit failed", extra={
                "event": "niche_commit_failed", "service": "Niche",
                "error_type": type(e).__name__, "error": str(e)[:200]})
        finally:
            self._pending_seen, self._pending_results, self._pending_resolved = [], [], []
