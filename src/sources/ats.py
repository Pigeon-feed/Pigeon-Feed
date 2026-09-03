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
import threading
import json
import time
import random
import hashlib
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone

from src.config import logger
from src.database.db import Database
from src.pipeline.experience import extract_experience_from_jd, smartrecruiters_exp

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
# The four-part version the real browser sends. `UA` above is MALFORMED -- Chrome never emits a
# bare "Chrome/124" -- and at least one vendor parses it: iCIMS answers `405 Human Verification`
# to "Chrome/124" and 200 to "Chrome/124.0.0.0", same IP, same second, nothing else changed.
# The ten legacy fetchers keep `UA` because they are working and a shared-UA change would touch
# every board at once; new fetchers use this one. Worth unifying deliberately, not as a
# side effect (see docs/sources-and-adapters.md).
UA_FULL = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/124.0.0.0 Safari/537.36")
_CTX = ssl.create_default_context()
_local = threading.local()


# Which browser each fingerprint-gated platform must be impersonated as. THE VALUES ARE
# MEASURED, NOT PREFERENCES, and the two platforms here disagree -- so this cannot collapse
# into one shared default:
#   icims       chrome124 clears its wall; chrome110 does not.
#   hirebridge  chrome124 is the ONE profile it refuses (a 12KB "Blocked - Sorry for the
#               inconvenience" page); chrome120, firefox133, safari17_0 and edge101 all get
#               the real 48KB careers page from the same IP, same second.
# That second one cost a wrong conclusion once already: HireBridge was written off as
# IP-blocked on 2026-08-29 because chrome124 -- the profile iCIMS needs -- was the only one
# tried. Re-check with several profiles before calling a host blocked.
#   taleo       not fingerprint-gated at all -- six profiles return identical responses --
#               but it shares this transport, so it is named here rather than defaulting.
CFFI_PROFILE = {"icims": "chrome124", "hirebridge": "chrome120", "taleo": "chrome120"}


def _cffi_session(profile="chrome124"):
    """One curl_cffi impersonating session PER THREAD, PER PROFILE.

    Thread-local because curl_cffi sessions are NOT thread-safe and the ATS adapter fetches one
    board per pool thread (sharing one session across a pool was the original Workday bug).
    Keyed by profile too, so the two platforms above cannot end up sharing a session built for
    the wrong fingerprint.
    """
    cache = getattr(_local, "cffi", None)
    if cache is None:
        cache = _local.cffi = {}
    s = cache.get(profile)
    if s is None:
        from curl_cffi import requests as creq
        s = cache[profile] = creq.Session(impersonate=profile)
    return s


_cffi_missing_logged = False


def _cffi_text(url, timeout=25, profile="chrome124"):
    """GET through the impersonating session. Returns body text, or None on any failure --
    the same contract as `_get_text`, so the None-is-a-health-verdict rule still holds.

    ONE failure is called out separately: curl_cffi not being importable. Folded into the
    generic None it is indistinguishable from "this board is dead", and the consequence is
    silent and permanent -- every iCIMS board returns None, collects a consecutive failure per
    poll, and is DEACTIVATED on the 8th, so a missing wheel quietly retires a whole platform
    from the catalog. It is logged once, loudly, with its own status so it can be alerted on
    and can never be read as a board verdict. (The rule from the hardening checklist: tell a
    block from a dead dependency from a quiet day.)
    """
    global _cffi_missing_logged
    try:
        r = _cffi_session(profile).get(url, timeout=timeout)
        return r.text if r.status_code == 200 else None
    except ImportError:
        if not _cffi_missing_logged:
            _cffi_missing_logged = True
            logger.error("curl_cffi is not importable — every board on a curl_cffi platform "
                         "(iCIMS) will read as a FETCH FAILURE, not as an empty board",
                         extra={"service": "AtsSource", "operation": "cffi_session",
                                "event_category": "source", "status": "dependency_missing"})
        return None
    except Exception:
        return None


