"""JobSpy source — Indeed / LinkedIn / Naukri, one (term x location x site) at a time.

This is the highest-value tier: LinkedIn and Naukri are the #1 job platforms in India and
roughly 70-80% of companies post there, so coverage here matters more than anywhere else. See
docs/jobspy-adapter-design.md for the measurements behind every decision below.

Three things this module exists to hold:

  1. **Empty is not blocked.** Measured 2026-08-04: when Naukri blocks us it answers
     `406 recaptcha required` and python-jobspy returns an EMPTY DataFrame and raises nothing.
     From the caller's side that is identical to "no new jobs today". jobspy does log the real
     reason, to a per-site logger named `JobSpy:<Site>` with `propagate = False` -- so a handler
     on the root logger sees nothing, but one attached to that exact name sees everything. That
     is what `_capture_site_errors` does, and it is what turns a silent empty into a verdict.
  2. **We choose the proxy, not jobspy.** Its `RotatingProxySession` builds `cycle([...])` over
     the proxy list, so passing both would put the second phone (a friend's) on half the traffic.
     We pass exactly one URL per call and let proxy_pool decide which.
  3. **Fetching sits behind a seam.** `fetch_target` returns `(rows, meta)` and nothing above it
     knows python-jobspy exists. If the library becomes the limit on LinkedIn or Naukri -- the
     two boards most likely to fight us -- a direct client for that one site drops in here
     without touching the queue, the proxy pool, the health model or the alerting.
"""
import hashlib
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from src.config import Config, logger

SITE_SOURCE = {"indeed": "indeed.com", "naukri": "naukri.com", "linkedin": "linkedin.com",
               "glassdoor": "glassdoor.com", "google": "google.com"}

# jobspy names its per-site loggers with the site capitalised this way.
_SITE_LOGGER = {"indeed": "JobSpy:Indeed", "linkedin": "JobSpy:LinkedIn",
                "naukri": "JobSpy:Naukri", "glassdoor": "JobSpy:Glassdoor",
                "google": "JobSpy:Google"}

# Indeed answers a plain IP happily, so spending phone capacity on it would starve the two
# boards that actually need one. LinkedIn worked unproxied at 10 results too, but its rate-limit
# bites when paging deep, so it keeps a proxy.
NO_PROXY_SITES = {"indeed"}

# Verdicts. The whole point of this module is that a caller can tell these apart.
OK = "ok"                   # rows came back
EMPTY = "empty"             # a real, healthy "nothing new"
BLOCKED = "blocked"         # 406 / 429 / recaptcha -- the IP or the pattern was refused
PROXY_ERROR = "proxy_error"  # the phone was unreachable
BROKEN = "broken"           # bad config, or the library/site shape changed

# Search terms. One per category was the old design; measured coverage says the matrix is
# nowhere near saturated (city queries were 80-93% marginal, terms 57-100%), so this is
# deliberately wider than the eight categories. Results are re-classified from the real title,
# so a term is only a query seed and does not decide the category.
CATEGORY_TERMS = [
    "software engineer", "backend developer", "frontend developer", "full stack developer",
    "python developer", "java developer", "android developer", "react developer",
    "data scientist", "data analyst", "data engineer", "machine learning engineer",
    "devops engineer", "cloud engineer", "site reliability engineer",
    "security engineer", "qa engineer", "test automation engineer",
    "ui ux designer", "product manager", "business analyst", "it support",
]

# Indian tech hubs. Each city returned mostly-different jobs from the country-wide query
# (80-93% marginal), so these are not redundant with "India".
DEFAULT_LOCATIONS = ["India", "Bengaluru, India", "Hyderabad, India", "Pune, India",
                     "Mumbai, India", "Delhi, India", "Chennai, India", "Gurgaon, India",
                     "Noida, India", "Kolkata, India", "Ahmedabad, India", "Kochi, India"]

