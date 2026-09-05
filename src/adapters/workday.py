"""Workday adapter — serves DUE boards from the local SQLite polling engine (src/registry)
and fetches them CONCURRENTLY via the public wday/cxs JSON API.

Boards are seeded externally (BigQuery -> Mongo catalog -> SQLite); this adapter reads
the due boards (capped), fetches each in a thread pool, applies the India filter, and
records the per-board outcome so the backoff tiering can adapt. Workday boards are GLOBAL,
so the India filter is applied here. 'Posted X Days Ago' -> real date.

curl_cffi sessions are not safe to share across threads, so each pool thread gets its own
(thread-local) session.
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from src import metrics
from src.adapters.base import RawJob, failed_board_result as _failed
from src.sources.jobspy import verdict_for_exception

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
    source_scoped = False   # Workday boards are mixed -> classify strictly
    extra_is_prose = False  # Workday RawJobs carry no `extra` at all
    applies_gate = True     # global boards -> filters India + tech itself, owns raw_items_seen

    def __init__(self, max_boards: Optional[int] = None, pages: int = 3):
        self.max_boards = max_boards
        self.pages = pages

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context, logger
        from src.registry import boards as registry
        from src.sources.workday import _fetch
        from src.pipeline.categorize import is_india, classify_category
        from src.pipeline.ghost import parse_relative_date_precise

        # `is not None`, not `or`: max_boards=0 means "fetch no boards", not "use the default".
        limit = (self.max_boards if self.max_boards is not None
                 else getattr(Config, "WORKDAY_MAX_BOARDS_PER_RUN", 8))
        due = registry.get_due_boards("workday", limit=limit)
        from src.adapters.ats import _log_backlog
        _log_backlog("workday", registry, limit, len(due), logger)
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
            except Exception as e:
                logger.warning("workday board fetch failed", extra={
                    "service": "WorkdayAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_host": b.get("host", ""), "board_tenant": b.get("tenant", "")},
                    exc_info=True)
                return _failed(b, verdict_for_exception(e))

        def _fetch_board_inner(b):
            try:
                jobs, total = _fetch(_thread_session(), b["host"], b["tenant"], b["site"],
                                     pages=self.pages)
            except Exception as e:
                return _failed(b, verdict_for_exception(e))
            raws, seen, tech_count = [], set(), 0
            newest_pub = None
            # Collect jobs that pass India+tech filter, with their external paths.
            # Gate accounting mirrors the ATS adapter: these two filters run BEFORE the
            # pipeline, so without counting them here the funnel starts half-way through.
            passing = []
            n_seen = n_not_india = n_not_tech = 0
            for j in jobs:
                url = j.get("url")
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                if not url or not title or url in seen:
                    continue
                n_seen += 1
                if not is_india(loc):
                    n_not_india += 1
                    continue
                if classify_category(title) is None:
                    n_not_tech += 1
                    continue
                seen.add(url)
                tech_count += 1

                pub, pub_precision = parse_relative_date_precise(j.get("posted"))
                if pub:
                    try:
                        pub_epoch = int(pub.timestamp())
                        if newest_pub is None or pub_epoch > newest_pub:
                            newest_pub = pub_epoch
                    except Exception:
                        pass

                passing.append({"title": title, "url": url, "loc": loc, "pub": pub,
                                "pub_precision": pub_precision,
                                "_externalPath": j.get("_externalPath", "")})

            metrics.record_gate("workday", "myworkdayjobs.com",
                                seen=n_seen, not_india=n_not_india, not_tech=n_not_tech)

            # Fetch JDs for passing jobs (concurrent, batched with jitter)
            if passing:
                try:
                    from src.sources.workday import fetch_workday_jds
                    fetch_workday_jds(_thread_session(), b["host"], b["tenant"], b["site"], passing)
                except Exception:
                    # Per-JD failures are already absorbed inside fetch_workday_jd, so reaching
                    # here means something systemic (session/import/host-wide). Jobs still ship
                    # without experience -- but silently dropping it for EVERY posting on the
                    # board, with no log line, made that outage invisible.
                    logger.warning("workday JD enrichment failed for the whole board", extra={
                        "service": "WorkdayAdapter", "operation": "fetch_jds",
                        "event_category": "source", "status": "error",
                        "board_host": b.get("host", ""), "board_tenant": b.get("tenant", ""),
                        "jobs_without_experience": len(passing)}, exc_info=True)

            for p in passing:
                raws.append(RawJob(
                    title=p["title"], url=p["url"], company=b.get("company_name", ""),
                    location=p["loc"] or "India", job_type="Full-time",
                    published=p["pub"], published_precision=p.get("pub_precision"),
                    experience=p.get("experience"),
                    source="myworkdayjobs.com", source_tag=b.get("host", "workday"),
                ))

            # Tech-heavy heuristic (same as ATS adapter)
            tech_heavy = (total >= 5 and tech_count >= 5
                          and (tech_count / max(total, 1)) >= 0.30)

            return {"board": b, "raws": raws, "india_count": len(raws), "total": total,
                    "ok": True, "last_india_seen": newest_pub,
                    "tech_heavy": tech_heavy, "etag_changed": True, "etag": None}

        # Fallback matches Config (was 24, the pre-redesign value; unreachable but misleading).
        workers = getattr(Config, "WORKDAY_FETCH_WORKERS", 4)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            rep_results = list(ex.map(in_current_context(_fetch_board), reps))

        # Every row still needs its polling state recorded, or the ones we skipped would stay
        # permanently due. Share the representative's outcome (counts/tier signals) but hand
        # the jobs over ONCE -- re-emitting raws under the other row would just recreate the
        # differing-url duplicates this collapse exists to prevent.
        results = []
        for rep, res in zip(reps, rep_results):
            key = ((rep.get("host") or "").lower(), (rep.get("tenant") or "").lower(),
                   (rep.get("site") or "").lower())
            for b in groups[key]:
                results.append(res if b is rep else {**res, "board": b, "raws": []})

        out, seen = [], set()
        for r in results:
            for rj in r["raws"]:
                if rj.url in seen:
                    continue
                seen.add(rj.url)
                out.append(rj)
        registry.record_board_results("workday", results)
        return out
