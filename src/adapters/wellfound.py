"""Wellfound adapter — wraps the headed-browser fetcher (startup/tech jobs, India).
Company name is hidden in Wellfound search results, so it's left blank."""
from typing import List, Optional

from src.adapters.base import RawJob


class WellfoundAdapter:
    name = "wellfound"
    needs_enrichment = False
    source_scoped = True   # /role/l/{role}/india pages are tech-scoped by construction
    extra_is_prose = False

    def __init__(self, roles: Optional[list] = None):
        self.roles = roles

    def fetch(self) -> List[RawJob]:
        from src.sources.wellfound import fetch_wellfound
        rows = fetch_wellfound(roles=self.roles)
        out = []
        for r in rows:
            title = (r.get("title") or "").strip()
            url = r.get("url") or ""
            if not title or not url:
                continue
            out.append(RawJob(
                title=title,
                url=url,
                company="",
                location=r.get("location") or "India",
                job_type=r.get("job_type") or "Full-time",
                published=r.get("published"),   # already epoch->datetime in the fetcher
                source="wellfound.com",
                source_tag="wellfound:browser",
            ))
        return out
