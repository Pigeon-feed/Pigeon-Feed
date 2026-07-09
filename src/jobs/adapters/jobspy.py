"""JobSpy adapter — T1 volume tier (Indeed direct; LinkedIn/Naukri when proxied).
Scrapes per (tech-category-term x India-location) and maps DataFrame rows to RawJob.
The JD text goes into `extra` so the pipeline's scam rail / classifier can use it."""
from typing import List, Optional

from src.jobs.adapters.base import RawJob


class JobSpyAdapter:
    name = "jobspy"
    needs_enrichment = False
    source_scoped = True   # tech-category search terms

    def __init__(self, sites: Optional[list] = None, locations: Optional[list] = None,
                 results_per_query: int = 40, hours_old: int = 48):
        self.sites = sites
        self.locations = locations
        self.results_per_query = results_per_query
        self.hours_old = hours_old

    def fetch(self) -> List[RawJob]:
        from jobspy import scrape_jobs   # lazy: heavy dep
        from src.config import Config, logger
        from src.services.jobspy_ingester import (
            _clean, _pub, _job_type, SITE_SOURCE, CATEGORY_TERMS, DEFAULT_LOCATIONS)

        proxies = getattr(Config, "JOBSPY_PROXIES", None)
        sites = self.sites if self.sites is not None else (["indeed"] + (["linkedin"] if proxies else []))
        locations = self.locations or DEFAULT_LOCATIONS

        out, seen = [], set()
        for _cat, term in CATEGORY_TERMS.items():
            for loc in locations:
                try:
                    df = scrape_jobs(site_name=sites, search_term=term, location=loc,
                                     results_wanted=self.results_per_query, country_indeed="india",
                                     hours_old=self.hours_old, proxies=proxies, verbose=0)
                except Exception as e:
                    logger.warning("JobSpy scrape failed", extra={"service": "JobSpyAdapter",
                                   "term": term, "loc": loc, "error_type": type(e).__name__,
                                   "error": str(e)[:150]})
                    continue
                if df is None or len(df) == 0:
                    continue
                for _, r in df.iterrows():
                    url = _clean(r.get("job_url"))
                    title = _clean(r.get("title"))
                    if not url or not title or url in seen:
                        continue
                    seen.add(url)
                    site = _clean(r.get("site")) or (sites[0] if sites else "indeed")
                    out.append(RawJob(
                        title=title,
                        url=url,
                        company=_clean(r.get("company")),
                        location=_clean(r.get("location")) or "India",
                        job_type=_job_type(r, title),
                        published=_pub(r.get("date_posted")),
                        source=SITE_SOURCE.get(site, site),
                        source_tag=f"jobspy:{site}:{loc}",
                        extra=_clean(r.get("description")),
                    ))
        return out
