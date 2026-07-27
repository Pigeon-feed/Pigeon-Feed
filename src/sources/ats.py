"""
ATS source — the per-board fetch layer for the ATS adapter (adapters/ats.py).

Pulls jobs DIRECTLY from public ATS job-board JSON APIs (Greenhouse / Lever / Ashby /
SmartRecruiters / Workable / Breezy / Keka / Zoho / greytHR / Zappyhire). Every posting
has a stable ATS id, so dedup is free (job _id = md5(url)).

Board DISCOVERY is no longer done here (Common Crawl + OSS-repo enumeration retired):
boards are seeded externally by BigQuery into the Mongo catalog (`ats_boards`) and served
to the adapter from the local SQLite polling engine (src/registry). `_boards_col()`
remains as the durable-catalog accessor the registry bootstrap reads. Classification /
ghost-filtering / dedup / write live in the pipeline.
"""
import re
import ssl
import json
import time
import random
import hashlib
import urllib.request
import urllib.error
from datetime import datetime, timezone

from src.database.db import Database
from src.pipeline.experience import extract_experience_from_jd, smartrecruiters_exp

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
_CTX = ssl.create_default_context()


# ------------------------- low-level HTTP -------------------------
def _get_text(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.read().decode("utf-8", "replace") if r.status == 200 else None
    except Exception:
        return None

def _get_json(url, timeout=20, retries=1, etag=None):
    """JSON fetch without ETag tracking. Returns parsed data or None.
    For ETag-aware fetching, use _get_text_with_etag directly."""
    for attempt in range(retries + 1):
        t = _get_text(url, timeout)
        if t is not None:
            try:
                return json.loads(t)
            except Exception:
                return None
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))  # transient error / rate-limit backoff
    return None

def _get_text_with_etag(url, timeout=20, etag=None):
    """Fetch JSON with optional ETag conditional request. Returns (data, new_etag) or
    (None, None) on error. On 304, returns ({}, etag) to signal no change."""
    try:
        headers = {"User-Agent": UA}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            new_etag = r.headers.get("ETag")
            if r.status == 304:
                return {}, etag
            if r.status == 200:
                body = r.read().decode("utf-8", "replace")
                data = json.loads(body)
                return data, new_etag
            return None, None
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return {}, etag
        return None, None
    except Exception:
        return None, None

def _post_json(url, payload, headers, timeout=15):
    try:
        data = json.dumps(payload).encode("utf-8")
        h = {"Content-Type": "application/json", "User-Agent": UA}
        h.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