# The proxied boards get a SHORTER location list, and this is the one place the design trades
# coverage away. It is a capacity fact, not a preference: those requests go through a single
# phone, serially. The full 22 x 12 matrix on three sites is 792 targets, which at a 2h floor
# would want ~9,500 fetches/day -- far past what one mobile IP can serve without being flagged,
# and it would leave the queue permanently oversubscribed (the same fault the ATS tick had).
# The country-wide query plus the five largest hubs keeps the highest-yield slice.
PROXIED_LOCATIONS = ["India", "Bengaluru, India", "Hyderabad, India", "Pune, India",
                     "Mumbai, India", "Delhi, India"]

DEFAULT_SITES = ["indeed", "linkedin", "naukri"]

# Substrings that mean "refused", not "broken". Read out of the site's own log line.
_BLOCK_MARKERS = ("recaptcha", "429", "too many requests", "403", "406", "captcha",
                  "blocked", "rate limit", "forbidden")


def _cfg(name, default):
    return getattr(Config, name, default)


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _clean(v):
    """DataFrame cells can be pandas NaN (a float), so str() would give the string 'nan'."""
    try:
        import pandas as pd
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
    except Exception:
        pass
    s = str(v).strip()
    return "" if s.lower() == "nan" else s


def _pub(v):
    """A real date or None -- never now(). An undated job stamped 'now' would jump the freshness
    gate and be delivered as new."""
    try:
        if v is None:
            return None
        try:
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
        if hasattr(v, "year"):
            return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    except Exception:
        pass
    return None


def _job_type(row, title):
    jt = row.get("job_type")
    if jt and str(jt).lower() not in ("nan", "none", ""):
        return str(jt)
    return "Full-time"   # Internship is decided, word-bounded, by the pipeline


@contextmanager
def _capture_site_errors(site):
    """Collect the WARNING/ERROR records jobspy writes about ONE site.

    Needed because jobspy swallows a block: Naukri's 406 produces an empty DataFrame and no
    exception, so the status code exists only in its log line. The logger is created as
    `logging.getLogger(f"JobSpy:{name}")` with `propagate = False`, and the colon is not a
    hierarchy separator in Python -- so it is a top-level logger and only a handler attached to
    that exact name can see it.
    """
    records = []

    class _Collector(logging.Handler):
        def emit(self, record):
            try:
                records.append(record.getMessage())
            except Exception:
                pass

    handler = _Collector()
    handler.setLevel(logging.WARNING)
    lg = logging.getLogger(_SITE_LOGGER.get(site, f"JobSpy:{site.capitalize()}"))
    lg.addHandler(handler)
    try:
        yield records
    finally:
        lg.removeHandler(handler)


def _verdict_from(messages, rows):
    """Turn captured log lines + a row count into a verdict."""
    blob = " ".join(messages).lower()
    if any(m in blob for m in _BLOCK_MARKERS):
        return BLOCKED
    if rows:
        return OK
    if blob:
        # It complained about something that is not a refusal -- a shape change, most likely.
        return BROKEN
    return EMPTY


def _row_to_dict(r, site, location):
    url = _clean(r.get("job_url"))
    title = _clean(r.get("title"))
    if not url or not title:
        return None
    return {
        "title": title,
        "url": url,
        "company": _clean(r.get("company")),
        "location": _clean(r.get("location")) or "India",
        "job_type": _job_type(r, title),
        "published": r.get("date_posted"),
        # The whole JD used to go through the classifier and the scam regex for every row.
        # Truncated like the niche tier: the first 400 characters carry the signal.
        "extra": _clean(r.get("description"))[:400],
        "src": site,
        "source_tag": f"jobspy:{site}:{location}",
    }


