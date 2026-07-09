"""
JobSpy Ingester — T1 VOLUME tier. Pulls India jobs from the big aggregator boards
via python-jobspy, classifies to the 8 tech categories, and writes structured
JobSchema into `jobs` (status=processed). This is where the fresher volume lives
(vs the ATS tier's differentiation). Gated by JOBSPY_ENABLED / JOBSPY_DELIVER.

Reality (verified 2026-07-06 from a residential-less IP):
  - Indeed India  -> works, no rate limit. DEFAULT source.
  - Naukri        -> 406 "recaptcha required" -> needs residential proxies.
  - LinkedIn      -> rate-limits ~10th page/IP -> needs proxies.
So Naukri/LinkedIn are enabled only when JOBSPY_PROXIES is configured.
"""
import hashlib
from datetime import datetime, timezone

from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
# reuse the ATS tier's classifier / experience heuristic / bot-push (all light imports)
from src.services.ats_ingester import classify_category, guess_experience, _push_to_bot, _is_blocked
from src.services.ghost_filter import hard_reject, ghost_tier, dedup_key, dedup_against_db

SITE_SOURCE = {"indeed": "indeed.com", "naukri": "naukri.com", "linkedin": "linkedin.com",
               "glassdoor": "glassdoor.com", "google": "google.com"}

# one representative search term per category (results are re-classified from the
# actual title, so the term is just the query seed)
CATEGORY_TERMS = {
    "software engineering and development": "software engineer",
    "data science and ai": "data scientist",
    "cloud, devops and infrastructure": "devops engineer",
    "cybersecurity and infosec": "security engineer",
    "qa and testing": "qa engineer",
    "product and project management": "product manager",
    "ui/ux and product design": "ux designer",
    "it support and administration": "it support",
}
DEFAULT_LOCATIONS = ["India", "Bengaluru, India", "Hyderabad, India", "Pune, India",
                     "Mumbai, India", "Delhi, India", "Chennai, India", "Gurgaon, India"]


def _clean(v):
    """DataFrame cells can be pandas NaN (a float) -> str() gives 'nan'. Normalize."""
    try:
        import pandas as pd
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
    except Exception:
        pass
    s = str(v).strip()
    return "" if s.lower() == "nan" else s

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _pub(v):
    try:
        import pandas as pd
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return datetime.now(timezone.utc)
        if hasattr(v, "to_pydatetime"):
            d = v.to_pydatetime()
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        if isinstance(v, str):
            return datetime.fromisoformat(v).replace(tzinfo=timezone.utc)
        if hasattr(v, "year"):  # datetime.date
            return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    except Exception:
        pass
    return datetime.now(timezone.utc)

def _job_type(row, title):
    jt = row.get("job_type")
    if jt and str(jt).lower() not in ("nan", "none", ""):
        return str(jt)
    return "Internship" if "intern" in title.lower() else "Full-time"