# ------------------------- per-ATS fetchers -------------------------
# each returns (company_name, [ {title, location, url, job_type} ], new_etag)
# or None if the board doesn't exist
def fetch_greenhouse(slug, etag=None):
    d, new_etag = _get_text_with_etag(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", etag=etag)
    if d is None:
        return None
    if not d:  # 304 Not Modified
        return _slug_to_name(slug), [], new_etag
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    meta = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    name = (meta or {}).get("name") or _slug_to_name(slug)
    jobs = []
    for j in d["jobs"]:
        content = j.get("content") or ""
        jobs.append({"title": j.get("title", ""), "location": (j.get("location") or {}).get("name", "") or "",
                     "url": j.get("absolute_url", ""), "job_type": None,
                     "published": _epoch_or_iso(j.get("updated_at")),
                     "experience": extract_experience_from_jd(content)})
    return name, jobs, new_etag

def fetch_lever(slug, etag=None):
    d, new_etag = _get_text_with_etag(f"https://api.lever.co/v0/postings/{slug}?mode=json", etag=etag)
    if d is None:
        return None
    if not d:  # 304
        return _slug_to_name(slug), [], new_etag
    if not isinstance(d, list):
        return None
    jobs = []
    for j in d:
        desc = j.get("descriptionPlain") or ""
        jobs.append({"title": j.get("text", ""), "location": (j.get("categories") or {}).get("location", "") or "",
                     "url": j.get("hostedUrl", ""), "job_type": (j.get("categories") or {}).get("commitment"),
                     "published": _epoch_or_iso(j.get("createdAt")),
                     "experience": extract_experience_from_jd(desc)})
    return _slug_to_name(slug), jobs, new_etag

def fetch_ashby(slug, etag=None):
    """Ashby public job-board API. NOTE: the posted date is `publishedAt` -- there is no
    `publishedDate` key in the response. Reading the wrong name silently gave EVERY Ashby
    job published=None, which the delivery freshness gate ($gte skips nulls) then dropped,
    so the whole platform was ingested but never deliverable. `publishedDate` is kept as a
    fallback only in case the API ever adds it."""
    d, new_etag = _get_text_with_etag(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false", etag=etag)
    if d is None:
        return None
    if not d:  # 304
        return _slug_to_name(slug), [], new_etag
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    jobs = []
    for j in d["jobs"]:
        desc = j.get("descriptionPlain") or ""
        jobs.append({"title": j.get("title", ""), "location": j.get("location", "") or "",
                     "url": j.get("jobUrl") or j.get("applicationUrl") or "",
                     "job_type": j.get("employmentType"),
                     "published": _epoch_or_iso(j.get("publishedAt") or j.get("publishedDate")),
                     "experience": extract_experience_from_jd(desc)})
    return _slug_to_name(slug), jobs, new_etag

def fetch_smartrecruiters(slug, etag=None):
    d, new_etag = _get_text_with_etag(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100", etag=etag)
    if d is None:
        return None
    if not d:  # 304
        return _slug_to_name(slug), [], new_etag
    if not isinstance(d, dict) or "content" not in d:
        return None
    # SmartRecruiters needs an extra per-posting detail GET to read the JD for experience.
    # Only spend it on postings that would actually survive the pipeline (India + tech) AND
    # whose structured experienceLevel didn't already resolve, and pace it (serial + jitter)
    # so a single board can't hammer the API. This avoids the N+1 blowup (a detail GET for
    # every posting incl. non-India/non-tech) and the IP-throttle risk that comes with it.
    from src.pipeline.categorize import is_india, classify_category
    jobs = []
    for j in d["content"]:
        loc = j.get("location") or {}
        loc_str = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        title = j.get("name", "")
        exp_level = (j.get("experienceLevel") or {}).get("label", "")
        post_id = j.get("id")
        jd_text = ""
        # Fall back to the JD only when the structured level didn't resolve, and only for a
        # posting that passes the India + tech gate the adapter will apply anyway.
        if (post_id and smartrecruiters_exp(exp_level) is None
                and is_india(loc_str) and classify_category(title) is not None):
            try:
                detail = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{post_id}")
                sections = ((detail or {}).get("jobAd") or {}).get("sections") or {}
                jd_text = sections.get("jobDescription", {}).get("text", "") or ""
                qual = sections.get("qualifications", {}).get("text", "") or ""
                if qual:
                    jd_text = (jd_text + " " + qual).strip()
            except Exception:
                pass
            time.sleep(random.uniform(0.2, 0.6))   # steady pace — one posting at a time
        exp = smartrecruiters_exp(exp_level, jd_text)
        jobs.append({"title": title, "location": loc_str,
                     "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}" if j.get("id") else "",
                     "job_type": (j.get("typeOfEmployment") or {}).get("label"),
                     "published": _epoch_or_iso(j.get("releasedDate")),
                     "experience": exp})
    return _slug_to_name(slug), jobs, new_etag

def fetch_workable(slug, etag=None):
    # Workable API does not support ETag — always full fetch.
    d = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    name = d.get("name") or _slug_to_name(slug)
    jobs = []
    for j in d["jobs"]:
        desc = j.get("description") or ""
        jobs.append({"title": j.get("title", ""),
                     "location": ", ".join(x for x in [j.get("city"), j.get("country")] if x),
                     "url": j.get("url") or j.get("application_url") or "",
                     "job_type": j.get("employment_type"), "published": _epoch_or_iso(j.get("published_on")),
                     "experience": extract_experience_from_jd(desc)})
    return name, jobs, None

def _bz_part(v):
    if isinstance(v, dict):
        return str(v.get("name") or "")
    return str(v) if v else ""

def fetch_breezy(slug, etag=None):
    d, new_etag = _get_text_with_etag(f"https://{slug}.breezy.hr/json", etag=etag)
    if d is None:
        return None
    if not d:  # 304
        return _slug_to_name(slug), [], new_etag
    if not isinstance(d, list):
        return None
    jobs = []
    for j in d:
        loc = j.get("location") or {}
        if isinstance(loc, dict):
            loc_str = ", ".join(p for p in [_bz_part(loc.get("city")), _bz_part(loc.get("state")),
                                            _bz_part(loc.get("country"))] if p)
        else:
            loc_str = str(loc)
        jt = j.get("type")
        desc = j.get("description") or ""
        jobs.append({"title": j.get("name", ""), "location": loc_str,
                     "url": j.get("url") or f"https://{slug}.breezy.hr/p/{j.get('_id', '')}",
                     "job_type": jt.get("name") if isinstance(jt, dict) else jt,
                     "published": _epoch_or_iso(j.get("published_date")),
                     "experience": extract_experience_from_jd(desc)})
    return _slug_to_name(slug), jobs, new_etag

_KEKA_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

def fetch_keka(slug, etag=None):
    """Keka (Indian HRMS, small/mid India cos). 2-step: careers page has a portal
    GUID -> the embedjobs API returns rich jobs (publishedOn ISO, jobLocations w/ country).
    Keka API does not support ETag — always full fetch."""
    html = _get_text(f"https://{slug}.keka.com/careers/", timeout=15)
    if not html:
        return None
    m = _KEKA_GUID.search(html)
    if not m:
        return None
    d = _get_json(f"https://{slug}.keka.com/careers/api/embedjobs/default/active/{m.group(0)}")
    raw = d if isinstance(d, list) else ((d or {}).get("data") or (d or {}).get("jobs") or [])
    if not raw:
        return None
    jobs = []
    for j in raw:
        locs = [x for x in (j.get("jobLocations") or []) if isinstance(x, dict)]
        loc_str = ", ".join(filter(None, [locs[0].get("city"), locs[0].get("state"),
                                          locs[0].get("countryName")])) if locs else ""
        jobs.append({"title": j.get("title", ""), "location": loc_str,
                     "url": f"https://{slug}.keka.com/careers/jobdetails/{j.get('id')}",
                     "job_type": j.get("jobType"), "published": _epoch_or_iso(j.get("publishedOn"))})
    return _slug_to_name(slug), jobs, None

def _post_json_body(url, payload, timeout=15):
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"User-Agent": UA, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return json.loads(r.read().decode("utf-8", "replace")) if r.status == 200 else None
    except Exception:
        return None

def _zoho_date(v):
    for fmt in ("%d/%m/%Y", "%m/%d/%Y"):   # tenant locale varies; India tends DD/MM
        try:
            return datetime.strptime(str(v), fmt).replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return None

def fetch_zoho(slug, etag=None):
    """Zoho Recruit (huge among Indian SMBs) — public career API, no auth.
    Zoho API does not support ETag — always full fetch."""
    d = _get_json(f"https://{slug}.zohorecruit.com/recruit/v2/public/Job_Openings"
                  f"?pagename=Careers&source=CareerSite&extra_fields=%5B%22Date_Opened%22%5D")
    raw = (d or {}).get("data") if isinstance(d, dict) else None
    if not raw:
        return None
    jobs = []
    for j in raw:
        loc = ", ".join(filter(None, [j.get("City"), j.get("State"), j.get("Country")]))
        jobs.append({"title": j.get("Posting_Title") or j.get("Job_Opening_Name", ""), "location": loc,
                     "url": j.get("$url") or f"https://{slug}.zohorecruit.com/jobs/Careers",
                     "job_type": j.get("Job_Type"), "published": _zoho_date(j.get("Date_Opened"))})
    return _slug_to_name(slug), jobs, None

def fetch_greythr(slug, etag=None):
    """greytHR Recruit (Indian HRMS) — public POST career API. India-native, so no
    location names (they're IDs) -> label India; the API's created_at is a real date.
    greytHR API does not support ETag — always full fetch."""
    d = _post_json_body(f"https://{slug}.greythr.com/hire/api/career/published_jobs/", {})
    raw = (d or {}).get("data") if isinstance(d, dict) else None
    if not raw:
        return None
    jobs = [{"title": j.get("title", ""), "location": "India",
             "url": f"https://{slug}.greythr.com/hire/jobs/{j.get('slug') or j.get('id')}",
             "job_type": j.get("job_type"), "published": _epoch_or_iso(j.get("created_at"))} for j in raw]
    return _slug_to_name(slug), jobs, None

def fetch_zappyhire(slug, etag=None):
    """Zappyhire (small Ernakulam ATS, India). Public jobsearch API.
    Zappyhire API does not support ETag — always full fetch."""
    d = _get_json(f"https://{slug}.zappyhire-multitenant-be-prod.zappyhire.com/api/jobs/jobsearch/?page=1&page_size=50")
    hits = ((d or {}).get("results") or {}).get("hits") if isinstance(d, dict) else None
    if not hits:
        return None
    jobs = []
    for h in hits:
        src = h.get("_source") or {}
        sort = h.get("sort") or []
        pub = None
        if sort and isinstance(sort[0], (int, float)):
            try:
                pub = datetime.fromtimestamp(sort[0] / 1000, tz=timezone.utc)
            except Exception:
                pub = None
        jobs.append({"title": src.get("title", ""), "location": src.get("location") or "India",
                     "url": f"https://recruitcareers.zappyhire.com/{slug}?job={src.get('job')}",
                     "job_type": src.get("job_type"), "published": pub})
    return _slug_to_name(slug), jobs, None

FETCHERS = {"gh": fetch_greenhouse, "lv": fetch_lever, "as": fetch_ashby, "sr": fetch_smartrecruiters,
            "wk": fetch_workable, "bz": fetch_breezy, "ke": fetch_keka, "zr": fetch_zoho, "gt": fetch_greythr,
            "zp": fetch_zappyhire}
ATS_NAME = {"gh": "greenhouse", "lv": "lever", "as": "ashby", "sr": "smartrecruiters", "wk": "workable",
            "bz": "breezy", "ke": "keka", "zr": "zoho", "gt": "greythr", "zp": "zappyhire"}
ATS_SOURCE = {"gh": "greenhouse.io", "lv": "lever.co", "as": "ashbyhq.com", "sr": "smartrecruiters.com",
              "wk": "workable.com", "bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com",
              "gt": "greythr.com", "zp": "zappyhire.com"}


# ------------------------- helpers -------------------------
def _slug_to_name(slug):
    return re.sub(r"[-_]+", " ", slug).strip().title()

def _epoch_or_iso(v):
    """Parse a real posted date from an epoch OR an ISO string. Returns None if unparseable
    (caller decides fallback) — NEVER silently stamp now() here, or the freshness gate +
    ghost-age signal break. Epoch may arrive as SECONDS (10-digit) or MILLIS (13-digit); a
    blind /1000 stamped a seconds value at ~1970, which the 24h freshness gate then silently
    dropped — so normalize by magnitude instead."""
    if not v:
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            n = float(v)
            if n >= 1e12:            # epoch millis -> seconds; a genuine seconds value stays as-is
                n /= 1000.0
            return datetime.fromtimestamp(n, tz=timezone.utc)
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ------------------------- registry (ats_boards collection) -------------------------
def _boards_col():
    return Database().db["ats_boards"]

# Board discovery + probing moved out of the app: BigQuery seeds the Mongo catalog and
# the SQLite polling engine (src/registry) scrapes + tiers. This module is fetch-only now.
