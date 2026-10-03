"""ATS adapter — serves DUE boards from the local SQLite polling engine (src/registry)
and fetches them CONCURRENTLY.

Boards are seeded externally (BigQuery -> Mongo catalog -> SQLite); this adapter just
reads the boards that are due (`get_due_boards`, capped so a run is bounded in
time+memory), fetches each in a thread pool (I/O-bound), applies the India filter, and
records the per-board outcome back to the registry so the backoff tiering can adapt.

ATS boards are GLOBAL, so the adapter applies the India filter itself (India-native
sources like niche/naukri/wellfound must NOT be filtered — their "Remote" is India-remote).
"""
import hashlib
import time
from typing import List, Optional

from src import metrics
from src.adapters.base import RawJob, describe_failure, failure_context
from src.registry.contracts import INDIA_CLASSIFICATION_VERSION


def _lever_paged(code):
    """Lever ("lv") pages one board-scan unit at a time, with the streamed India filter.

    The checks below compared against "le", which is not Lever's code, so Lever never used
    this path.  DISPATCH_LEVER_PAGED=0 keeps the old one-unit path exactly.
    """
    from src.config import Config
    return code == "lv" and bool(getattr(Config, "DISPATCH_LEVER_PAGED", True))


_BACKLOG_WARNING_INTERVAL_S = 60.0
_backlog_last_warning = {}


def _log_backlog(kind, registry, batch, taken, logger, *, now=None):
    """Report how much work was due against how much this tick could take.

    Without this line a saturated queue is invisible. `get_due_boards` caps its result at the
    batch size, so "exactly enough work" and "eight times more work than we can do" look
    identical to the caller. The ATS queue really was ~8x oversubscribed -- 37,863 boards
    seeded on the 3h `new` tier against a tick that could do 1,600/hour -- which is why every
    tick took a full batch and produced a CPU spike, and nothing in the logs said so.

    Under the continuous dispatcher every unit is one claimed board, so the caller passes
    ``batch=len(claimed)`` and a backlog is normal whenever more than one board is due.  The
    WARNING is therefore rate-limited per kind; repeats inside the interval log at DEBUG and
    the next WARNING reports how many were suppressed.

    Best-effort: an observability line must never be able to fail a run.
    """
    try:
        total_due = registry.count_due_boards(kind)
    except Exception:
        return
    behind = total_due > batch
    level = 30 if behind else 20                    # WARNING when behind, else INFO
    suppressed = 0
    if behind:
        now = time.time() if now is None else float(now)
        last, count = _backlog_last_warning.get(kind, (None, 0))
        if last is not None and now - last < _BACKLOG_WARNING_INTERVAL_S:
            _backlog_last_warning[kind] = (last, count + 1)
            level = 10
        else:
            _backlog_last_warning[kind] = (now, 0)
            suppressed = count
    logger.log(
        level,
        "Board tick backlog" if behind else "Board tick",
        extra={"event": "board_tick_backlog", "service": "Registry", "kind": kind,
               "due_total": total_due, "batch": batch, "taken": taken,
               "backlog": max(0, total_due - batch),
               "suppressed_since_last_warning": suppressed,
               "status": "behind" if behind else "keeping_up"})