def _get_text_ua(url, timeout=20, ua=None):
    """`_get_text` with a caller-chosen User-Agent (see UA_FULL)."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": ua or UA_FULL})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.read().decode("utf-8", "replace") if r.status == 200 else None
    except Exception:
        return None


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


def _uniq_url(primary, ident, build):
    """Return a URL that is UNIQUE TO THIS JOB, or "" if one can't be constructed.

    The job _id is md5(url) (pipeline/db.add_jobs), so a URL that is merely *board*-unique
    is a silent data-loss bug: every posting on the board hashes to the same _id, the
    within-batch dedup keeps exactly one, `$setOnInsert` no-ops the rest, and a whole
    company's board collapses to a single posting. That is what a bare careers-page
    fallback, or a template with a missing id interpolated as the literal "None"
    (".../jobdetails/None", "?job=None"), actually does.

    Returning "" is the SAFE failure instead: the adapter skips falsy URLs
    (adapters/ats.py `if not url ... continue`), so a job with no resolvable id costs
    exactly that one posting rather than the entire board.
    """
    p = str(primary or "").strip()
    if p:
        return p
    i = "" if ident is None else str(ident).strip()
    if not i or i.lower() == "none":
        return ""
    return build(i)


# ------------------------- per-ATS fetchers -------------------------
# each returns (company_name, [ {title, location, url, job_type} ], new_etag)
# or None if the board doesn't exist
#
# RETURNING None IS A HEALTH VERDICT, NOT "no jobs". The adapter maps None to `ok: False`,
# which registry.apply_result treats as a FETCH ERROR: consecutive_failures += 1, exponential
# backoff, and `is_active=0` (board permanently deactivated) on the 8th one. An alive company
# that simply has no openings right now must therefore return `(name, [], etag)` -- that path
# records last_status='empty', keeps failures at 0, and lets the probation/dormant cadence park
# the board instead of killing it. Most small Indian firms are empty most of the time, so
# conflating the two silently prunes the healthy long tail of the catalog.
#
# The rule every fetcher below follows: the HTTP layer (`_get_json`/`_get_text`/`_post_json_body`)
# returns None only on transport/parse failure -- that is the ONLY thing that may become None
# here. A response that arrived and parsed means the board is alive, however few jobs it holds.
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
    """SmartRecruiters public postings API. Two recall fixes live here.

    1. PAGINATION. The old call was a single `?limit=100` with no offset loop, so every
       board with >100 postings was silently truncated at 100. Measured across the 97
       India-flagged SmartRecruiters boards in the catalog: 62 were truncated, and 40,923
       of 48,308 available postings (85%) were never fetched at all. Worst single board
       returned 100 of 5,708. `offset` is confirmed to advance (disjoint ids per page).

    2. SERVER-SIDE INDIA SCOPE (`country=in`). Lets the API do the geo filter, so a big
       board pages through ~670 postings instead of ~5,700. Verified equivalent to the
       adapter's client-side is_india() on 3 boards — freshworks 53/53, version1 41/41,
       iqeq 36/36, zero difference in either direction.
       TRADE-OFF: a global-remote posting filed under another country is no longer seen,
       which is_india() would have accepted (it treats "Remote, Anywhere" as India-eligible).
       None appeared in the sample, and the alternative is re-accepting the 85% loss. Set
       ATS_SR_COUNTRY="" to fetch unscoped and filter client-side instead.
    """
    from src.config import Config
    country = (getattr(Config, "ATS_SR_COUNTRY", "in") or "").strip()
    scope = f"&country={country}" if country else ""
    max_pages = max(1, getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30))
    page_size = 100
    base = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"

    # Page 0 keeps the ETag path (only the first page is conditional; the rest are plain).
    d, new_etag = _get_text_with_etag(f"{base}?limit={page_size}&offset=0{scope}", etag=etag)
    if d is None:
        return None
    if not d:  # 304
        return _slug_to_name(slug), [], new_etag
    if not isinstance(d, dict) or "content" not in d:
        return None
    content = list(d.get("content") or [])
    total = d.get("totalFound")
    for page in range(1, max_pages):
        # `totalFound` is normally present, but never REQUIRE it -- if it's ever absent the
        # short-page check alone must still terminate the loop (and must not stop it early).
        if total is not None and len(content) >= total:
            break                       # have everything the API says exists
        if len(content) < page * page_size:
            break                       # last page came back short -> that was the end
        nxt = _get_json(f"{base}?limit={page_size}&offset={page * page_size}{scope}")
        chunk = (nxt or {}).get("content") if isinstance(nxt, dict) else None
        if not chunk:
            break
        content.extend(chunk)
    if total and len(content) < total:
        logger.warning("smartrecruiters board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_smartrecruiters",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(content),
                              "available": total, "max_pages": max_pages})

    # SmartRecruiters needs an extra per-posting detail GET to read the JD for experience.
    # Only spend it on postings that would actually survive the pipeline (India + tech) AND
    # whose structured experienceLevel didn't already resolve, and pace it (serial + jitter)
    # so a single board can't hammer the API. This avoids the N+1 blowup (a detail GET for
    # every posting incl. non-India/non-tech) and the IP-throttle risk that comes with it.
    # Pagination raised the India yield per board from ~3 to ~170, so the budget below is
    # what stops that serial+sleep loop from dominating the run; over-budget postings keep
    # their structured experienceLevel and simply lose the JD fallback.
    from src.pipeline.categorize import is_india, classify_category
    detail_budget = max(0, getattr(Config, "ATS_SR_MAX_DETAIL_FETCHES", 40))
    jobs = []
    for j in content:
        loc = j.get("location") or {}
        loc_str = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        title = j.get("name", "")
        exp_level = (j.get("experienceLevel") or {}).get("label", "")
        post_id = j.get("id")
        jd_text = ""
        # Fall back to the JD only when the structured level didn't resolve, and only for a
        # posting that passes the India + tech gate the adapter will apply anyway.
        if (post_id and detail_budget > 0 and smartrecruiters_exp(exp_level) is None
                and is_india(loc_str) and classify_category(title) is not None):
            detail_budget -= 1
            try:
                detail = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{post_id}")
                sections = ((detail or {}).get("jobAd") or {}).get("sections") or {}
                jd_text = sections.get("jobDescription", {}).get("text", "") or ""
                qual = sections.get("qualifications", {}).get("text", "") or ""
                if qual:
                    jd_text = (jd_text + " " + qual).strip()
            except Exception:
                # Not fatal -- the posting keeps its structured experienceLevel. But swallowing
                # this silently meant a board-wide or API-wide detail outage looked identical to
                # "no JD available", so experience quality could rot with zero signal.
                logger.warning("smartrecruiters JD detail fetch failed", extra={
                    "service": "AtsSource", "operation": "fetch_smartrecruiters_detail",
                    "event_category": "source", "status": "error",
                    "board_slug": slug[:80]}, exc_info=True)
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
                     "url": _uniq_url(j.get("url"), j.get("_id"),
                                      lambda i: f"https://{slug}.breezy.hr/p/{i}"),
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
    if d is None:
        return None            # transport/parse failure -> genuinely unhealthy
    raw = d if isinstance(d, list) else ((d or {}).get("data") or (d or {}).get("jobs") or [])
    jobs = []
    for j in raw:
        if not isinstance(j, dict):
            continue
        locs = [x for x in (j.get("jobLocations") or []) if isinstance(x, dict)]
        loc_str = ", ".join(filter(None, [locs[0].get("city"), locs[0].get("state"),
                                          locs[0].get("countryName")])) if locs else ""
        jobs.append({"title": j.get("title", ""), "location": loc_str,
                     "url": _uniq_url(None, j.get("id"),
                                      lambda i: f"https://{slug}.keka.com/careers/jobdetails/{i}"),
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

_ZOHO_DMY = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")

def _zoho_date_order(rows):
    """Decide DD/MM vs MM/DD for THIS tenant from its own data.

    Zoho's `Date_Opened` is a bare "03/19/2024" with no locale marker, and the tenant
    locale genuinely varies (the one live sample checked was MM/DD, despite the old code
    commenting "India tends DD/MM"). Trying DD/MM blindly first is only safe when the day
    is >12 -- an invalid month makes it fall through. When BOTH parts are <=12 both formats
    parse and the wrong one wins silently, mis-dating by up to ~11 months ("01/07/2026" is
    7 Jan under DD/MM but 1 Jul under MM/DD). A job read as months old is dropped by the
    delivery freshness gate and never delivered -- the same failure mode as the Ashby
    `publishedAt` bug, just probabilistic instead of total.

    So: scan the WHOLE board for one unambiguous date (a part >12 can only be the day) and
    let it pin the order for every row. Only if the board is entirely ambiguous do we fall
    back to the DD/MM-first India default.
    """
    for r in rows:
        if not isinstance(r, dict):
            continue
        m = _ZOHO_DMY.match(str(r.get("Date_Opened") or ""))
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12 and b <= 12:
            return ("%d/%m/%Y", "%m/%d/%Y")   # first part must be the day -> DD/MM tenant
        if b > 12 and a <= 12:
            return ("%m/%d/%Y", "%d/%m/%Y")   # second part must be the day -> MM/DD tenant
    return ("%d/%m/%Y", "%m/%d/%Y")

def _zoho_date(v, order=("%d/%m/%Y", "%m/%d/%Y")):
    for fmt in order:
        try:
            return datetime.strptime(str(v), fmt).replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return None

def fetch_zoho(slug, etag=None):
    """Zoho Recruit (huge among Indian SMBs) — public career API, no auth.
    Zoho API does not support ETag — always full fetch.

    `$url` is present on every posting observed live, but when it is absent the old
    fallback was a bare careers page — identical for every job on the board, which
    collapsed the whole board to one posting (see _uniq_url). `id` is always present and
    yields a real per-job permalink."""
    d = _get_json(f"https://{slug}.zohorecruit.com/recruit/v2/public/Job_Openings"
                  f"?pagename=Careers&source=CareerSite&extra_fields=%5B%22Date_Opened%22%5D")
    if d is None:
        return None            # transport/parse failure -> genuinely unhealthy
    raw = ((d.get("data") if isinstance(d, dict) else None) or [])
    order = _zoho_date_order(raw)
    jobs = []
    for j in raw:
        if not isinstance(j, dict):
            continue
        loc = ", ".join(filter(None, [j.get("City"), j.get("State"), j.get("Country")]))
        jobs.append({"title": j.get("Posting_Title") or j.get("Job_Opening_Name", ""), "location": loc,
                     "url": _uniq_url(j.get("$url"), j.get("id"),
                                      lambda i: f"https://{slug}.zohorecruit.com/jobs/Careers/{i}"),
                     "job_type": j.get("Job_Type"),
                     "published": _zoho_date(j.get("Date_Opened"), order)})
    return _slug_to_name(slug), jobs, None

def fetch_greythr(slug, etag=None):
    """greytHR Recruit (Indian HRMS) — public POST career API. India-native, so no
    location names (they're IDs) -> label India; the API's created_at is a real date.
    greytHR API does not support ETag — always full fetch."""
    d = _post_json_body(f"https://{slug}.greythr.com/hire/api/career/published_jobs/", {})
    if d is None:
        return None            # transport/parse failure -> genuinely unhealthy
    raw = [j for j in ((d.get("data") if isinstance(d, dict) else None) or [])
           if isinstance(j, dict)]
    jobs = [{"title": j.get("title", ""), "location": "India",
             "url": _uniq_url(None, j.get("slug") or j.get("id"),
                              lambda i: f"https://{slug}.greythr.com/hire/jobs/{i}"),
             "job_type": j.get("job_type"), "published": _epoch_or_iso(j.get("created_at"))} for j in raw]
    return _slug_to_name(slug), jobs, None

# Elasticsearch sorts documents missing the sort field to Long.MIN_VALUE; it means
# "no value", not "epoch -292 million years".
_ES_NULL_SORT = -(2 ** 63) + 1


def fetch_zappyhire(slug, etag=None):
    """Zappyhire (small Ernakulam ATS, India). Public jobsearch API.
    Zappyhire API does not support ETag — always full fetch.

    PAGINATED. The old call was a single literal `?page=1&page_size=50` with no loop, so
    any board with >50 postings was silently truncated. No live Zappyhire tenant was
    reachable when this was written (0 of ~100 candidate slugs resolved), so the response's
    total-count field name is UNVERIFIED — the loop therefore terminates on observable
    facts only: a short page, an empty page, no new ids, or the page cap. It never trusts a
    count field it cannot confirm exists."""
    from src.config import Config
    page_size = 50
    max_pages = max(1, getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30))
    jobs, seen_ids, truncated, reached = [], set(), False, False
    for page in range(1, max_pages + 1):
        d = _get_json(f"https://{slug}.zappyhire-multitenant-be-prod.zappyhire.com"
                      f"/api/jobs/jobsearch/?page={page}&page_size={page_size}")
        if page == 1:
            if d is None:
                return None        # transport/parse failure on page 1 -> genuinely unhealthy
            reached = True         # the board answered; zero hits just means zero openings
        hits = ((d or {}).get("results") or {}).get("hits") if isinstance(d, dict) else None
        if not hits:
            break
        new_on_page = 0
        for h in hits:
            if not isinstance(h, dict):
                continue
            src = h.get("_source") or {}
            jid = src.get("job")
            if jid is not None and jid in seen_ids:
                continue          # API ignored `page` and replayed page 1 -> stop below
            if jid is not None:
                seen_ids.add(jid)
            new_on_page += 1
            # Route through _epoch_or_iso rather than a blind /1000: it normalizes by
            # MAGNITUDE, so if this sort key ever arrives in seconds instead of millis the
            # date doesn't silently land in 1970 and get dropped by the freshness gate.
            # (Live data is currently millis; this keeps it consistent with every other
            # fetcher, all of which already go through the same helper.)
            # The backend is Elasticsearch, which emits Long.MIN_VALUE as the sort value for
            # a document that has NO value for the sort field -- 73 of 810 postings on one
            # live board. Rejecting it explicitly beats relying on the epoch conversion to
            # throw: same answer (published=None, never a faked date), stated on purpose.
            sort = h.get("sort") or []
            raw_sort = sort[0] if sort and isinstance(sort[0], (int, float)) else None
            pub = _epoch_or_iso(raw_sort) if raw_sort is not None and raw_sort > _ES_NULL_SORT else None
            jobs.append({"title": src.get("title", ""), "location": src.get("location") or "India",
                         "url": _uniq_url(None, jid,
                                          lambda i: f"https://recruitcareers.zappyhire.com/{slug}?job={i}"),
                         "job_type": src.get("job_type"), "published": pub})
        if new_on_page == 0 or len(hits) < page_size:
            break                 # replayed page or last page -> done
        if page == max_pages:
            truncated = True      # hit the cap with a full page still coming
    if truncated:
        logger.warning("zappyhire board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_zappyhire",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(jobs),
                              "max_pages": max_pages})
    if not reached:
        return None
    return _slug_to_name(slug), jobs, None

# ------------------------- iCIMS / Trakstar / SuccessFactors -------------------------
# Added 2026-08-29. All three are per-company boards addressed by a single slug, so they are
# FETCHERS here rather than adapters of their own -- see docs/sources-and-adapters.md for the
# rule that decides which a platform needs.

_ICIMS_CARD = re.compile(r'<li class="iCIMS_JobCardItem">(.*?)</li>', re.S)
_ICIMS_ANCHOR = re.compile(r'<a\s+href="([^"]+)"[^>]*class="iCIMS_Anchor"[^>]*>.*?<h3[^>]*>\s*(.*?)\s*</h3>', re.S)
# Location, keyed on the ACCESSIBILITY LABEL rather than on layout.
#
# iCIMS renders the location wherever the tenant's theme puts it -- one live tenant uses a
# header column (`col-xs-6 header left`), another buries it in `additionalFields` as a
# `iCIMS_JobHeaderTag` behind a map-marker glyph. A layout-keyed regex found the first and
# returned "" for the second, and an empty location fails `is_india`, so that tenant's every
# posting was dropped as non-India: a silent total loss, on a board that looked healthy.
#
# What IS constant is the screen-reader label iCIMS emits for the field ("Location" or
# "Job Locations") -- it is accessibility markup, not theme configuration. Match that, then
# take the next span that carries text, whatever wrapper the theme put in between.
_ICIMS_LOC = re.compile(
    r'field-label"[^>]*>\s*(?:Job\s+)?Locations?\s*</span>.*?<span[^>]*>\s*([^<]+?)\s*</span>',
    re.S | re.I)
_LD_JSON = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S)


def _strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


# iCIMS writes locations as hyphen-delimited codes -- "US-OH-Dayton", "APJ-IN-TG-Hyderabad",
# "MY-Kuala Lumpur-Kuala Lumpur", "APJ-IN-Remote" -- optionally prefixed with a super-region.
_ICIMS_REGIONS = frozenset({"apj", "apac", "emea", "amer", "amers", "latam", "na", "anz", "eu"})
# iCIMS writes these into address fields it has no value for. They are not places.
_ICIMS_PLACEHOLDERS = frozenset({"UNAVAILABLE", "N/A", "NA", "NONE", "-", "TBD"})
# Subdomain decoration that is not the company: careers-quest -> Quest.
_ICIMS_AFFIXES = ("careers-", "career-", "jobs-", "job-", "-careers", "-career", "-jobs")


def _icims_location(raw):
    """Make an iCIMS location string one that `is_india` can judge correctly.

    The problem this solves is "APJ-IN-Remote": a genuine India remote role that the shared
    gate rejects, because the only India token in it is the bare country code `IN` -- and
    `is_india` deliberately does NOT match bare two-letter codes. It must not start: "US-IN-
    Indianapolis" is Indiana, and accepting `IN` anywhere would drop the whole state of
    Indiana into India. That is the airport-code bug family, and relaxing the gate is
    forbidden.

    POSITION is what disambiguates, and position is knowledge about iCIMS's format -- so it
    belongs here, in the fetcher, not in the shared gate. The country code is the FIRST
    segment, unless the first segment is a super-region, in which case it is the second.
    `US-IN-Indianapolis` therefore reads country=US (Indiana never consulted), while
    `APJ-IN-Remote` reads country=IN.

    When the country resolves to India, ", India" is appended so the unmodified gate sees a
    real country name. Everything else is passed through untouched.
    """
    v = str(raw or "").strip()
    if not v:
        return ""
    parts = [p.strip() for p in v.split("-") if p.strip()]
    if not parts:
        return v
    if len(parts) > 1 and parts[0].lower() in _ICIMS_REGIONS:
        parts = parts[1:]
    if parts and parts[0].upper() == "IN":
        return f"{v}, India"
    return v


def fetch_icims(slug, etag=None):
    """iCIMS career site. slug is the SUBDOMAIN LABEL, e.g. "careers-intrepidsolutions".

    TWO-STEP, and it has to be: the listing card carries title + location + url and NO DATE
    (the card's optional field set is tenant-configured; the one live tenant checked exposes
    ID and Category only, and its sort menu offers no date column at all). The posting date
    lives on the job page as a JSON-LD `JobPosting` -- `datePosted`, plus the full description
    and a structured `jobLocation`. So the listing is what the India+tech gate runs on, and a
    detail GET is spent ONLY on the survivors -- the SmartRecruiters N+1 rule, for the same
    reason.

    TRANSPORT: curl_cffi, not urllib. iCIMS answers urllib 405 "Human Verification" on every
    header combination tried, including the exact UA that curl_cffi gets a 200 with, so the
    block is on the TLS/HTTP2 fingerprint. `chrome124` clears it and `chrome110` does not.
    A posting whose detail GET is skipped (over budget) keeps published=None -- stored, never
    delivered -- which is the honest outcome, never a now() guess.
    """
    from src.config import Config
    from src.pipeline.categorize import is_india, classify_category
    base = f"https://{slug}.icims.com"
    max_pages = max(1, getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30))
    detail_budget = max(0, getattr(Config, "ATS_ICIMS_MAX_DETAIL_FETCHES", 40))
    # Server-side location scope. iCIMS boards are overwhelmingly US, so without this a big
    # board spends its whole page budget on rows the India gate will reject -- and any India
    # roles sitting past the cap are never seen at all. Verified live: one tenant went 20 rows
    # -> 3, all of them Indian. "" fetches unscoped.
    scope = (getattr(Config, "ATS_ICIMS_LOCATION", "India") or "").strip()
    scope_q = f"&searchLocation={urllib.parse.quote(scope)}" if scope else ""

    rows, seen_urls, reached, truncated = [], set(), False, False
    for page in range(max_pages):
        html = _cffi_text(f"{base}/jobs/search?ss=1&in_iframe=1&pr={page}{scope_q}")
        if page == 0:
            if html is None:
                return None          # page 1 unreachable -> a real health failure
            reached = True           # the site answered; zero cards just means zero openings
        if not html:
            break
        cards = _ICIMS_CARD.findall(html)
        if not cards:
            break
        new_on_page = 0
        for c in cards:
            m = _ICIMS_ANCHOR.search(c)
            if not m:
                continue
            url = m.group(1).strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            new_on_page += 1
            loc_m = _ICIMS_LOC.search(c)
            rows.append({"title": _strip_tags(m.group(2)), "url": url,
                         "location": _icims_location(
                             _strip_tags(loc_m.group(1)) if loc_m else "")})
        if new_on_page == 0:
            break                    # the site ignored `pr` and replayed a page
        if page == max_pages - 1:
            truncated = True
    if not reached:
        return None
    if scope and not rows:
        # Cannot tell "no India roles here" from "the location filter did not work on this
        # tenant" -- both are zero rows. Say which question is open, so a board that should
        # have India roles and shows none points at the scope rather than at nothing.
        logger.info("icims board returned nothing under the location scope",
                    extra={"service": "AtsSource", "operation": "fetch_icims",
                           "event_category": "source", "status": "scoped_empty",
                           "board_slug": slug[:80], "scope": scope})
    if truncated:
        logger.warning("icims board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_icims",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(rows),
                              "max_pages": max_pages})

    jobs, spent, skipped = [], 0, 0
    for r in rows:
        pub, exp, jd_loc = None, None, ""
        # Same rule as SmartRecruiters: buy the detail only for a posting that would survive
        # the pipeline anyway. Non-India and non-tech rows are the overwhelming majority of a
        # global board, and a GET for each of them is the N+1 blowup plus an IP throttle.
        if detail_budget > 0 and is_india(r["location"]) and classify_category(r["title"]) is not None:
            if spent >= detail_budget:
                skipped += 1
            else:
                spent += 1
                d = _icims_detail(r["url"])
                if d:
                    pub, exp, jd_loc = d
                time.sleep(random.uniform(0.2, 0.6))   # one posting at a time, same host
        jobs.append({"title": r["title"], "location": jd_loc or r["location"],
                     "url": r["url"], "job_type": None,
                     "published": pub, "experience": exp})
    if skipped:
        # Silence here would look identical to "iCIMS has no dates": the rows still ship, they
        # just ship undeliverable. Say so, so the budget can be raised against real evidence.
        logger.warning("icims detail budget exhausted — those postings carry no date",
                       extra={"service": "AtsSource", "operation": "fetch_icims",
                              "event_category": "source", "status": "budget_exhausted",
                              "board_slug": slug[:80], "skipped": skipped,
                              "budget": detail_budget})
    return _slug_to_name(_icims_company(slug)), jobs, None


def _icims_company(slug):
    """careers-quest -> quest. The subdomain almost always carries a `careers-`/`jobs-` affix,
    which otherwise ends up in the company name on every board ("Careers Quest")."""
    v = str(slug or "").strip().lower()
    for a in _ICIMS_AFFIXES:
        if a.startswith("-") and v.endswith(a):
            return v[: -len(a)] or v
        if not a.startswith("-") and v.startswith(a):
            return v[len(a):] or v
    return v


def _icims_detail(url):
    """(published, experience, location) from a job page's JSON-LD, or None.

    Returns None (not a tuple of Nones) when the page could not be read, so the caller can
    tell "no detail" from "detail said there is no date"."""
    html = _cffi_text(url if "in_iframe" in url else url + ("&" if "?" in url else "?") + "in_iframe=1")
    if not html:
        return None
    for block in _LD_JSON.findall(html):
        try:
            d = json.loads(block.strip())
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("@type") != "JobPosting":
            continue
        loc = ""
        jl = d.get("jobLocation")
        jl = jl[0] if isinstance(jl, list) and jl else jl
        if isinstance(jl, dict):
            a = jl.get("address") or {}
            if isinstance(a, dict):
                # Two things this has to survive, both seen on one live posting whose address
                # read "Remote / UNAVAILABLE / IN":
                #   * PLACEHOLDERS. iCIMS fills absent address parts with the literal string
                #     "UNAVAILABLE", which is not a place.
                #   * A BARE COUNTRY CODE. `addressCountry` is "IN", and `is_india` does not
                #     match bare two-letter codes (nor should it -- see _icims_location).
                # Left unhandled, the detail's location was WORSE than the listing's for the
                # gate, so buying the date cost the job: the row was dated and then dropped as
                # non-India.
                parts = []
                for key in ("addressLocality", "addressRegion", "addressCountry"):
                    v = str(a.get(key) or "").strip()
                    if not v or v.upper() in _ICIMS_PLACEHOLDERS:
                        continue
                    if key == "addressCountry" and v.upper() in ("IN", "IND"):
                        v = "India"
                    parts.append(v)
                loc = ", ".join(parts)
        return (_epoch_or_iso(d.get("datePosted")),
                extract_experience_from_jd(d.get("description") or ""),
                loc)
    return None


_TK_CARD = re.compile(r'<div class="[^"]*js-careers-page-job-list-item[^"]*"[^>]*data-href="([^"]+)"(.*?)(?=<div class="[^"]*js-careers-page-job-list-item|\Z)', re.S)
_TK_TITLE = re.compile(r'class="[^"]*js-job-list-opening-name[^"]*"[^>]*title="([^"]*)"')
_TK_LOC = re.compile(r'class="[^"]*js-job-list-opening-loc[^"]*"[^>]*title="([^"]*)"')


def fetch_trakstar(slug, etag=None):
    """Trakstar Hire, formerly RecruiterBox. `{slug}.recruiterbox.com` 301s to
    `{slug}.hire.trakstar.com`; we request the canonical host directly.

    PAGINATED, and it does not look it. The careers page renders 25 openings and shows no
    pagination control, no "load more" and no next link -- so a single GET looks complete. It
    is not: one live tenant's own header read "43 Openings" while the page carried 25 of them,
    a silent 42% loss. The undocumented `limit` and `p` query parameters both work (`limit=100`
    returned all 43; `limit=10&p=2` returned a disjoint 10), so the walk asks for a big page and
    pages until the site stops producing new ids.

    NO POSTING DATE EXISTS. Checked every public surface on live tenants: the openings list,
    the job page, JSON-LD (none present), a relative "N days ago" string (none), and
    `sitemap.xml`, whose `<lastmod>` is a fixed 2017-03-07 on every job and is therefore NOT a
    posting date -- using it would be the fake-date bug the freshness gate exists to prevent.
    The old public API (`api.recruiterbox.com`, `app.recruiterbox.com/widget/{client_id}/
    openings/`) answers 401/400 without credentials.

    So every row here is `published=None`: written to the corpus, never delivered. That is a
    DELIBERATE, documented state, not an oversight -- the value is recall (these are live,
    apply-able reqs at India tech companies: chargebee, browserstack, capillary, zeta,
    darwinbox, exotel, icertis and toppr are all on this platform) and dedup coverage against
    the same job reposted by an aggregator. Do not "fix" it by stamping now().

    No detail GET for the same reason: a row that can never be delivered has not earned one.

    The card markup held identically across 9 live tenants (title, and a city/state/country
    location, on every one), so unlike iCIMS and SuccessFactors there is no theme-dependent
    field to work around here.
    """
    from src.config import Config
    page_size = max(1, getattr(Config, "ATS_TRAKSTAR_PAGE_SIZE", 100))
    max_pages = max(1, getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30))
    base = f"https://{slug}.hire.trakstar.com"

    jobs, seen, reached, truncated = [], set(), False, False
    for page in range(1, max_pages + 1):
        html = _get_text_ua(f"{base}/?limit={page_size}&p={page}", timeout=25)
        if page == 1:
            if html is None:
                return None          # page 1 unreachable -> a real health verdict
            reached = True           # the site answered; zero openings is not a failure
        if not html:
            break
        cards = _TK_CARD.findall(html)
        if not cards:
            break
        new_on_page = 0
        for href, body in cards:
            href = href.strip()
            if not href or href in seen:
                continue
            seen.add(href)
            new_on_page += 1
            t = _TK_TITLE.search(body)
            title = _strip_tags(t.group(1)) if t else ""
            if not title:
                continue
            l = _TK_LOC.search(body)
            jobs.append({"title": title,
                         "location": _strip_tags(l.group(1)) if l else "",
                         "url": f"{base}{href}",
                         "job_type": None,
                         "published": None,   # the platform publishes none -- see the docstring
                         "experience": None})
        # Terminate on observable facts only: a replayed page, a short page, or the cap.
        if new_on_page == 0 or len(cards) < page_size:
            break
        if page == max_pages:
            truncated = True
    if not reached:
        return None
    if truncated:
        logger.warning("trakstar board hit the page cap — openings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_trakstar",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(jobs),
                              "max_pages": max_pages})
    return _slug_to_name(slug), jobs, None


# ------------------------------- Taleo -------------------------------
_TL_PORTAL = re.compile(r'portal["\'=: ]+(\d{6,})')
_TL_DATE = re.compile(r"^[A-Z][a-z]{2} \d{1,2}, \d{4}$")
_TL_SECTIONS = ("2", "1", "3", "4", "5", "6")   # observed: the real one is usually 2
_tl_portal_cache = {}
_tl_portal_lock = threading.Lock()


def _tl_resolve(zone, timeout=25):
    """(career_section, portal_code, company) for a Taleo zone, or (None, None, "").

    The jobs API needs a `portal` code that only appears in the career section's HTML, and a
    zone publishes several sections of which usually ONE is real -- the others answer 200 with
    a ~1.5KB empty shell. So the sections are swept until one yields a portal code, and the
    answer is cached per process (it is a property of the zone, not of a run).
    """
    with _tl_portal_lock:
        if zone in _tl_portal_cache:
            return _tl_portal_cache[zone]

    found = (None, None, "")
    for cs in _TL_SECTIONS:
        html = _cffi_text(f"https://{zone}.taleo.net/careersection/{cs}/jobsearch.ftl?lang=en",
                          timeout=timeout, profile=CFFI_PROFILE["taleo"])
        if not html or len(html) < 5000:
            continue                    # an empty career-section shell
        m = _TL_PORTAL.search(html)
        if not m:
            continue
        t = _HB_TITLE.search(html)
        found = (cs, m.group(1), _strip_tags(t.group(1)) if t else "")
        break

    with _tl_portal_lock:
        # Only a real answer is cached; a transport failure must be retried next tick rather
        # than pinning the zone to "unresolvable" for the life of the process.
        if found[1]:
            _tl_portal_cache[zone] = found
    return found


def _tl_post(zone, portal, page, timeout=25):
    """One page of the job board. Returns the parsed body or None."""
    url = (f"https://{zone}.taleo.net/careersection/rest/jobboard/searchjobs"
           f"?lang=en&portal={portal}")
    try:
        r = _cffi_session(CFFI_PROFILE["taleo"]).post(
            url, json={"pageNo": page}, timeout=timeout,
            headers={"Content-Type": "application/json", "tz": "GMT+05:30"})
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def _tl_row(row, zone, cs):
    """One requisition -> a job dict, reading the columns BY NAME rather than by position."""
    cols = row.get("column")
    if not isinstance(cols, list) or not cols:
        return None
    jid = str(row.get("jobId") or "").strip()
    if not jid:
        return None

    ti = row.get("linkedColumn")
    ti = ti if isinstance(ti, int) and 0 <= ti < len(cols) else 0
    title = _strip_tags(str(cols[ti] or ""))
    if not title:
        return None

    # Locations arrive as a JSON-encoded list inside the column ("[\"Aurora\"]").
    locs = []
    for i in (row.get("locationsColumns") or []):
        if not isinstance(i, int) or not 0 <= i < len(cols):
            continue
        raw = cols[i]
        try:
            v = json.loads(raw) if isinstance(raw, str) and raw.startswith("[") else raw
        except Exception:
            v = raw
        locs.extend(v if isinstance(v, list) else [v])
    location = ", ".join(_strip_tags(str(x)) for x in locs if x)

    # The DATE column is the one Taleo does not name. Rather than assume an index -- the
    # column list is career-section CONFIGURATION, which is exactly the assumption that cost a
    # bug on SuccessFactors, iCIMS and HireBridge -- find the column that parses as a date.
    published = None
    used = {ti} | {i for i in (row.get("locationsColumns") or []) if isinstance(i, int)}
    for i, c in enumerate(cols):
        if i in used or not isinstance(c, str):
            continue
        if _TL_DATE.match(c.strip()):
            try:
                published = datetime.strptime(c.strip(), "%b %d, %Y").replace(tzinfo=timezone.utc)
                break
            except Exception:
                pass
    return {"title": title, "location": location,
            "url": f"https://{zone}.taleo.net/careersection/{cs}/jobdetail.ftl?job={jid}",
            "job_type": None, "published": published, "experience": None}


def fetch_taleo(slug, etag=None):
    """Oracle Taleo Enterprise career section. `slug` is the ZONE (`cu` for cu.taleo.net).

    Slug-shaped: the zone is one string, and the two other coordinates a request needs -- the
    career-section number and the portal code -- are DERIVED from it and cached, so nothing
    compound is smuggled through the slug column.

    THE 400 THAT WAS MISREAD. This platform was written off as a session-bound API with a
    version-varying schema, because `POST /careersection/rest/jobboard/searchjobs` answers
    `400 An Error Occurred in TEE`. It is neither. The DOCUMENTED body -- the one in
    circulation, carrying `fieldData` / `filterSelectionParam` /
    `advancedSearchFiltersSelectionParam` -- is what it rejects. A minimal `{"pageNo": N}`
    returns 200 with a full `requisitionList`, from a cold session, on every TLS profile tried.

    COLUMNS ARE READ BY NAME, NOT BY POSITION. A row's `column` is a bare array whose contents
    are the career section's configured column list, so indexing it is indexing someone's
    configuration. Taleo names two of them -- `linkedColumn` is the title's index and
    `locationsColumns` the locations' -- and those are used. The date is the one column Taleo
    does not name, so it is FOUND by parsing rather than assumed to be last: only one zone was
    reachable to develop against, and a positional guess from a single tenant is precisely what
    cost a bug on SuccessFactors, iCIMS and HireBridge.

    Unlike Trakstar and HireBridge this platform DOES publish a real posting date, so its jobs
    are deliverable.
    """
    from src.config import Config
    cs, portal, company = _tl_resolve(slug)
    if not portal:
        return None                     # no readable career section -> a health verdict

    max_pages = max(1, getattr(Config, "ATS_TALEO_MAX_PAGES", 8))
    jobs, seen, total = [], set(), None
    for page in range(1, max_pages + 1):
        d = _tl_post(slug, portal, page)
        if d is None:
            if page == 1:
                return None             # page 1 unreachable -> unhealthy, not empty
            break
        rows = d.get("requisitionList")
        if not isinstance(rows, list) or not rows:
            break
        if total is None:
            paging = d.get("pagingData") or {}
            total = paging.get("totalCount") if isinstance(paging, dict) else None
        new_on_page = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            jid = str(row.get("jobId") or "")
            if not jid or jid in seen:
                continue                # a board that ignores pageNo would replay page 1
            seen.add(jid)
            j = _tl_row(row, slug, cs)
            if j:
                jobs.append(j)
                new_on_page += 1
        if new_on_page == 0:
            break
        if total and len(seen) >= total:
            break
    if total and len(seen) < total:
        logger.warning("taleo zone hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_taleo",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(seen),
                              "available": total, "max_pages": max_pages})
    return _tl_company(company) or _slug_to_name(slug), jobs, None


_TL_SUFFIX = re.compile(r"(?i)\s*[-|]?\s*(career\s*section|careers?|job\s*search|"
                        r"search\s+jobs?|job\s*board)\s*$")


def _tl_company(page_title):
    return _TL_SUFFIX.sub("", (page_title or "").strip()).strip(" -|\u2013")


# HireBridge. Jobs are grouped under a LOCATION header, and the header's class differs by
# tenant (`groupbyname` on one, `groupbyname-simple` on another) -- so match the prefix, never
# the exact class.
_HB_GROUP = re.compile(r'class="groupbyname[^"]*"[^>]*>(.*?)</span>', re.S)
_HB_JOB = re.compile(r'<a[^>]+href="([^"]*JobDetails\.aspx[^"]*)"[^>]*>(.*?)</a>', re.S | re.I)
_HB_JID = re.compile(r'[?&]jid=(\d+)', re.I)
_HB_TITLE = re.compile(r'<title>\s*(.*?)\s*</title>', re.S | re.I)
# The tenant does not exist / is not published. HireBridge answers 200 for these.
_HB_DEAD = re.compile(r'(?i)hirebridge\s+ats\s+error')


def fetch_hirebridge(slug, etag=None):
    """HireBridge career centre. `slug` is the numeric company id (`cid`).

    Slug-shaped despite the id being a number, so it lives here rather than earning an adapter
    of its own -- one string addresses one board.

    TRANSPORT: curl_cffi on `chrome120`, and the profile matters in the OPPOSITE direction to
    iCIMS. `chrome124` -- the one profile iCIMS requires -- is the single profile HireBridge
    refuses, answering a 12KB "Blocked - Sorry for the inconvenience" page; chrome120,
    firefox133, safari17_0 and edge101 all get the real 48KB page from the same IP in the same
    second. This platform was written off as IP-blocked on 2026-08-29 on the strength of
    chrome124 alone. See CFFI_PROFILE.

    LOCATION IS A GROUP HEADER, NOT A FIELD. The page emits `<span class="groupbyname...">City
    </span>` and then the jobs for that city, so a parser that reads each `<li>` in isolation
    gets a title and NO location at all -- and an empty location fails `is_india`, which drops
    the whole board silently (exactly the iCIMS bug). The class differs by tenant
    (`groupbyname` vs `groupbyname-simple`), so the prefix is matched, not the exact class.

    NO POSTING DATE EXISTS, on either surface. Checked the listing and a job page for ISO,
    US-style, month-name and relative dates, for date `<meta>` tags, for JSON-LD (none present)
    and for any "posted on"/"date posted" label: nothing, anywhere. So every row is
    `published=None` -- corpus-only, never delivered -- and the code is declared in
    ATS_DATELESS. No detail GET either: a row that can never be delivered has not earned one.

    NO PAGINATION. One request returns the whole board; the largest tenant checked served all
    850 openings in a single 620KB response.
    """
    base = "https://recruit.hirebridge.com"
    html = _cffi_text(f"{base}/v3/jobs/list.aspx?cid={slug}", timeout=30,
                      profile=CFFI_PROFILE["hirebridge"])
    if html is None:
        return None
    if _HB_DEAD.search(html[:4000]):
        return None                  # unknown/unpublished cid -> a health verdict, not "empty"

    m = _HB_TITLE.search(html)
    company = _hb_company(_strip_tags(m.group(1)) if m else "") or f"cid {slug}"

    # Walk the page in document order: a group header sets the location for every job that
    # follows it, until the next header. Jobs before any header keep an empty location -- the
    # adapter drops those, which is the safe failure.
    jobs, seen = [], set()
    for chunk_loc, chunk in _hb_chunks(html):
        for href, label in _HB_JOB.findall(chunk):
            # The page writes its hrefs HTML-escaped (`&amp;jid=611118`), so the separator in
            # front of `jid` is `;`, not `&`. Unescape before reading parameters out of it.
            jid = _HB_JID.search(href.replace("&amp;", "&"))
            if not jid or jid.group(1) in seen:
                continue
            title = _strip_tags(label)
            if not title:
                continue
            seen.add(jid.group(1))
            jobs.append({
                "title": title,
                "location": chunk_loc,
                # Canonical and DETERMINISTIC: cid+jid alone renders the same page (verified),
                # while the page's own links carry `locvalue`/`bid` navigation noise that would
                # change the md5 the job _id is built from.
                "url": f"{base}/v3/Jobs/JobDetails.aspx?cid={slug}&jid={jid.group(1)}",
                "job_type": None,
                "published": None,   # the platform publishes none -- see the docstring
                "experience": None,
            })
    return company, jobs, None


def _hb_chunks(html):
    """[(location, html_between_this_header_and_the_next)] in document order."""
    out, pos, loc = [], 0, ""
    for m in _HB_GROUP.finditer(html):
        if m.start() > pos:
            out.append((loc, html[pos:m.start()]))
        loc = _strip_tags(m.group(1))
        pos = m.end()
    out.append((loc, html[pos:]))
    return out


_HB_SUFFIX = re.compile(r"(?i)\s*(career\s*center|careers?|job\s*board|open\s*positions)\s*$")


def _hb_company(page_title):
    """"Numerator Career Center" -> "Numerator". Every tenant's title carries the suffix."""
    return _HB_SUFFIX.sub("", (page_title or "").strip()).strip(" -|\u2013")


_SF_TILE = re.compile(
    r'<li class="job-tile job-id-(\d+)[^"]*"[^>]*data-url="([^"]+)"(.*?)(?=<li class="job-tile|\Z)',
    re.S)
_SF_TILE_TITLE = re.compile(r'<a[^>]*class="[^"]*jobTitle-link[^"]*"[^>]*>\s*(.*?)\s*</a>', re.S)
# SuccessFactors publishes its microdata in BOTH shapes, and which one a field uses is not
# guessable: `datePosted`, `addressLocality` and `hiringOrganization` are `content="..."`
# attributes, while `title` and `description` are the ELEMENT'S TEXT. Reading only the
# attribute form returned an empty title for every posting, and the fetcher then dropped the
# whole board as title-less -- a live site that looked simply empty.
_SF_PROP = r'itemprop="{}"[^>]*content="([^"]*)"'
_SF_PROP_TEXT = r'itemprop="{}"[^>]*>(.*?)</span>'


def fetch_successfactors(slug, etag=None):
    """SAP SuccessFactors career site (Career Site Builder). slug is the SITE HOST, e.g.
    "jobs.sap.com" -- SF sites live on the customer's own domain, so there is no vendor host to
    interpolate a tenant into.

    SERVER-SIDE INDIA SCOPE. `locationsearch=India` is a real location facet, not a substring
    match -- verified two ways: `locationsearch=Indiana` returns 0 rows on a site whose India
    feed is full, and on a second tenant the unscoped feed returns Urbandale/Enkhuizen/Luling
    while the scoped one returns only Bangalore.

    RECENCY-ORDERED, so a bounded walk is safe: `sortColumn=referencedate&sortDirection=desc`
    puts new postings on page 1.

    WHAT COMES FROM WHERE, and why it is split this way. Measured across two live tenants
    2026-09-03, CSB tenants differ enormously in what they publish:

      * The LISTING is universal. The `<li class="job-tile job-id-N" data-url="...">` element
        and the `jobTitle-link` anchor inside it are CSB's own markup and carry id, url and
        TITLE on every tenant. Everything else in the tile is theme configuration -- the
        columns a customer chose to show -- and parsing it is parsing someone's CSS.
      * The JOB PAGE is not universal. SAP publishes a full microdata set (`datePosted`,
        `title`, address, `hiringOrganization`); Bayer publishes `description` and `industry`
        and nothing else -- no date anywhere on the page, in any format.

    So title+url come from the listing (free, always there) and the detail GET is BEST-EFFORT
    enrichment for date/location/experience. A tenant that publishes no date yields rows with
    `published=None` -- corpus-only, never delivered, exactly like Trakstar -- rather than
    yielding nothing at all, which is what reading the title from the detail page produced.

    PAGE SIZE IS PER-TENANT: SAP renders 25 tiles a page, Bayer 10. `startrow` is a real ROW
    offset, so the size is learned from page 1 rather than assumed; a hardcoded 25 stopped the
    walk after Bayer's first 10 postings, silently -- the SmartRecruiters truncation bug again.
    """
    from src.config import Config
    # NOT the shared 30-page cap. This listing is RECENCY-ORDERED, so new postings are on page
    # 1 and depth buys backfill, not freshness -- while costing a detail GET per row. A shallow
    # walk is the right shape here (the same reasoning the niche adapter applies in reverse:
    # its listings are unsorted, so every page must be swept).
    max_pages = max(1, getattr(Config, "ATS_SF_MAX_PAGES", 6))
    detail_budget = max(0, getattr(Config, "ATS_SF_MAX_DETAIL_FETCHES", 60))
    base = f"https://{slug}"
    scope = (getattr(Config, "ATS_SF_LOCATION", "India") or "").strip()
    loc_q = f"&locationsearch={urllib.parse.quote(scope)}" if scope else ""

    rows, seen_ids, reached, truncated = [], set(), False, False
    page_size = None
    startrow = 0
    for page in range(max_pages):
        html = _get_text_ua(f"{base}/tile-search-results/?q={loc_q}"
                            f"&sortColumn=referencedate&sortDirection=desc"
                            f"&startrow={startrow}", timeout=25)
        if page == 0:
            if html is None:
                return None          # page 1 unreachable -> a real health verdict
            reached = True           # the site answered; zero tiles just means zero openings
        if not html:
            break
        tiles = _SF_TILE.findall(html)
        if not tiles:
            break
        if page_size is None:
            page_size = len(tiles)   # this tenant's own rendering, not an assumption
        new_on_page = 0
        for jid, data_url, body in tiles:
            if jid in seen_ids:
                continue             # the site ignored `startrow` and replayed -> stop below
            seen_ids.add(jid)
            new_on_page += 1
            m = _SF_TILE_TITLE.search(body)
            rows.append({"id": jid,
                         "title": _strip_tags(m.group(1)) if m else "",
                         "url": urllib.parse.urljoin(base, data_url.replace("&amp;", "&"))})
        # Terminate on OBSERVABLE facts only: a replayed page, a page shorter than this
        # tenant's own first page (the last page), or the cap.
        if new_on_page == 0 or len(tiles) < page_size:
            break
        startrow += page_size
        if page == max_pages - 1:
            truncated = True
    if not reached:
        return None
    if truncated:
        logger.warning("successfactors site hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_successfactors",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(rows),
                              "max_pages": max_pages})

    company, jobs, spent, dated = "", [], 0, 0
    for r in rows:
        if not r["title"]:
            continue                 # no title -> the adapter would drop it anyway
        pub = exp = None
        loc = ""
        if spent < detail_budget:
            spent += 1
            d = _sf_detail(r["url"])
            time.sleep(random.uniform(0.2, 0.6))   # one posting at a time, same host
            if d:
                title, loc, pub, exp, org = d
                company = company or org
                if pub:
                    dated += 1
        jobs.append({"title": r["title"], "location": loc or scope or "India",
                     "url": r["url"], "job_type": None,
                     "published": pub, "experience": exp})
    if jobs and spent and dated == 0:
        # A tenant that publishes no date ANYWHERE ingests fine and is never delivered. Without
        # this line that is indistinguishable from a parser regression, and both look like
        # silence. Say which it is.
        logger.warning("successfactors tenant publishes no posting date — its jobs are "
                       "corpus-only and will never be delivered",
                       extra={"service": "AtsSource", "operation": "fetch_successfactors",
                              "event_category": "source", "status": "no_dates",
                              "board_slug": slug[:80], "jobs": len(jobs),
                              "details_fetched": spent})
    if len(rows) > spent:
        logger.warning("successfactors detail budget exhausted — those postings carry no date",
                       extra={"service": "AtsSource", "operation": "fetch_successfactors",
                              "event_category": "source", "status": "budget_exhausted",
                              "board_slug": slug[:80], "skipped": len(rows) - spent,
                              "budget": detail_budget})
    return company or _slug_to_name(_host_label(slug)), jobs, None


