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
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from src.config import logger
from src.database.db import Database
from src.pipeline.experience import extract_experience_from_jd, smartrecruiters_exp

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
_CTX = ssl.create_default_context()


@dataclass(frozen=True)
class AtsFetchResult:
    company: str
    jobs: list
    etag: str | None
    outcome: str = "changed"
    failure_kind: str | None = None
    retry_after_at: int | None = None

    def __iter__(self):
        # Preserve the established three-value source contract for tools/tests while exposing
        # typed state to the adapter.
        yield self.company
        yield self.jobs
        yield self.etag


# ------------------------- low-level HTTP -------------------------
def _get_text(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.read().decode("utf-8", "replace") if r.status == 200 else None
    except Exception:
        return None

def _get_json(url, timeout=20, retries=0, etag=None):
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

def _retry_after(value):
    if not value:
        return None
    try:
        return int(time.time()) + max(0, int(value))
    except (TypeError, ValueError):
        try:
            return int(parsedate_to_datetime(value).timestamp())
        except Exception:
            return None


def _get_text_with_etag(url, timeout=20, etag=None):
    """Return data, validator, explicit outcome, failure class, and Retry-After."""
    try:
        headers = {"User-Agent": UA}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            new_etag = r.headers.get("ETag")
            if r.status == 304:
                return None, etag, "not_modified", None, None
            if r.status == 200:
                body = r.read().decode("utf-8", "replace")
                try:
                    data = json.loads(body)
                except Exception:
                    return None, etag, "failed", "schema", None
                return data, new_etag, "changed", None, None
            return None, etag, "failed", "transient", None
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, etag, "not_modified", None, None
        if e.code == 429:
            return None, etag, "failed", "rate_limited", _retry_after(e.headers.get("Retry-After"))
        if e.code in (404, 410):
            return None, etag, "failed", "absent", None
        if e.code in (401, 403, 407):
            return None, etag, "failed", "policy", None
        return None, etag, "failed", "transient", None
    except Exception:
        return None, etag, "failed", "transient", None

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
# Conditional fetchers return AtsFetchResult, which remains iterable as the established
# three-value tuple while also carrying an explicit outcome/failure class.
#
# Returning None from a legacy non-conditional fetcher means "no usable response". The adapter
# records a typed failure and backs off, but fetch health never changes catalog membership. An
# alive company with no current openings must still return an explicit empty success.
#
# The rule every fetcher below follows: the HTTP layer (`_get_json`/`_get_text`/`_post_json_body`)
# returns None only on transport/parse failure -- that is the ONLY thing that may become None
# here. A response that arrived and parsed means the board is alive, however few jobs it holds.
def fetch_greenhouse(slug, etag=None):
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, dict) or "jobs" not in d:
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
    meta = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    name = (meta or {}).get("name") or _slug_to_name(slug)
    jobs = []
    for j in d["jobs"]:
        content = j.get("content") or ""
        jobs.append({"id": j.get("id"), "title": j.get("title", ""), "location": (j.get("location") or {}).get("name", "") or "",
                     "structured_places": j.get("offices") or [],
                     "url": j.get("absolute_url", ""), "job_type": None,
                     "published": _epoch_or_iso(j.get("first_published")),
                     "source_posted_value": j.get("first_published"),
                     "publication_precision": "exact",
                     "publication_provenance": "greenhouse.first_published",
                     "experience": extract_experience_from_jd(content),
                     "role_evidence_raw": content,
                     "role_evidence_source": "greenhouse_description"})
    return AtsFetchResult(name, jobs, new_etag)

