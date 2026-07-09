"""ATS adapter — reads the ats_boards registry (Greenhouse/Lever/Ashby/SmartRec/
Workable/Breezy/Keka/Zoho/greytHR/Zappyhire) and fetches jobs per India-yielding board.

Registry-driven: reads the boards collection (input, not a write). ATS boards are
GLOBAL, so the adapter applies the India filter itself (India-native sources like
niche/naukri/wellfound must NOT be filtered — their "Remote" locations are India-remote).
"""
from typing import List, Optional

from src.adapters.base import RawJob


class AtsAdapter:
    name = "ats"
    needs_enrichment = False
    source_scoped = False   # ATS boards are mixed (all roles) -> classify strictly

    def __init__(self, max_boards: Optional[int] = None):
        self.max_boards = max_boards

    def fetch(self) -> List[RawJob]:
        from src.sources.ats import FETCHERS, ATS_NAME, ATS_SOURCE, _boards_col
        from src.pipeline.categorize import is_india
        boards = list(_boards_col().find(
            {"is_active": True, "has_india": True, "is_blocked": {"$ne": True}}))
        if self.max_boards:
            boards = boards[:self.max_boards]

        ats_by_name = {v: k for k, v in ATS_NAME.items()}
        out, seen = [], set()
        for b in boards:
            ats = ats_by_name.get(b.get("ats"))
            if not ats:
                continue
            try:
                res = FETCHERS[ats](b["slug"])
            except Exception:
                res = None
            if not res:
                continue
            company, jobs = res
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
                    company=company or "",
                    location=loc or "India",
                    job_type=j.get("job_type"),
                    published=j.get("published"),   # real date or None (fetchers never fake now())
                    source=ATS_SOURCE[ats],
                    source_tag=b.get("board_url") or f"ats:{ATS_NAME[ats]}",
                ))
        return out