def _host_label(host):
    """The company-ish label of a career-site host: jobs.bayer.com -> "bayer".

    Taking the FIRST label gives "Jobs" for every `jobs.<company>.com` site, which is most of
    them -- so the fallback company name was identical (and wrong) across tenants. Company is
    normally read from the page's `hiringOrganization`; this only runs when the tenant does not
    publish one.
    """
    parts = [p for p in str(host or "").strip().lower().split(".") if p]
    if len(parts) <= 1:
        return host or ""
    if len(parts) == 2:
        return parts[0]                 # bayer.com -> bayer
    # Multi-part public suffixes shift the registrable label one further left, or "co.uk"
    # yields "Co". Same hint list as tools/ats_prober.py::slug_variants.
    if ".".join(parts[-2:]) in _PUBLIC_SUFFIXES and len(parts) >= 3:
        return parts[-3]
    return parts[-2]                    # jobs.bayer.com -> bayer


# Kept in step with tools/ats_prober.py::_PUBLIC_SUFFIX_HINT.
_PUBLIC_SUFFIXES = frozenset({"co.uk", "com.au", "co.in", "co.jp", "com.br", "co.za", "com.sg"})

_SF_DATE = re.compile(r"^([A-Z][a-z]{2}) ([A-Z][a-z]{2}) (\d{1,2}) (\d{2}:\d{2}:\d{2}) UTC (\d{4})$")