def ingest(deliver=False, sites=None, locations=None, results_per_query=60,
           hours_old=336, max_deliver=200):
    """Scrape India tech jobs per (category x location x site), classify, dedup
    into `jobs` (status=processed). Optionally push net-new to the bot (gated)."""
    from jobspy import scrape_jobs  # lazy: heavy dep, must not break main.py import

    proxies = getattr(Config, "JOBSPY_PROXIES", None)
    if sites is None:
        # Indeed works direct. LinkedIn works WITH proxies. Naukri recaptchas even
        # through the proxy (needs a dedicated fetcher) -> excluded from auto-add.
        sites = ["indeed"] + (["linkedin"] if proxies else [])
    locations = locations or DEFAULT_LOCATIONS

    db = Database()
    schemas, seen = [], set()
    queries = 0
    now = datetime.now(timezone.utc)
    dropped = {"scam": 0, "ghost": 0}

    for cat, term in CATEGORY_TERMS.items():
        for loc in locations:
            queries += 1
            try:
                df = scrape_jobs(site_name=sites, search_term=term, location=loc,
                                 results_wanted=results_per_query, country_indeed="india",
                                 hours_old=hours_old, proxies=proxies, verbose=0)
            except Exception as e:
                logger.warning("JobSpy scrape failed", extra={"service": "JobSpyIngester",
                               "term": term, "loc": loc, "error_type": type(e).__name__, "error": str(e)[:200]})
                continue
            if df is None or len(df) == 0:
                continue
            for _, r in df.iterrows():
                url = _clean(r.get("job_url"))
                if not url or url in seen:
                    continue
                title = _clean(r.get("title"))
                if not title:
                    continue
                category = classify_category(title, source_scoped=True) or cat   # tech-scoped search
                if not category:
                    continue
                seen.add(url)
                site = _clean(r.get("site")) or (sites[0] if sites else "indeed")
                company = _clean(r.get("company"))
                location = _clean(r.get("location"))
                desc = _clean(r.get("description"))
                if hard_reject(f"{title} {desc}"):            # scam rail (JobSpy has JD text)
                    dropped["scam"] += 1; continue
                pub = _pub(r.get("date_posted"))
                tier, _s, _rz = ghost_tier(title, pub, now, description=desc, is_staffing=_is_blocked(company))
                if tier == "likely_ghost":
                    dropped["ghost"] += 1; continue
                schemas.append(JobSchema(
                    _id=_job_id(url), title=title[:200], company=company[:120],
                    location=location[:120], job_type=_job_type(r, title),
                    job_url=url, source_url=f"jobspy:{site}:{loc}",
                    source=SITE_SOURCE.get(site, site), category=category, published_time=pub,
                    experience_required=guess_experience(title),
                    job_summary=f"{category.title()} role at {company} ({location}). Via {site} (JobSpy).",
                    status="processed", updated_at=now,
                    dedup_key=dedup_key(title, company), ghost_tier=tier))

    schemas = dedup_against_db(schemas, db.jobs)      # collapse cross-city / cross-board near-dups
    inserted = db.add_jobs(schemas)   # upsert by _id, returns NET-NEW count
    logger.info("JobSpy ingest wrote jobs", extra={"service": "JobSpyIngester", "sites": sites,
                "queries": queries, "candidates": len(schemas), "net_new": inserted,
                "dropped_scam": dropped["scam"], "dropped_ghost": dropped["ghost"],
                "event_category": "job_lifecycle"})

    delivered = 0
    if deliver and inserted:
        new_ids = _which_are_new([s.id for s in schemas])
        for s in schemas:
            if delivered >= max_deliver:
                break
            if s.id in new_ids and _push_to_bot(s):
                delivered += 1
        logger.info("JobSpy ingest delivered", extra={"service": "JobSpyIngester", "delivered": delivered})

    return {"queries": queries, "candidates": len(schemas), "net_new": inserted, "delivered": delivered}


def _which_are_new(ids):
    found = Database().jobs.find({"_id": {"$in": ids}, "source": {"$in": list(SITE_SOURCE.values())}}, {"_id": 1})
    return {d["_id"] for d in found}


def run_jobspy_ingest():
    """Scheduled entrypoint. Fresh-mode: only pull jobs newer than JOBSPY_HOURS_OLD
    (native recency filter) so hourly cycles are cheap + fresh. Gated by JOBSPY_ENABLED."""
    if not getattr(Config, "JOBSPY_ENABLED", False):
        return
    fresh = getattr(Config, "FRESH_MODE", True)
    ingest(deliver=getattr(Config, "JOBSPY_DELIVER", False),
           hours_old=getattr(Config, "JOBSPY_HOURS_OLD", 48) if fresh else 336,
           results_per_query=40 if fresh else 100)


if __name__ == "__main__":
    # Standalone controlled run, NO delivery. Small by default to be polite.
    print(ingest(deliver=False, locations=["India", "Bengaluru, India", "Hyderabad, India"],
                 results_per_query=40))
