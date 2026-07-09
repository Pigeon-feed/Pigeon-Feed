"""Niche India sources adapter — Unstop / Cutshort / Internshala (HTTP fetchers).
Each fetcher tags its own `src`; date parsing (ISO or 'posted X ago') is reused."""
from typing import List, Optional

from src.jobs.adapters.base import RawJob


class NicheAdapter:
    name = "niche"
    needs_enrichment = False
    source_scoped = True   # Unstop IT / Internshala tech categories

    def __init__(self, sources: Optional[list] = None, fresh: bool = True):
        self.sources = sources or ["unstop", "cutshort", "internshala"]
        self.fresh = fresh

    def fetch(self) -> List[RawJob]:
        from src.services.niche_ingester import FETCHERS, SRC_DOMAIN, _session, _pub
        depth = {"unstop": {"pages": 3 if self.fresh else 60},
                 "internshala": {"pages_per_cat": 2 if self.fresh else 10},
                 "cutshort": {}}
        session = _session()
        out, seen = [], set()
        for src in self.sources:
            try:
                rows = FETCHERS[src](session, **depth.get(src, {}))
            except Exception:
                continue
            for r in rows:
                url = (r.get("url") or "").strip()
                title = (r.get("title") or "").strip()
                if not url or not title or url in seen:
                    continue
                seen.add(url)
                tag = r.get("src", src)
                out.append(RawJob(
                    title=title,
                    url=url,
                    company=(r.get("company") or "").strip(),
                    location=r.get("location") or "India",
                    job_type=("Internship" if "intern" in title.lower() else "Full-time"),
                    published=_pub(r.get("published")),
                    experience=r.get("exp"),
                    source=SRC_DOMAIN.get(tag, tag),
                    source_tag=f"niche:{tag}",
                ))
        return out
