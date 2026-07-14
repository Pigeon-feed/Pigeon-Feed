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
    # Return a REAL date or None -- never now() (RawJob contract): an undated job stamped
    # "now" would jump the freshness queue + defeat the ghost-age gate.
    try:
        if v is None:
            return None
        try:                               # pandas guards only the NaN check, not parsing
            import pandas as pd
            if isinstance(v, float) and pd.isna(v):
                return None
        except Exception:
            pass
        if hasattr(v, "to_pydatetime"):
            d = v.to_pydatetime()
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        if isinstance(v, str):
            d = datetime.fromisoformat(v)
            return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
        if hasattr(v, "year"):  # datetime.date
            return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    except Exception:
        pass
    return None

def _job_type(row, title):
    jt = row.get("job_type")
    if jt and str(jt).lower() not in ("nan", "none", ""):
        return str(jt)
    return "Full-time"   # Internship is decided (word-bounded) by the pipeline's to_schema
