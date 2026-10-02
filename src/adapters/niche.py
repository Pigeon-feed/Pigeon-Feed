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
# Module-level: the metrics call sites need it too, not just _to_raw. Maps the internal tag
# (unstop/cutshort/internshala) to the domain the ingest metrics and Mongo already use, so a
# vendor reads identically on every panel instead of appearing as three different names.
from src.sources.niche import SRC_DOMAIN


def _cfg(name, default):
    return getattr(Config, name, default)


class NicheAdapter:
    name = "niche"
    needs_enrichment = False
    # These platforms carry no category filter of their own -- Unstop's API ignores
    # category=, specialization= and course=, and the fetcher applies none -- so intake is
    # mixed by construction. That used to matter because a classifier had to judge each row;
    # it no longer does. Mixed intake is now the point: the bot targets on the user's
    # ideal-role vector, so a telecalling or personal-assistant role is supply for somebody
    # rather than noise to drop.

    def __init__(self, sources: Optional[list] = None, fresh: bool = True,
                 max_targets: Optional[int] = None, detail_budget: Optional[int] = None, *,
                 claimed_targets=None, claim_owner: Optional[str] = None,
                 claimed_scan_work=None):
        # The queue is shared with every other listing source, so this is not cosmetic: it is
        # the filter that keeps this adapter inside its own three platforms. See fetch().
        self.sources = list(sources) if sources else list(SRC_DOMAIN)
        self.fresh = fresh
        self.max_targets = int(max_targets if max_targets is not None
                               else _cfg("NICHE_MAX_TARGETS_PER_TICK", 8))
        self.detail_budget = int(detail_budget if detail_budget is not None
                                 else _cfg("NICHE_CUTSHORT_DETAIL_PER_TICK", 3))
        self.claimed_targets = (list(claimed_targets)
                                if claimed_targets is not None else None)
        self.claim_owner = claim_owner
        self.claimed_scan_work = claimed_scan_work
        # Filled by fetch(), applied by commit() -- see commit() for why the split exists.
        self._pending_seen = []
        self._pending_results = []
        self._pending_resolved = []
        self._pending_scan = []
        self.run_outcome = "success"

    # ------------------------------------------------------------------ fetch

    def fetch(self) -> List[RawJob]:
        from src.registry import listings
        from src.sources import niche as ns

        # ALWAYS filtered to this adapter's own platforms. `listing_targets` is shared with
        # JobSpy (and, later, the browser sources), and an unfiltered drain takes whatever is
        # due -- then fails on it, and marks it failed. Measured 2026-08-06: 43 x
        # `ValueError: unknown listing source: 'jobspy'`, with 23 jobspy rows backed off by an
        # adapter that cannot fetch them. Latent in production only because no jobspy targets
        # were seeded there yet.
        selector = listings.claim_due_targets if self.claim_owner else listings.get_due_targets
        selector_kwargs = {"owner": self.claim_owner} if self.claim_owner else {}
        if self.claimed_scan_work is not None:
            scan_item = self.claimed_scan_work
            continuation = dict(scan_item.get("continuation") or {})
            due = [dict(scan_item, id=scan_item["root_target_id"],
                        page=int(continuation.get("page") or 1),
                        _scan_work_id=scan_item["work_id"])]
        else:
            due = self.claimed_targets if self.claimed_targets is not None else selector(
            self.max_targets, source=self.sources, **selector_kwargs,
            # This is one adapter but three independent vendors. A Cutshort outage must not
            # consume all eight bounded slots and hide healthy Unstop/Internshala supply.
            fair_by_source=True,
            # Never consume the adapter's only slot with discovery. Production has eight;
            # one-slot diagnostic/test ticks retain an established-work lane.
            probe_reserve=min(int(_cfg("NICHE_PROBE_TARGETS_PER_TICK", 1)),
                              max(0, self.max_targets - 1)))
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
                if target.get("_scan_work_id"):
                    from src.registry import scans
                    scans.retry(target["_scan_work_id"], owner=self.claim_owner,
                                error=type(e).__name__, failure_kind="transient")
                else:
                    self._pending_results.append({"target": target, "outcome": "failed",
                                                  "failure_kind": "transient"})
                continue

            if not meta.get("ok"):
                failure_kind = ("schema" if meta.get("outcome") in {
                    "schema", "terminal_400"} else "capacity" if
                    meta.get("outcome") == "response_too_large" else "transient")
                if target.get("_scan_work_id"):
                    from src.registry import scans
                    scans.retry(target["_scan_work_id"], owner=self.claim_owner,
                                error="provider_fetch_failed",
                                failure_kind=failure_kind,
                                retry_after_at=meta.get("retry_after_at"))
                else:
                    self._pending_results.append({"target": target, "outcome": "failed",
                                                  "failure_kind": failure_kind})
                metrics.record_target_poll("niche", SRC_DOMAIN.get(src, src), "error")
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

            result = {
                "target": target,
                "outcome": "empty" if not meta.get("rows_seen", 0) else "changed",
                "ok": True, "rows_seen": meta.get("rows_seen", 0),
                "new_rows": meta.get("new_rows", 0), "exhausted": meta.get("exhausted", False)}
            if target.get("_scan_work_id"):
                next_page = int(target.get("page") or 1) + 1
                continuation = ({"page": next_page, "cursor": None, "offset": 0,
                                 "old_page_streak": 0}
                                if meta.get("full_slate") and
                                next_page <= ns.max_pages_for(src, kind) else None)
                self._pending_scan.append((target["_scan_work_id"], result, continuation,
                                           "provider_terminal" if continuation is None else None))
            else:
                self._pending_results.append(result)

            # A full slate means the listing continues past this page, so make sure the next
            # one exists. Depth is discovered rather than configured.
            if meta.get("full_slate") and not target.get("_scan_work_id"):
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

        # A provider-local failure cannot trip the shared adapter breaker. Persist the target
        # outcomes in commit() and expose a degraded run to the orchestrator instead.
        self.run_outcome = ("degraded" if attempted and ok_count < attempted else "success")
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
        hours = listings.hours_without_new(rows_seen, new_rows)
        threshold = float(_cfg("NICHE_ZERO_NEW_ALERT_HOURS", 6))
        # Judged by elapsed time, not page count (one dispatcher unit is one page; deep pages of
        # a scan are all already seen). Fires ONCE per episode, not on every page after.
        if (streak and int(rows_seen or 0) > 0 and hours >= threshold
                and listings.claim_starvation_alert()):
            logger.warning("Listing tier has produced nothing new for many ticks", extra={
                "event": "listing_starvation_suspected", "service": "Niche",
                "consecutive_zero_new_ticks": streak, "rows_seen_this_tick": rows_seen,
                "hours": round(hours, 1),
                "hint": "listings are being read but nothing is new -- suspect the seen-cache"})
            try_admin_alert(lambda c: c.send_listing_starvation_alert(streak, rows_seen, hours))

    def _resolve_deferred(self, session, listings, ns):
        """Retire the obsolete Cutshort detail queue without issuing detail requests."""
        listings.discard_unresolved_source("cutshort")
        return []

    def _to_raw(self, r, src) -> Optional[RawJob]:
        from src.sources.niche import SRC_DOMAIN, _pub
        url = (r.get("url") or "").strip()
        title = (r.get("title") or "").strip()
        if not url or not title:
            return None
        tag = r.get("src", src)
        # See the same guard in adapters/jobspy.py: the India-native tier is exempt from the
        # positive `is_india` gate, so it needs the negative one.
        loc = r.get("location") or ""
        # `extra` is a discovery/search hint (Internshala and Cutshort populate it
        # with skill tags).  Skills are not evidence of day-to-day duties and made
        # unrelated occupations look applicable, so only source text explicitly
        # identified as role evidence may enter the occupation-card pipeline.
        evidence_raw = r.get("role_evidence_raw") or ""
        return RawJob(
            title=title,
            url=url,
            company=(r.get("company") or "").strip(),
            location=loc,
            # A fetcher may KNOW the employment type from context the title does not carry --
            # everything under Internshala's /internships/ tree is an internship even when the
            # title reads "Android App Development".
            job_type=r.get("job_type"),
            published=_pub(r.get("published")),
            experience=r.get("exp"),
            experience_raw=r.get("experience_raw") or r.get("exp"),
            # A niche board states the requirement on the card itself (Internshala's chip,
            # Unstop's field), so a value here is the board's own structured claim.
            experience_source=(r.get("experience_source") or
                               ("structured_numeric" if r.get("exp") else None)),
            source=SRC_DOMAIN.get(tag, tag),
            source_tag=f"niche:{tag}",
            extra=(r.get("extra") or "")[:400],
            role_evidence_raw=str(evidence_raw)[:8000],
            role_evidence_kind=(r.get("role_evidence_kind") or "description"),
            role_evidence_source=(r.get("role_evidence_source") or
                                  (f"{tag}_description" if evidence_raw else None)),
            raw_title=title, raw_location=r.get("location"), location_source="source",
            work_mode=r.get("work_mode"), remote_scope=r.get("remote_scope"),
            structured_places=r.get("structured_places"),
            india_context=bool(r.get("india_context", True)),
            source_listing_id=(str(r.get("id")) if r.get("id") is not None else None),
            source_account_id=tag, identity_required=True,
            source_posted_value=(str(r.get("source_posted_value"))
                                 if r.get("source_posted_value") is not None else None),
            source_created_at=r.get("source_created_at"),
            source_refreshed_at=r.get("source_refreshed_at"),
            publication_precision=("exact" if tag in {"internshala", "cutshort"} else
                                   r.get("publication_precision") or "unknown"),
            publication_provenance=("internshala.url_epoch" if tag == "internshala" else
                                    "cutshort.object_id" if tag == "cutshort" else
                                    r.get("publication_provenance")),
            retrieval_target_id=r.get("_retrieval_target_id"),
            retrieval_query=r.get("_retrieval_query"),
            retrieval_query_kind=r.get("_retrieval_query_kind"),
            retrieval_vocabulary_version=r.get("_retrieval_vocabulary_version"),
            retrieval_role_id=r.get("_retrieval_role_id"),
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
            if self._pending_scan:
                from src.registry import scans
                for work_id, result, continuation, terminal_reason in self._pending_scan:
                    scans.complete(
                        work_id, owner=self.claim_owner,
                        rows_seen=result.get("rows_seen", 0),
                        new_rows=result.get("new_rows", 0),
                        next_continuation=continuation,
                        terminal_reason=terminal_reason,
                    )
        except Exception as e:
            logger.exception("Niche commit failed", extra={
                "event": "niche_commit_failed", "service": "Niche",
                "error_type": type(e).__name__, "error": str(e)[:200]})
        finally:
            self._pending_seen, self._pending_results = [], []
            self._pending_resolved, self._pending_scan = [], []
