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

from src.adapters.base import RawJob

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

    def __init__(self, max_boards: Optional[int] = None, pages: int = 3):
        self.max_boards = max_boards
        self.pages = pages

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context, logger
        from src.registry import boards as registry
        from src.sources.workday import _fetch
        from src.pipeline.categorize import is_india, classify_category
        from src.pipeline.ghost import parse_relative_date

        limit = self.max_boards or getattr(Config, "WORKDAY_MAX_BOARDS_PER_RUN", 800)
        due = registry.get_due_boards("workday", limit=limit)
        if not due:
            return []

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
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}

        def _fetch_board_inner(b):
            try:
                jobs, total = _fetch(_thread_session(), b["host"], b["tenant"], b["site"],
                                     pages=self.pages)
            except Exception:
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}
            raws, seen, tech_count = [], set(), 0
            newest_pub = None
            # Collect jobs that pass India+tech filter, with their external paths
            passing = []
            for j in jobs:
                url = j.get("url")
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                if not url or not title or url in seen or not is_india(loc) or classify_category(title) is None:
                    continue
                seen.add(url)
                tech_count += 1

                pub = parse_relative_date(j.get("posted"))
                if pub:
                    try:
                        pub_epoch = int(pub.timestamp())
                        if newest_pub is None or pub_epoch > newest_pub:
                            newest_pub = pub_epoch
                    except Exception:
                        pass

                passing.append({"title": title, "url": url, "loc": loc, "pub": pub,
                                "_externalPath": j.get("_externalPath", "")})

            # Fetch JDs for passing jobs (concurrent, batched with jitter)
            if passing:
                try:
                    from src.sources.workday import fetch_workday_jds
                    fetch_workday_jds(_thread_session(), b["host"], b["tenant"], b["site"], passing)
                except Exception:
                    pass

            for p in passing:
                raws.append(RawJob(
                    title=p["title"], url=p["url"], company=b.get("company_name", ""),
                    location=p["loc"] or "India", job_type="Full-time",
                    published=p["pub"], experience=p.get("experience"),
                    source="myworkdayjobs.com", source_tag=b.get("host", "workday"),
                ))

            # Tech-heavy heuristic (same as ATS adapter)
            tech_heavy = (total >= 5 and tech_count >= 5
                          and (tech_count / max(total, 1)) >= 0.30)

            return {"board": b, "raws": raws, "india_count": len(raws), "total": total,
                    "ok": True, "last_india_seen": newest_pub,
                    "tech_heavy": tech_heavy, "etag_changed": True, "etag": None}

        workers = getattr(Config, "WORKDAY_FETCH_WORKERS", 24)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(in_current_context(_fetch_board), due))

        out, seen = [], set()
        for r in results:
            for rj in r["raws"]:
                if rj.url in seen:
                    continue
                seen.add(rj.url)
                out.append(rj)
        registry.record_board_results("workday", results)
        return out