def fetch_lever(slug, etag=None):
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"https://api.lever.co/v0/postings/{slug}?mode=json", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, list):
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
    jobs = []
    for j in d:
        # Lever stores the substantive duties in `lists` on most boards; using only
        # descriptionPlain left almost every listing without occupational evidence.
        # Preserve the list heading so the deterministic extractor can distinguish
        # responsibilities from qualifications and benefits.
        list_sections = []
        for section in j.get("lists") or []:
            if not isinstance(section, dict):
                continue
            heading = str(section.get("text") or "").strip()
            content = section.get("content") or ""
            if heading or str(content).strip():
                list_sections.append(f"{heading}\n{content}".strip())
        desc = "\n".join(
            part for part in [j.get("descriptionPlain") or "", *list_sections]
            if str(part).strip()
        )
        jobs.append({"id": j.get("id"), "title": j.get("text", ""), "location": (j.get("categories") or {}).get("location", "") or "",
                     "structured_places": j.get("allLocations") or [],
                     "work_mode": str(j.get("workplaceType") or "").lower() or None,
                     "url": j.get("hostedUrl", ""), "job_type": (j.get("categories") or {}).get("commitment"),
                     "published": _epoch_or_iso(j.get("createdAt")),
                     "source_posted_value": j.get("createdAt"),
                     "publication_precision": "exact", "publication_provenance": "lever.createdAt",
                     "experience": extract_experience_from_jd(desc),
                     "role_evidence_raw": desc,
                     "role_evidence_source": "lever_description"})
    return AtsFetchResult(_slug_to_name(slug), jobs, new_etag)

def fetch_ashby(slug, etag=None):
    """Ashby public job-board API. NOTE: the posted date is `publishedAt` -- there is no
    `publishedDate` key in the response. Reading the wrong name silently gave EVERY Ashby
    job published=None, which the delivery freshness gate ($gte skips nulls) then dropped,
    so the whole platform was ingested but never deliverable. `publishedDate` is kept as a
    fallback only in case the API ever adds it."""
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, dict) or "jobs" not in d:
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
    jobs = []
    for j in d["jobs"]:
        desc = j.get("descriptionPlain") or ""
        jobs.append({"id": j.get("id"), "title": j.get("title", ""), "location": j.get("location", "") or "",
                     "structured_places": j.get("secondaryLocations") or [],
                     "work_mode": str(j.get("workplaceType") or "").lower() or None,
                     "remote_scope": "global" if j.get("isRemote") is True else None,
                     "url": j.get("jobUrl") or j.get("applicationUrl") or "",
                     "job_type": j.get("employmentType"),
                     "published": _epoch_or_iso(j.get("publishedAt") or j.get("publishedDate")),
                     "source_posted_value": j.get("publishedAt") or j.get("publishedDate"),
                     "publication_precision": "exact", "publication_provenance": "ashby.publishedAt",
                     "experience": extract_experience_from_jd(desc),
                     "role_evidence_raw": desc,
                     "role_evidence_source": "ashby_description"})
    return AtsFetchResult(_slug_to_name(slug), jobs, new_etag)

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
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"{base}?limit={page_size}&offset=0{scope}", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, dict) or "content" not in d:
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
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
    from src.pipeline.categorize import is_india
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
        # posting that passes the India gate the adapter will apply anyway. (There was a tech
        # gate here too; it went with the classifier on 2026-09-04. `detail_budget` is what
        # bounds this loop, not the gate.)
        if post_id and detail_budget > 0 and is_india(loc_str):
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
        jobs.append({"id": post_id, "title": title, "location": loc_str,
                     "structured_places": [loc] if loc else [],
                     "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}" if j.get("id") else "",
                     "job_type": (j.get("typeOfEmployment") or {}).get("label"),
                     "published": _epoch_or_iso(j.get("releasedDate")),
                     "source_posted_value": j.get("releasedDate"),
                     "publication_precision": "exact",
                     "publication_provenance": "smartrecruiters.releasedDate",
                     "experience": exp,
                     "role_evidence_raw": jd_text,
                     "role_evidence_source": "smartrecruiters_description"})
    return AtsFetchResult(_slug_to_name(slug), jobs, new_etag)

def fetch_workable(slug, etag=None):
    # Workable API does not support ETag — always full fetch.
    d = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    name = d.get("name") or _slug_to_name(slug)
    jobs = []
    for j in d["jobs"]:
        desc = j.get("description") or ""
        jobs.append({"id": j.get("shortcode") or j.get("id"), "title": j.get("title", ""),
                     "location": ", ".join(x for x in [j.get("city"), j.get("country")] if x),
                     "url": j.get("url") or j.get("application_url") or "",
                     "job_type": j.get("employment_type"), "published": _epoch_or_iso(j.get("published_on")),
                     "source_posted_value": j.get("published_on"),
                     "publication_precision": "day",
                     "publication_provenance": "workable.published_on",
                     "experience": extract_experience_from_jd(desc),
                     "role_evidence_raw": desc,
                     "role_evidence_source": "workable_description"})
    return name, jobs, None