def fetch_target(target, filter_new, proxy_url=None, scrape=None):
    """Fetch ONE (term x location x site) -> (rows, meta).

    `filter_new(url_hashes) -> set of hashes not processed before` is injected, so this module
    never touches the registry and stays trivially testable. `scrape` is injected for the same
    reason; it defaults to python-jobspy.

    meta: verdict / rows_seen / new_rows / blocked_reason.
    """
    site = target["kind"]
    term, location = _split_slug(target.get("slug", ""))
    results = int(_cfg("JOBSPY_RESULTS_PER_QUERY", 20))
    hours = int(_cfg("JOBSPY_HOURS_OLD", 6))

    if scrape is None:
        from jobspy import scrape_jobs as scrape           # lazy: heavy dependency

    meta = {"verdict": EMPTY, "rows_seen": 0, "new_rows": 0, "blocked_reason": ""}
    try:
        with _capture_site_errors(site) as messages:
            df = scrape(site_name=[site], search_term=term, location=location,
                        results_wanted=results, country_indeed="india", hours_old=hours,
                        # ONE url, never the list: jobspy would round-robin it.
                        proxies=[proxy_url] if proxy_url else None,
                        verbose=0)
    except Exception as e:
        name = type(e).__name__
        if "Proxy" in name or "ProxyError" in str(e):
            return [], dict(meta, verdict=PROXY_ERROR, blocked_reason=f"{name}: {str(e)[:150]}")
        # KeyError on an unknown site name, or anything else the library throws at us.
        return [], dict(meta, verdict=BROKEN, blocked_reason=f"{name}: {str(e)[:150]}")

    rows_seen = 0 if df is None or len(df) == 0 else len(df)
    verdict = _verdict_from(messages, rows_seen)
    meta.update(verdict=verdict, rows_seen=rows_seen,
                blocked_reason=(" | ".join(messages))[:200] if messages else "")
    if verdict in (BLOCKED, BROKEN) or not rows_seen:
        return [], meta

    # Cheap first: hash the urls and ask the cache before building anything.
    pairs = []
    for _, r in df.iterrows():
        u = _clean(r.get("job_url"))
        if u:
            pairs.append((u, r))
    fresh = filter_new([_job_id(u) for u, _ in pairs])
    meta["new_rows"] = len(fresh)
    if not fresh:
        return [], meta

    rows, emitted = [], set()
    for u, r in pairs:
        h = _job_id(u)
        if h not in fresh or h in emitted:
            continue
        emitted.add(h)
        row = _row_to_dict(r, site, location)
        if row:
            row["url_hash"] = h
            rows.append(row)
    return rows, meta


# ---------------- targets ----------------

def _split_slug(slug):
    term, _, location = (slug or "").partition("|")
    return term, location or "India"


def make_slug(term, location):
    return f"{term}|{location}"


def needs_proxy(site):
    return site not in NO_PROXY_SITES


def locations_for(site):
    return PROXIED_LOCATIONS if needs_proxy(site) else DEFAULT_LOCATIONS


def floor_tier_for(site):
    """The slowest tier a target may decay to.

    Indeed costs nothing but time, so it holds a 2h floor. The proxied boards hold 4h, which is
    a capacity statement rather than a judgement about their value -- they matter MORE, but they
    share one phone. A 2h floor there would make the queue permanently oversubscribed, and an
    oversubscribed queue does not go faster; it just guarantees every tick is a full batch.

    The tier policy still does the useful part: a query that keeps producing is promoted toward
    1h, so the scarce proxy capacity concentrates on the searches that actually return jobs
    instead of sweeping all of them uniformly.
    """
    return "medium" if needs_proxy(site) else "fast"


def max_pages_for(site):
    return 1        # jobspy handles paging internally via results_wanted


def seed_specs(terms=None, locations=None, sites=None):
    """One target per (term x location x site). Proxied sites get the shorter location list.

    Sizing, at the configured defaults:
      indeed   22 terms x 12 locations       = 264 targets, 2h floor -> ~3,200 fetches/day
      proxied  22 terms x  6 locations x 2   = 264 targets, 4h floor -> ~1,600 fetches/day
    against per-tick budgets of 5 and 3 on a 2-minute tick (3,600 and 2,160/day). Both fit with
    headroom, which is what keeps the queue drainable instead of permanently behind.
    """
    terms = terms if terms is not None else CATEGORY_TERMS
    sites = sites if sites is not None else DEFAULT_SITES
    out = []
    for site in sites:
        locs = locations if locations is not None else locations_for(site)
        for t in terms:
            for loc in locs:
                out.append({"source": "jobspy", "kind": site, "slug": make_slug(t, loc),
                            "page": 1, "floor_tier": floor_tier_for(site),
                            "poll_tier": floor_tier_for(site)})
    return out
