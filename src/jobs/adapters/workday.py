"""Workday adapter — reads the workday_boards registry (MNC/GCC tenants) and fetches
jobs per India-yielding board via the public wday/cxs JSON API.

Registry-driven (reads the boards collection). Workday boards are GLOBAL, so the
adapter applies the India filter itself. 'Posted X Days Ago' -> real date.
"""
from typing import List, Optional

from src.jobs.adapters.base import RawJob


class WorkdayAdapter:
    name = "workday"
    needs_enrichment = False
    source_scoped = False   # Workday boards are mixed -> classify strictly

    def __init__(self, max_boards: Optional[int] = None, pages: int = 3):
        self.max_boards = max_boards
        self.pages = pages

    def fetch(self) -> List[RawJob]:
        from src.services.workday_ingester import _wd_col, _fetch, _sess
        from src.services.ats_ingester import is_india
        from src.services.ghost_filter import parse_relative_date
        boards = list(_wd_col().find(
            {"is_active": True, "has_india": True, "is_blocked": {"$ne": True}}))
        if self.max_boards:
            boards = boards[:self.max_boards]

        session = _sess()
        out, seen = [], set()
        for b in boards:
            try:
                jobs, _total = _fetch(session, b["host"], b["tenant"], b["site"], pages=self.pages)
            except Exception:
                continue
            for j in jobs:
                url = j.get("url")
                title = (j.get("title") or "").strip()
                loc = (j.get("location") or "").strip()
                if not url or not title or url in seen or not is_india(loc):
                    continue
                seen.add(url)
                out.append(RawJob(
                    title=title,
                    url=url,
                    company=b.get("company_name", ""),
                    location=loc or "India",
                    job_type="Full-time",
                    published=parse_relative_date(j.get("posted")),
                    source="myworkdayjobs.com",
                    source_tag=b.get("host", "workday"),
                ))
        return out