def _bz_part(v):
    if isinstance(v, dict):
        return str(v.get("name") or "")
    return str(v) if v else ""

def fetch_breezy(slug, etag=None):
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"https://{slug}.breezy.hr/json", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, list):
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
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
        jobs.append({"id": j.get("_id") or j.get("id"), "title": j.get("name", ""), "location": loc_str,
                     "structured_places": [loc] if isinstance(loc, dict) else [],
                     "work_mode": "remote" if (j.get("is_remote") or
                                                  str(j.get("remote_details") or "").strip()) else None,
                     "remote_scope": "global" if "no location" in str(j.get("remote_details") or "").lower() else None,
                     "url": _uniq_url(j.get("url"), j.get("_id"),
                                      lambda i: f"https://{slug}.breezy.hr/p/{i}"),
                     "job_type": jt.get("name") if isinstance(jt, dict) else jt,
                     "published": _epoch_or_iso(j.get("published_date")),
                     "source_posted_value": j.get("published_date"),
                     "publication_precision": "exact",
                     "publication_provenance": "breezy.published_date",
                     "experience": extract_experience_from_jd(desc),
                     "role_evidence_raw": desc,
                     "role_evidence_source": "breezy_description"})
    return AtsFetchResult(_slug_to_name(slug), jobs, new_etag)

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
        jobs.append({"id": j.get("id"), "title": j.get("title", ""), "location": loc_str,
                     "structured_places": locs,
                     "url": _uniq_url(None, j.get("id"),
                                      lambda i: f"https://{slug}.keka.com/careers/jobdetails/{i}"),
                     "job_type": j.get("jobType"), "published": _epoch_or_iso(j.get("publishedOn")),
                     "source_posted_value": j.get("publishedOn"),
                     "publication_precision": "exact", "publication_provenance": "keka.publishedOn"})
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
    let it pin the order for every row. If the board is entirely ambiguous, return no order:
    inventing DD/MM or MM/DD can move a posting by months and silently make it deliverable.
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
    return None

def _zoho_date(v, order=None):
    for fmt in order or ():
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
        jobs.append({"id": j.get("id"), "title": j.get("Posting_Title") or j.get("Job_Opening_Name", ""), "location": loc,
                     "structured_places": [{"city": j.get("City"), "state": j.get("State"),
                                            "country": j.get("Country")}],
                     "url": _uniq_url(j.get("$url"), j.get("id"),
                                      lambda i: f"https://{slug}.zohorecruit.com/jobs/Careers/{i}"),
                     "job_type": j.get("Job_Type"),
                     "published": _zoho_date(j.get("Date_Opened"), order),
                     "source_posted_value": j.get("Date_Opened"),
                     "publication_precision": "day", "publication_provenance": "zoho.Date_Opened"})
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
    jobs = [{"id": j.get("id") or j.get("slug"), "title": j.get("title", ""), "location": None,
             "url": _uniq_url(None, j.get("slug") or j.get("id"),
                              lambda i: f"https://{slug}.greythr.com/hire/jobs/{i}"),
             "job_type": j.get("job_type"),
             "published": _epoch_or_iso(j.get("published_on_career_page")),
             "source_posted_value": j.get("published_on_career_page"),
             "publication_precision": "exact",
             "publication_provenance": "greythr.published_on_career_page",
             "india_context": True} for j in raw]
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
            jobs.append({"id": jid, "title": src.get("title", ""), "location": src.get("location") or "",
                         "url": _uniq_url(None, jid,
                                          lambda i: f"https://recruitcareers.zappyhire.com/{slug}?job={i}"),
                         "job_type": src.get("job_type"), "published": pub,
                         "source_posted_value": raw_sort,
                         "publication_precision": "exact",
                         "publication_provenance": "zappyhire.sort_timestamp"})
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