class AtsAdapter:
    name = "ats"
    needs_enrichment = False
    # ATS boards are GLOBAL, so this adapter filters to India + tech ITSELF, before the
    # pipeline. It therefore owns its own `raw_items_seen` accounting (see record_gate below);
    # the orchestrator must not also count `fetched` as "read", or the two would double.
    applies_gate = True

    def __init__(self, max_boards: Optional[int] = None, *, claimed_boards=None,
                 claim_owner: Optional[str] = None, drain_details: bool = True,
                 claimed_scan_work=None):
        self.max_boards = max_boards
        self.claimed_boards = list(claimed_boards) if claimed_boards is not None else None
        self.claim_owner = claim_owner
        self.drain_details = bool(drain_details)
        self.claimed_scan_work = claimed_scan_work
        self._pending_results = []
        self.run_failure = {}

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context, logger
        from src.registry import boards as registry
        from src.sources.ats import FETCHERS, ATS_SOURCE, OFFSET_PAGED
        from src.pipeline.location_contract import parse_location
        from src.pipeline.identity import native_key
        from src.pipeline.freshness import (evaluate as evaluate_freshness,
                                            precision_from_source_value)
        from src.sources.ats import _epoch_or_iso

        def _to_raw_job(j, board, company):
            title = str(j.get("title") or "").strip()
            loc = str(j.get("location") or "").strip()
            published = j.get("published")
            if published is not None and not hasattr(published, "timestamp"):
                published = _epoch_or_iso(published)
            code = (board.get("id") or "").split(":", 1)[0]
            posted_value = j.get("source_posted_value")
            precision = j.get("publication_precision")
            if not precision and posted_value is not None:
                precision = precision_from_source_value(posted_value)
            return RawJob(
                title=title, url=j.get("url") or "",
                company=company or board.get("company_name") or "",
                location=loc, job_type=j.get("job_type"), published=published,
                experience=j.get("experience"), experience_raw=j.get("experience_raw"),
                experience_source=j.get("experience_source"),
                source=ATS_SOURCE.get(code, code),
                source_tag=board.get("board_url") or f"ats:{code}",
                role_evidence_raw=(j.get("role_evidence_raw") or "")[:8000],
                role_evidence_source=j.get("role_evidence_source"),
                role_evidence_unavailable_reason=j.get("role_evidence_unavailable_reason"),
                raw_title=title, raw_location=loc, location_source="source",
                structured_places=j.get("structured_places"), work_mode=j.get("work_mode"),
                remote_scope=j.get("remote_scope"),
                allowed_country_codes=j.get("allowed_country_codes"),
                india_context=bool(j.get("india_context")),
                source_listing_id=(str(j.get("id")) if j.get("id") is not None else None),
                source_account_id=f"{code}:{board.get('slug', '')}", identity_required=True,
                canonical_apply_url=j.get("canonical_apply_url"),
                employer_requisition_id=j.get("employer_requisition_id"),
                source_posted_value=(str(j.get("source_posted_value"))
                                     if j.get("source_posted_value") is not None else None),
                publication_precision=precision,
                publication_provenance=j.get("publication_provenance"),
                retrieval_target_id=str(board.get("id") or f"{code}:{board.get('slug', '')}"),
                retrieval_query=board.get("slug"), retrieval_query_kind="board_feed",
                retrieval_vocabulary_version="ats-board-catalog/v1",
            )

        # `is not None`, not `or`: max_boards=0 means "fetch no boards" but fell through to
        # the full 800 -- the opposite of what the caller asked for.
        limit = (self.max_boards if self.max_boards is not None
                 else getattr(Config, "ATS_MAX_BOARDS_PER_RUN", 80))
        due = ([self.claimed_scan_work["board"]] if self.claimed_scan_work is not None else
               self.claimed_boards if self.claimed_boards is not None else
               registry.claim_due_boards("ats", limit=limit, owner=self.claim_owner)
               if self.claim_owner else registry.get_due_boards("ats", limit=limit))
        # A dispatcher unit carries the boards it claimed; the per-run cap does not apply.
        dispatched = self.claimed_scan_work is not None or self.claimed_boards is not None
        _log_backlog("ats", registry, len(due) if dispatched else limit, len(due), logger)
        if not due:
            return []

        def _fetch_board(b):
            # WHOLE body guarded, not just the fetcher call. `list(ex.map(...))` below
            # re-raises the first worker exception, which would discard EVERY board's jobs
            # AND skip record_board_results() -- losing the entire run's polling state over
            # one malformed posting. Fail-open per board is guardrail #2. This matters more
            # as the catalog grows across platforms: a new ATS returning an unexpected shape
            # must cost one board, never the run.
            try:
                return _fetch_board_inner(b)
            except Exception as exc:
                logger.warning("ats board fetch failed", extra={
                    "service": "AtsAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_id": str(b.get("id", ""))[:120]}, exc_info=True)
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": "failed", "failure_kind": "schema", "ok": False,
                        "error_type": type(exc).__name__, "error": str(exc)[:200]}

        def _fetch_board_inner(b):
            # id is canonical "{code}:{slug}" (e.g. "gh:stripe") -> code selects the fetcher
            code = (b.get("id") or "").split(":", 1)[0]
            fetcher = FETCHERS.get(code)
            if not fetcher:
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": "failed", "failure_kind": "configuration", "ok": False}
            old_etag = b.get("etag")
            stream_counts = {"seen": 0, "not_india": 0}
            def _retain_streamed(job):
                """Discard foreign heavy-provider rows while their source object is current."""
                stream_counts["seen"] += 1
                facts = parse_location(
                    job.get("location"), structured_places=job.get("structured_places"),
                    work_mode=job.get("work_mode"), remote_scope=job.get("remote_scope"),
                    india_context=bool(job.get("india_context")), location_source="listing",
                )
                if facts.india_eligibility == "ineligible":
                    stream_counts["not_india"] += 1
                    return False
                return True

            try:
                if self.claimed_scan_work is not None and _lever_paged(code):
                    continuation = self.claimed_scan_work.get("continuation") or {}
                    res = fetcher(
                        b["slug"], etag=continuation.get("etag") or old_etag,
                        retain=_retain_streamed,
                        start_offset=int(continuation.get("offset") or 0),
                        page_size=continuation.get("page_size"), max_pages=1)
                elif self.claimed_scan_work is not None and code in OFFSET_PAGED:
                    continuation = self.claimed_scan_work.get("continuation") or {}
                    res = fetcher(
                        b["slug"], etag=continuation.get("etag") or old_etag,
                        start_offset=int(continuation.get("offset") or 0),
                        max_pages_override=1,
                        known_total=continuation.get("reported_total"))
                elif code == "as" or _lever_paged(code):
                    res = fetcher(b["slug"], etag=old_etag, retain=_retain_streamed)
                else:
                    res = fetcher(b["slug"], etag=old_etag)
            except Exception as exc:
                logger.warning("ats board fetcher raised", extra={
                    "service": "AtsAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_id": str(b.get("id", ""))[:120],
                    "error_type": type(exc).__name__, "error": str(exc)[:200]})
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": "failed", "failure_kind": "transient", "ok": False,
                        "error_type": type(exc).__name__, "error": str(exc)[:200]}
            if not res:   # fetcher returns None when the board is gone / API shape is wrong
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": "failed", "failure_kind": "transient", "ok": False}
            company, jobs, new_etag = res
            outcome = getattr(res, "outcome", "changed")
            failure_kind = getattr(res, "failure_kind", None)
            retry_after_at = getattr(res, "retry_after_at", None)
            source_metadata = getattr(res, "metadata", None) or {}
            validator_scope = f"{code}:listing:v2"
            classification_version = INDIA_CLASSIFICATION_VERSION
            if outcome == "not_modified":
                # A validator from an unknown contract or a row without a prior complete
                # snapshot cannot establish unchanged state. Clear it and require a full read.
                snapshot_known = b.get("last_success_at") is not None
                scope_matches = b.get("validator_scope") == validator_scope
                classification_matches = b.get("classification_version") == classification_version
                if (not old_etag or not snapshot_known or not scope_matches or
                        not classification_matches):
                    return {"board": b, "raws": [], "india_count": 0, "total": 0,
                            "outcome": "failed", "failure_kind": "schema", "ok": False,
                            "etag": "", "validator_scope": validator_scope,
                            "classification_version": classification_version}
                return {"board": b, "raws": [],
                        "india_count": int(b.get("india_count") or 0),
                        "total": int(b.get("total_count") or 0), "ok": True,
                        "outcome": "not_modified", "etag_changed": False,
                        "etag": new_etag, "validator_scope": validator_scope,
                        "classification_version": classification_version}
            if outcome == "failed":
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": outcome, "failure_kind": failure_kind or "unknown",
                        "retry_after_at": retry_after_at, "ok": False,
                        "validator_scope": validator_scope}

            snapshot_fingerprint = hashlib.sha256(
                "\n".join(sorted(str(job.get("url") or job.get("id") or "")
                                 for job in jobs)).encode("utf-8")
            ).hexdigest()
            # Non-conditional vendors still get a cheap dormant probe: after downloading the
            # list, an unchanged stable-ID fingerprint skips job normalization/pipeline work.
            # Conditional vendors normally take the earlier 304 path.
            if (self.claimed_scan_work is None and b.get("poll_tier") == "dormant" and
                    b.get("snapshot_fingerprint") == snapshot_fingerprint and
                    b.get("classification_version") == classification_version):
                return {"board": b, "raws": [],
                        "india_count": int(b.get("india_count") or 0),
                        "total": int(b.get("total_count") or 0), "ok": True,
                        "outcome": "not_modified", "etag_changed": False,
                        "etag": new_etag, "validator_scope": validator_scope,
                        "classification_version": classification_version,
                        "snapshot_fingerprint": snapshot_fingerprint}

            raws, detail_debts, seen, tech_count = [], [], set(), 0
            newest_pub = None
            # Gate accounting. `is_india` rejects the overwhelming majority of every board
            # (a US-heavy Greenhouse board can be 100% not_india) and used to be counted
            # nowhere -- `fetched` starts AFTER it, so the funnel began mid-way.
            #
            # There WAS a second gate here, `classify_category`, dropping any India role that
            # was not one of eight tech buckets. Measured 2026-09-03 it was rejecting 367,113
            # India roles -- 58% of every India role these boards post. Company boards carry
            # sales, HR, finance and operations alongside engineering, and the bot now targets
            # on the user's ideal-role vector, so filtering them out here was deleting the
            # supply that makes non-tech users servable at all. Removed 2026-09-04.
            n_seen = stream_counts["seen"]
            n_not_india = stream_counts["not_india"]
            for j in jobs:
                url = j.get("url")
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                if not url or not title or url in seen:
                    continue
                if not stream_counts["seen"]:
                    n_seen += 1
                location_facts = parse_location(
                    j.get("location"), structured_places=j.get("structured_places"),
                    work_mode=j.get("work_mode"), remote_scope=j.get("remote_scope"),
                    india_context=bool(j.get("india_context")), location_source="listing",
                )
                if location_facts.india_eligibility == "ineligible":
                    if not stream_counts["seen"]:
                        n_not_india += 1
                    continue
                seen.add(url)
                if location_facts.india_eligibility == "eligible":
                    tech_count += 1

                pub = j.get("published")
                if pub:
                    try:
                        pub_epoch = int(pub.timestamp())
                        if newest_pub is None or pub_epoch > newest_pub:
                            newest_pub = pub_epoch
                    except Exception:
                        pass

                raw = _to_raw_job(j, b, company)
                detail_spec = j.get("_detail_spec")
                if detail_spec:
                    freshness = evaluate_freshness(raw)
                    # A platform whose list has no date learns it from the detail (decided
                    # 2026-10-03; Workday already works this way). Such an India row buys ONE
                    # detail request: the work is keyed by the listing, so it is not bought
                    # again. `stale_hint` is the list saying the row is clearly old (a
                    # "3 weeks ago" label), which saves that request.
                    awaits_date = (bool(detail_spec.get("date_from_detail")) and
                                   j.get("published") is None and
                                   not detail_spec.get("stale_hint"))
                    if (location_facts.india_eligibility != "eligible" or
                            not raw.source_listing_id or
                            (freshness.decision != "fresh" and not awaits_date)):
                        continue
                    deadline = freshness.deliverable_until
                    if deadline is None and awaits_date:
                        # No date yet, so no real boundary. If the row is fresh at all, its
                        # window ends within 48 hours; after that a request could only
                        # confirm a stale row, so the retries must stop there too.
                        from datetime import datetime, timedelta, timezone
                        deadline = datetime.now(timezone.utc) + timedelta(hours=48)
                    detail_debts.append({"job": j, "board": b, "company": company,
                                         "detail_spec": detail_spec,
                                         "deliverable_until": deadline.isoformat()
                                         if deadline else None})
                else:
                    raws.append(raw)

            # Fail-open (guardrail #2): metrics must never cost a board its jobs.
            metrics.record_gate("ats", ATS_SOURCE.get(code, code),
                                seen=n_seen, not_india=n_not_india)

            # Tech-heavy heuristic: ≥30% of board's jobs are tech AND ≥5 tech jobs
            total_jobs = int(source_metadata.get("visited_rows") or
                             stream_counts["seen"] or len(jobs))
            tech_heavy = (total_jobs >= 5 and tech_count >= 5
                          and (tech_count / max(total_jobs, 1)) >= 0.30)

            final_outcome = (outcome if outcome == "partial" else
                             "empty" if not total_jobs else "changed")
            result = {"board": b, "raws": raws, "detail_debts": detail_debts,
                    "india_count": tech_count, "total": total_jobs,
                    "ok": final_outcome != "partial", "outcome": final_outcome,
                    "partial": final_outcome == "partial",
                    "failure_kind": failure_kind if final_outcome == "partial" else None,
                    "last_india_seen": newest_pub,
                    "tech_heavy": tech_heavy, "etag_changed": True,
                    "etag": new_etag, "validator_scope": validator_scope,
                    "classification_version": classification_version,
                    "snapshot_fingerprint": snapshot_fingerprint}
            if self.claimed_scan_work is not None:
                result["page_rows"] = int(source_metadata.get("visited_rows") or len(jobs))
                result["snapshot_members"] = [
                    job.get("url") or job.get("id") for job in jobs
                    if job.get("url") or job.get("id")]
                reported_total = int(source_metadata.get("reported_total") or 0)
                if code in OFFSET_PAGED:
                    result["total"] = reported_total
                else:
                    # Lever does not publish a total.  A zero here tells the generation
                    # finalizer to use its accumulated rows_seen instead of one page's size.
                    result["total"] = 0
                next_offset = source_metadata.get("next_offset")
                if next_offset is not None:
                    result["next_continuation"] = {
                        "offset": int(next_offset),
                        "etag": (source_metadata.get("etag") or new_etag or
                                 (self.claimed_scan_work.get("continuation") or {}).get("etag")),
                    }
                    if _lever_paged(code):
                        result["next_continuation"]["page_size"] = int(
                            source_metadata.get("next_page_size") or 250)
                    if code in OFFSET_PAGED:
                        result["next_continuation"]["reported_total"] = reported_total
                carried_etag = ((self.claimed_scan_work.get("continuation") or {}).get("etag")
                                if self.claimed_scan_work else None)
                result["etag"] = new_etag or carried_etag
            if source_metadata.get("frontier_complete"):
                result["zappy_frontier_ms"] = source_metadata.get("zappy_frontier_ms")
                result["zappy_frontier_id"] = source_metadata.get("zappy_frontier_id")
            return result

        # Fallback matches Config. It used to read 32 -- the pre-redesign value -- which is
        # unreachable (Config always defines the attribute) but told every reader the pool was
        # four times its real width. Same for the 800 above.
        # The process-wide dispatcher owns network concurrency.  Creating another pool here
        # multiplies the configured ceiling and makes one slow batch hold unrelated work.
        results = [in_current_context(_fetch_board)(board) for board in due]
        self.run_outcome = ("degraded" if any(
            result.get("outcome") in {"failed", "partial"} for result in results)
            else "success")
        self.run_failure = failure_context(results)

        from src.registry import detail_work
        from src.database.db import Database
        candidates = []
        for result in results:
            for debt in result.get("detail_debts", []):
                job, board = debt["job"], debt["board"]
                code = (board.get("id") or "").split(":", 1)[0]
                account = f"{code}:{board.get('slug', '')}"
                listing_key = native_key(ATS_SOURCE.get(code, code), account, job.get("id"))
                fingerprint = hashlib.sha256(
                    repr((job.get("title"), job.get("location"), job.get("published"),
                          job.get("job_type"))).encode("utf-8")
                ).hexdigest()
                candidates.append({
                    "source_listing_key": listing_key,
                    "source": ATS_SOURCE.get(code, code),
                    "source_account_id": account,
                    "source_listing_id": str(job.get("id")),
                    "raw_title": job.get("title"), "raw_location": job.get("location"),
                    "raw_job_type": job.get("job_type"), "work_mode": job.get("work_mode"),
                    "source_posted_value": job.get("source_posted_value"),
                    "raw_url": job.get("url"),
                    "fingerprint": fingerprint, "debt": debt,
                })
        try:
            needed = Database().filter_detail_candidates(candidates)
        except Exception:
            logger.exception("ATS detail novelty lookup failed open", extra={
                "event": "ats_detail_novelty_failed", "service": "AtsAdapter"})
            needed = {item["source_listing_key"] for item in candidates}
        for item in candidates:
            if item["source_listing_key"] in needed:
                detail_work.enqueue("ats", item["source_listing_key"],
                                    item["fingerprint"], item["debt"])

        out, seen = [], set()
        for r in results:
            for rj in r["raws"]:
                if rj.url in seen:
                    continue
                seen.add(rj.url)
                out.append(rj)
        # Compatibility drain until Phase 4's shared dispatcher owns these units.  It is
        # bounded, durable, and item-isolated: a failed detail is retried without blocking the
        # other listings in its discovery batch.
        from datetime import datetime, timezone
        from src.sources.ats import fetch_ats_detail
        detail_limit = (int(getattr(Config, "ATS_DETAIL_UNITS_PER_TICK", 80))
                        if self.drain_details else 0)
        for work in detail_work.claim("ats", detail_limit):
            payload = work["payload"]
            boundary = _epoch_or_iso(payload.get("deliverable_until"))
            if boundary is not None and datetime.now(timezone.utc) > boundary:
                detail_work.settle(work["work_key"], "freshness_expired")
                continue
            update, status = fetch_ats_detail(payload.get("detail_spec") or {})
            if status == "retry":
                detail_work.retry(work["work_key"], error="detail_fetch_failed")
                continue
            if status == "permanent":
                detail_work.settle(work["work_key"], "permanent_failure")
                continue
            job = dict(payload.get("job") or {})
            job.update(update or {})
            raw = _to_raw_job(job, payload.get("board") or {}, payload.get("company"))
            if raw.url and raw.title:
                out.append(raw)
            detail_work.settle(work["work_key"],
                               "complete" if (update or {}).get("role_evidence_raw")
                               else "complete_empty")
        # one batched write back to the registry (tiering/backoff) -- never per-thread.
        if self.claim_owner or self.claimed_boards is not None or self.claimed_scan_work is not None:
            self._pending_results.extend(results)
        else:
            registry.record_board_results("ats", results)
        return out

    def commit(self, stats=None):
        from src.registry import boards as registry
        try:
            if self.claimed_scan_work is not None and self._pending_results:
                from src.registry import board_scans
                result = self._pending_results[0]
                if result.get("outcome") in {"failed", "partial"}:
                    board_scans.retry(
                        self.claimed_scan_work["work_id"], owner=self.claim_owner,
                        failure_kind=result.get("failure_kind") or "transient",
                        error=describe_failure(failure_context([result])))
                else:
                    board_scans.complete(
                        self.claimed_scan_work["work_id"], owner=self.claim_owner,
                        result=result,
                        next_continuation=result.get("next_continuation"))
            elif self._pending_results:
                registry.record_board_results("ats", self._pending_results)
        finally:
            self._pending_results = []