def _sf_date(v):
    """SuccessFactors stamps `datePosted` as "Fri Aug 28 02:00:00 UTC 2026" -- Java's
    Date.toString(), which `datetime.fromisoformat` cannot read, so `_epoch_or_iso` returns
    None for it. Parse it explicitly rather than letting every SF job lose its date (the
    Ashby `publishedAt` failure mode: ingested fine, never deliverable)."""
    m = _SF_DATE.match(str(v or "").strip())
    if not m:
        return _epoch_or_iso(v)          # tolerate a site that emits ISO instead
    try:
        return datetime.strptime(f"{m.group(2)} {m.group(3)} {m.group(5)} {m.group(4)}",
                                 "%b %d %Y %H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _sf_detail(url):
    """(title, location, published, experience, company) from a SF job page, or None."""
    html = _get_text_ua(url, timeout=25)
    if not html:
        return None
    def prop(name):
        """The `content` attribute if the site used one, else the element's own text."""
        m = re.search(_SF_PROP.format(name), html)
        if m:
            return m.group(1).strip()
        m = re.search(_SF_PROP_TEXT.format(name), html, re.S)
        return _strip_tags(m.group(1)) if m else ""
    loc = ", ".join(x for x in [prop("addressLocality"), prop("addressRegion"),
                                prop("addressCountry")] if x)
    # The description is a <span itemprop="description"> containing the JD HTML. Slice from
    # there to the next career-site property (or a bounded cap) rather than running the
    # experience regex over the whole page, where a nav or footer number could match.
    jd = ""
    i = html.find('itemprop="description"')
    if i != -1:
        j = html.find('data-careersite-propertyid="', i + 30)
        jd = html[i:j if j != -1 else i + 40000]
    return (prop("title"), loc, _sf_date(prop("datePosted")),
            extract_experience_from_jd(jd), prop("hiringOrganization"))



FETCHERS = {"gh": fetch_greenhouse, "lv": fetch_lever, "as": fetch_ashby, "sr": fetch_smartrecruiters,
            "wk": fetch_workable, "bz": fetch_breezy, "ke": fetch_keka, "zr": fetch_zoho, "gt": fetch_greythr,
            "zp": fetch_zappyhire, "ic": fetch_icims, "tk": fetch_trakstar, "sf": fetch_successfactors,
            "hb": fetch_hirebridge, "tl": fetch_taleo}
ATS_NAME = {"gh": "greenhouse", "lv": "lever", "as": "ashby", "sr": "smartrecruiters", "wk": "workable",
            "bz": "breezy", "ke": "keka", "zr": "zoho", "gt": "greythr", "zp": "zappyhire",
            "ic": "icims", "tk": "trakstar", "sf": "successfactors", "hb": "hirebridge", "tl": "taleo"}
ATS_SOURCE = {"gh": "greenhouse.io", "lv": "lever.co", "as": "ashbyhq.com", "sr": "smartrecruiters.com",
              "wk": "workable.com", "bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com",
              "gt": "greythr.com", "zp": "zappyhire.com", "ic": "icims.com",
              "tk": "hire.trakstar.com", "sf": "successfactors.com",
              "hb": "hirebridge.com", "tl": "taleo.net"}
# Platforms whose postings arrive with NO posting date at all, so every row lands
# published=None -> corpus-only, never delivered. Kept here (not buried in a fetcher) because
# it is the first thing to check when a board shows 100% `no_date` deliverability.
ATS_DATELESS = frozenset({"tk", "hb"})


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
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        # A NAIVE timestamp ("2026-07-20T10:00:00", or a bare "2026-07-20") has no offset,
        # and .astimezone() would resolve it against the MACHINE's local zone -- so the same
        # payload parsed to different instants on the IST dev box and the UTC prod box (5h30
        # apart; a date-only value even landed on the previous day). Assume UTC explicitly:
        # ATS APIs publish UTC, and it makes parsing independent of where the code runs.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ------------------------- registry (ats_boards collection) -------------------------
def _boards_col():
    return Database().db["ats_boards"]

# Board discovery + probing moved out of the app: BigQuery seeds the Mongo catalog and
# the SQLite polling engine (src/registry) scrapes + tiers. This module is fetch-only now.
