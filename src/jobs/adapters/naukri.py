"""Naukri adapter — wraps the headed-browser fetcher; normalizes the footer
'Posted 3 Days Ago' string into a real datetime."""
from typing import List, Optional

from src.jobs.adapters.base import RawJob


class NaukriAdapter:
    name = "naukri"
    needs_enrichment = False
    source_scoped = True   # tech-keyword search on Naukri

    def __init__(self, keywords: Optional[list] = None, pages: int = 3):
        self.keywords = keywords
        self.pages = pages

    def fetch(self) -> List[RawJob]:
        from src.services.naukri_browser import fetch_naukri
        from src.services.ghost_filter import parse_relative_date
        rows = fetch_naukri(keywords=self.keywords, pages=self.pages)
        out = []
        for r in rows:
            title = (r.get("title") or "").strip()
            url = (r.get("url") or "").strip()
            if not title or not url:
                continue
            out.append(RawJob(
                title=title,
                url=url,
                company=(r.get("company") or "").strip(),
                location=r.get("location") or "India",
                job_type=("Internship" if "intern" in title.lower() else "Full-time"),
                published=parse_relative_date(r.get("published")),
                experience=r.get("exp"),
                source="naukri.com",
                source_tag="naukri:browser",
            ))
        return out
