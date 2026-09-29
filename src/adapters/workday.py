"""Workday adapter — serves DUE boards from the local SQLite polling engine (src/registry)
and fetches them CONCURRENTLY via the public wday/cxs JSON API.

Boards are seeded externally (BigQuery -> Mongo catalog -> SQLite); this adapter reads
the due boards (capped), fetches each in a thread pool, applies the India filter, and
records the per-board outcome so the backoff tiering can adapt. Workday boards are GLOBAL,
so the India filter is applied here. 'Posted X Days Ago' -> real date.

curl_cffi sessions are not safe to share across threads, so each pool thread gets its own
(thread-local) session.
"""
import hashlib
import threading
from typing import List, Optional

from src import metrics
from src.adapters.base import RawJob, describe_failure, failure_context
from src.registry.contracts import INDIA_CLASSIFICATION_VERSION

_local = threading.local()


def _thread_session():
    """One curl_cffi session per pool thread (reused across that thread's boards)."""
    from src.sources.workday import _sess
    s = getattr(_local, "session", None)
    if s is None:
        s = _sess()
        _local.session = s
    return s


class WorkdayAdapter:
    name = "workday"
    needs_enrichment = False
    applies_gate = True     # global boards -> filters India + tech itself, owns raw_items_seen

    def __init__(self, max_boards: Optional[int] = None, pages: Optional[int] = None, *,
                 claimed_boards=None, claim_owner: Optional[str] = None,
                 drain_details: bool = True, claimed_scan_work=None):
        self.max_boards = max_boards
        self.pages = pages
        self.claimed_boards = list(claimed_boards) if claimed_boards is not None else None
        self.claim_owner = claim_owner
        self.drain_details = bool(drain_details)
        self.claimed_scan_work = claimed_scan_work
        self._pending_results = []
        self.run_failure = {}

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context, logger
        from src.registry import boards as registry
        from src.sources.workday import _fetch, fetch_workday_page
        from src.pipeline.location_contract import parse_location
        from src.pipeline.ghost import parse_relative_date

        # `is not None`, not `or`: max_boards=0 means "fetch no boards", not "use the default".
        limit = (self.max_boards if self.max_boards is not None
                 else getattr(Config, "WORKDAY_MAX_BOARDS_PER_RUN", 8))
        due = ([self.claimed_scan_work["board"]] if self.claimed_scan_work is not None else
               self.claimed_boards if self.claimed_boards is not None else
               registry.claim_due_boards("workday", limit=limit, owner=self.claim_owner)
               if self.claim_owner else registry.get_due_boards("workday", limit=limit))
        from src.adapters.ats import _log_backlog
        dispatched = self.claimed_scan_work is not None or self.claimed_boards is not None
        _log_backlog("workday", registry, len(due) if dispatched else limit, len(due), logger)
        if not due:
            return []

        # Collapse case-variant rows for the SAME tenant. The catalog carries both
        # `amat/external` and `amat/External` (49 of 176 boards, ~28%), and the wday/cxs API
        # is case-insensitive -- both return an identical `total`, so they are one board.
        # They are NOT free duplicates: the site path is interpolated into every job URL
        # (`https://{host}/{site}{path}`), so the two variants emit DIFFERENT urls for the
        # same posting, which slips past url-identity dedup and only gets caught later by the
        # fuzzy dedup_key. Fetch each tenant once and share the outcome across its rows.
        groups = {}
        for b in due:
            key = ((b.get("host") or "").lower(), (b.get("tenant") or "").lower(),
                   (b.get("site") or "").lower())
            groups.setdefault(key, []).append(b)
        reps = [g[0] for g in groups.values()]
        if len(reps) < len(due):
            logger.info("workday: collapsed case-variant board rows", extra={
                "service": "WorkdayAdapter", "operation": "dedupe_boards",
                "event_category": "source", "status": "ok",
                "due_rows": len(due), "unique_tenants": len(reps),
                "fetches_saved": len(due) - len(reps)})

        def _fetch_board(b):
            # WHOLE body guarded, not just the network call. `list(ex.map(...))` below
            # re-raises the first worker exception, which would discard EVERY board's jobs
            # AND skip record_board_results() -- losing the entire run's polling state
            # (next_poll_at / backoff / tier) over one malformed posting. Fail-open per
            # board is guardrail #2; a board that throws is just an unhealthy board.
            try:
                return _fetch_board_inner(b)
            except Exception:
                logger.warning("workday board fetch failed", extra={
                    "service": "WorkdayAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_host": b.get("host", ""), "board_tenant": b.get("tenant", "")},
                    exc_info=True)
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": "failed", "failure_kind": "schema", "ok": False}

        def _fetch_board_inner(b):
            try:
                if self.claimed_scan_work is not None:
                    continuation = self.claimed_scan_work.get("continuation") or {}
                    fetched = fetch_workday_page(
                        _thread_session(), b["host"], b["tenant"], b["site"],
                        offset=int(continuation.get("offset") or 0))
                else:
                    fetched = _fetch(_thread_session(), b["host"], b["tenant"], b["site"],
                                     pages=self.pages)
                jobs, total = fetched
                if getattr(fetched, "outcome", "changed") == "failed":
                    return {"board": b, "raws": [], "india_count": 0, "total": 0,
                            "outcome": "failed",
                            "failure_kind": getattr(fetched, "failure_kind", None) or "transient",
                            "http_status": getattr(fetched, "http_status", None),
                            "error_type": getattr(fetched, "error_type", None),
                            "error": getattr(fetched, "error", None),
                            "ok": False}
            except Exception as exc:
                # BoardUnreachable carries the first page's real cause; anything else is an
                # unexpected exception.  Either way the cause is logged, not swallowed.
                failure = {"failure_kind": getattr(exc, "failure_kind", None) or "transient",
                           "http_status": getattr(exc, "http_status", None),
                           "error_type": getattr(exc, "error_type", None) or type(exc).__name__,
                           "error": str(getattr(exc, "error", None) or exc)[:200]}
                logger.warning("workday board fetch failed", extra={
                    "service": "WorkdayAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_id": str(b.get("id", ""))[:120],
                    "board_host": b.get("host", ""), "board_tenant": b.get("tenant", ""),
                    **failure})
                return {"board": b, "raws": [], "india_count": 0, "total": 0,
                        "outcome": "failed", "ok": False, **failure}
            raws, seen, tech_count = [], set(), 0
            newest_pub = None
            # Collect jobs that pass India+tech filter, with their external paths.
            # Gate accounting mirrors the ATS adapter: these two filters run BEFORE the
            # pipeline, so without counting them here the funnel starts half-way through.
            passing = []
            n_seen = n_not_india = 0
            from src import archive
            from src.pipeline.identity import native_key
            wd_account = f"{b.get('host')}:{b.get('tenant')}:{b.get('site')}"

            def _archive_dropped(row, decision):
                """Rows dropped here never reach the pipeline; keep them in the archive."""
                if archive.enabled():
                    path = row.get("_externalPath")
                    key = native_key("myworkdayjobs.com", wd_account, path) if path else None
                    payload = {**row, "external_path": path, "company": b.get("company_name")}
                    archive.record_board_rows([(key, payload)], stage="workday_board",
                                              source="myworkdayjobs.com", decision=decision)

            for j in jobs:
                url = j.get("url")
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                if not url or not title or url in seen:
                    continue
                n_seen += 1
                location_facts = parse_location(loc, location_source="listing")
                if location_facts.india_eligibility == "ineligible":
                    n_not_india += 1
                    _archive_dropped(j, "non_india")
                    continue
                seen.add(url)
                if location_facts.india_eligibility == "eligible":
                    tech_count += 1

                passing.append({"title": title, "url": url, "loc": loc, "pub": None,
                                "source_posted_value": j.get("posted"),
                                "_externalPath": j.get("_externalPath", "")})

            metrics.record_gate("workday", "myworkdayjobs.com",
                                seen=n_seen, not_india=n_not_india)

            snapshot_fingerprint = hashlib.sha256(
                "\n".join(sorted(str(p["url"]) for p in passing)).encode("utf-8")
            ).hexdigest()
            if (self.claimed_scan_work is None and b.get("poll_tier") == "dormant" and
                    b.get("snapshot_fingerprint") == snapshot_fingerprint and
                    b.get("classification_version") == INDIA_CLASSIFICATION_VERSION):
                return {"board": b, "raws": [],
                        "india_count": int(b.get("india_count") or 0),
                        "total": int(b.get("total_count") or 0), "ok": True,
                        "outcome": "not_modified", "etag_changed": False,
                        "etag": None, "validator_scope": "workday:india-listing:v1",
                        "classification_version": INDIA_CLASSIFICATION_VERSION,
                        "snapshot_fingerprint": snapshot_fingerprint}

            detail_debts = []
            for p in passing:
                preliminary = parse_relative_date(str(p.get("source_posted_value") or ""))
                if preliminary is not None:
                    from datetime import datetime, timezone, timedelta
                    age = datetime.now(timezone.utc) - preliminary
                    if age > timedelta(hours=48) or age < -timedelta(minutes=5):
                        _archive_dropped(p, "stale")
                        continue
                if not p.get("_externalPath"):
                    continue
                deliverable_until = None
                if preliminary is not None:
                    from src.pipeline.freshness import evaluate
                    provisional = RawJob(
                        title=p.get("title") or "", url=p.get("url") or "",
                        company=b.get("company_name", ""), location=p.get("loc") or "",
                        published=preliminary, source="myworkdayjobs.com",
                        source_posted_value=str(p.get("source_posted_value") or ""),
                        publication_precision="day",
                        publication_provenance="workday.postedOn",
                    )
                    deliverable_until = evaluate(provisional).deliverable_until
                detail_debts.append({"job": p, "board": b,
                                     "detail_spec": {"provider": "workday",
                                         "host": b.get("host"), "tenant": b.get("tenant"),
                                         "site": b.get("site"),
                                         "external_path": p.get("_externalPath")},
                                     "deliverable_until": (
                                         deliverable_until.isoformat()
                                         if deliverable_until else None)})

            # Tech-heavy heuristic (same as ATS adapter)
            tech_heavy = (total >= 5 and tech_count >= 5
                          and (tech_count / max(total, 1)) >= 0.30)

            final_outcome = ("partial" if getattr(fetched, "outcome", "changed") == "partial"
                             else "empty" if not total else "changed")
            if self.claimed_scan_work is not None and getattr(fetched, "outcome", "changed") == "changed":
                final_outcome = "changed"
            result = {"board": b, "raws": raws, "detail_debts": detail_debts,
                    "india_count": len(passing), "total": total,
                    "ok": final_outcome != "partial", "outcome": final_outcome,
                    "partial": final_outcome == "partial",
                    "failure_kind": (getattr(fetched, "failure_kind", None)
                                     if final_outcome == "partial" else None),
                    "http_status": (getattr(fetched, "http_status", None)
                                    if final_outcome == "partial" else None),
                    "error_type": (getattr(fetched, "error_type", None)
                                   if final_outcome == "partial" else None),
                    "error": (getattr(fetched, "error", None)
                              if final_outcome == "partial" else None),
                    "last_india_seen": newest_pub,
                    "tech_heavy": tech_heavy, "etag_changed": True, "etag": None,
                    "validator_scope": "workday:india-listing:v1",
                    "classification_version": INDIA_CLASSIFICATION_VERSION,
                    "snapshot_fingerprint": snapshot_fingerprint}
            if self.claimed_scan_work is not None:
                result["page_rows"] = int(getattr(fetched, "page_rows", len(jobs)))
                result["snapshot_members"] = [
                    j.get("url") or j.get("_externalPath") for j in jobs
                    if j.get("url") or j.get("_externalPath")]
                if not getattr(fetched, "terminal", True):
                    result["next_continuation"] = {
                        "offset": int(getattr(fetched, "next_offset", 0) or 0)}
            return result

        # Fallback matches Config (was 24, the pre-redesign value; unreachable but misleading).
        rep_results = [in_current_context(_fetch_board)(board) for board in reps]
        self.run_outcome = ("degraded" if any(
            result.get("outcome") in {"failed", "partial"} for result in rep_results)
            else "success")
        self.run_failure = failure_context(rep_results)

        # Every row still needs its polling state recorded, or the ones we skipped would stay
        # permanently due. Share the representative's outcome (counts/tier signals) but hand
        # the jobs over ONCE -- re-emitting raws under the other row would just recreate the
        # differing-url duplicates this collapse exists to prevent.
        results = []
        for rep, res in zip(reps, rep_results):
            key = ((rep.get("host") or "").lower(), (rep.get("tenant") or "").lower(),
                   (rep.get("site") or "").lower())
            for b in groups[key]:
                results.append(res if b is rep else {**res, "board": b, "raws": [],
                                                     "detail_debts": []})

        from src.registry import detail_work
        from src.database.db import Database
        from src.pipeline.identity import native_key
        candidates = []
        for result in results:
            for debt in result.get("detail_debts", []):
                board, job = debt["board"], debt["job"]
                account = f"{board.get('host')}:{board.get('tenant')}:{board.get('site')}"
                listing_key = native_key("myworkdayjobs.com", account,
                                         job.get("_externalPath"))
                fingerprint = hashlib.sha256(
                    # Workday's list clock is relative ("Posted 2 Days Ago") and changes on
                    # every poll. It is a preliminary rejection hint, never a material content
                    # revision. The detail's startDate remains final freshness truth in Mongo.
                    repr((job.get("title"), job.get("loc"))).encode("utf-8")
                ).hexdigest()
                candidates.append({
                    "source_listing_key": listing_key,
                    "source": "myworkdayjobs.com", "source_account_id": account,
                    "source_listing_id": job.get("_externalPath"),
                    "raw_title": job.get("title"), "raw_location": job.get("loc"),
                    "fingerprint": fingerprint, "debt": debt,
                })
        try:
            needed = Database().filter_detail_candidates(candidates)
        except Exception:
            logger.exception("Workday detail novelty lookup failed open", extra={
                "event": "workday_detail_novelty_failed", "service": "WorkdayAdapter"})
            needed = {item["source_listing_key"] for item in candidates}
        for item in candidates:
            if item["source_listing_key"] in needed:
                detail_work.enqueue("workday", item["source_listing_key"],
                                    item["fingerprint"], item["debt"])

        out, seen = [], set()
        for r in results:
            for rj in r["raws"]:
                if rj.url in seen:
                    continue
                seen.add(rj.url)
                out.append(rj)
        from datetime import datetime, timezone
        from src.sources.ats import _epoch_or_iso
        from src.sources.workday import fetch_workday_jd_detail
        detail_limit = (int(getattr(Config, "WORKDAY_DETAIL_UNITS_PER_TICK", 80))
                        if self.drain_details else 0)
        for work in detail_work.claim("workday", detail_limit):
            payload = work["payload"]
            boundary = _epoch_or_iso(payload.get("deliverable_until"))
            if boundary is not None and datetime.now(timezone.utc) > boundary:
                detail_work.settle(work["work_key"], "freshness_expired")
                continue
            spec = payload.get("detail_spec") or {}
            detail = fetch_workday_jd_detail(
                _thread_session(), spec.get("host"), spec.get("tenant"), spec.get("site"),
                spec.get("external_path"),
            )
            if not detail:
                detail_work.retry(work["work_key"], error="detail_fetch_failed")
                continue
            published = _epoch_or_iso(detail.get("published"))
            if published is None:
                detail_work.settle(work["work_key"], "complete_empty")
                continue
            job, board = dict(payload.get("job") or {}), payload.get("board") or {}
            job.update(detail)
            loc = str(job.get("loc") or "")
            raw = RawJob(
                title=job.get("title") or "", url=job.get("url") or "",
                company=board.get("company_name", ""), location=loc, job_type=None,
                published=published, experience=job.get("experience"),
                experience_raw=job.get("experience_raw") or job.get("experience"),
                experience_source=job.get("experience_source"),
                source="myworkdayjobs.com", source_tag=board.get("host", "workday"),
                role_evidence_raw=(job.get("role_evidence_raw") or "")[:8000],
                role_evidence_source=job.get("role_evidence_source"),
                raw_title=job.get("title") or "", raw_location=loc,
                location_source="source", structured_places=job.get("structured_places"),
                work_mode=job.get("work_mode"),
                source_listing_id=job.get("_externalPath") or None,
                source_account_id=(f"{board.get('host')}:{board.get('tenant')}:"
                                   f"{board.get('site')}"), identity_required=True,
                source_posted_value=str(job.get("source_posted_value") or "") or None,
                publication_precision="day",
                publication_provenance="workday.jobPostingInfo.startDate",
                retrieval_target_id=str(board.get("id") or ""), retrieval_query="India",
                retrieval_query_kind="board_feed",
                retrieval_vocabulary_version="workday-board-catalog/v1",
            )
            # Final detail truth can narrow location or date.  Let the central pipeline make
            # the authoritative decision; the preliminary listing clock only saved stale calls.
            out.append(raw)
            detail_work.settle(work["work_key"],
                               "complete" if raw.role_evidence_raw else "complete_empty")
        if self.claim_owner or self.claimed_boards is not None or self.claimed_scan_work is not None:
            self._pending_results.extend(results)
        else:
            registry.record_board_results("workday", results)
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
                registry.record_board_results("workday", self._pending_results)
        finally:
            self._pending_results = []
