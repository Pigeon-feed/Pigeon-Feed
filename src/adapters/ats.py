"""ATS adapter — serves DUE boards from the local SQLite polling engine (src/registry)
and fetches them CONCURRENTLY.

Boards are seeded externally (BigQuery -> Mongo catalog -> SQLite); this adapter just
reads the boards that are due (`get_due_boards`, capped so a run is bounded in
time+memory), fetches each in a thread pool (I/O-bound), applies the India filter, and
records the per-board outcome back to the registry so the backoff tiering can adapt.

ATS boards are GLOBAL, so the adapter applies the India filter itself (India-native
sources like niche/naukri/wellfound must NOT be filtered — their "Remote" is India-remote).
"""
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from src.adapters.base import RawJob


class AtsAdapter:
    name = "ats"
    needs_enrichment = False
    source_scoped = False   # ATS boards are mixed (all roles) -> classify strictly

    def __init__(self, max_boards: Optional[int] = None):
        self.max_boards = max_boards

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context
        from src.registry import boards as registry
        from src.sources.ats import FETCHERS, ATS_SOURCE
        from src.pipeline.categorize import is_india

        limit = self.max_boards or getattr(Config, "ATS_MAX_BOARDS_PER_RUN", 800)
        due = registry.get_due_boards("ats", limit=limit)
        if not due:
            return []

        def _fetch_board(b):
            # id is canonical "{code}:{slug}" (e.g. "gh:stripe") -> code selects the fetcher
            code = (b.get("id") or "").split(":", 1)[0]
            fetcher = FETCHERS.get(code)
            if not fetcher:
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}
            try:
                res = fetcher(b["slug"])
            except Exception:
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}
            if not res:   # fetcher returns None when the board is gone / API shape is wrong
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}
            company, jobs = res
            raws, seen = [], set()
            for j in jobs:
                url = j.get("url")
                title = (j.get("title") or "").strip()
                loc = (j.get("location") or "").strip()
                if not url or not title or url in seen or not is_india(loc):
                    continue
                seen.add(url)
                raws.append(RawJob(
                    title=title, url=url,
                    company=company or b.get("company_name") or "",
                    location=loc or "India", job_type=j.get("job_type"),
                    published=j.get("published"),   # real date or None (fetchers never fake now())
                    source=ATS_SOURCE.get(code, code),
                    source_tag=b.get("board_url") or f"ats:{code}",
                ))
            return {"board": b, "raws": raws, "india_count": len(raws), "total": len(jobs), "ok": True}

        workers = getattr(Config, "ATS_FETCH_WORKERS", 32)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            # in_current_context: raw executor threads don't inherit contextvars -> keep run_id
            results = list(ex.map(in_current_context(_fetch_board), due))

        out, seen = [], set()
        for r in results:
            for rj in r["raws"]:
                if rj.url in seen:
                    continue
                seen.add(rj.url)
                out.append(rj)
        # one batched write back to the registry (tiering/backoff) -- never per-thread.
        registry.record_board_results("ats", results)
        return out
