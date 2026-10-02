"""
Workday source — the per-board fetch layer for the Workday adapter (adapters/workday.py).

MNC / GCC careers via Workday's public `wday/cxs` JSON API (POST, no auth). Board
DISCOVERY (Common Crawl tenant enumeration) is retired: tenants are seeded externally by
BigQuery into the Mongo catalog (`workday_boards`) and served to the adapter from the
local SQLite polling engine (src/registry). `_wd_col()` stays as the durable-catalog
accessor the registry bootstrap reads. India-filter / ghost / dedup / write live in the
pipeline.
"""
import hashlib
import json
import time
import random
from dataclasses import dataclass

from src.database.db import Database
from src.config import Config, logger
from src.pipeline.experience import extract_experience_from_jd
from src.sources.http_limits import ensure_bounded, read_curl_bounded


class BoardUnreachable(RuntimeError):
    """Not one page of a board could be fetched (DNS/TLS/timeout/non-200 on the first call).

    Raised instead of returning ([], 0), which the adapter could not tell apart from a live
    board with zero India postings -- so it recorded `ok=True, india_count=0`, left
    consecutive_failures at 0, and ticked probation_checks until the board was demoted to the
    7-day dormant cadence. An unreachable board must back off and be retried, never be parked.
    The adapter's per-board guard turns this into the correct `ok: False` verdict.

    It carries the first page's failure (kind, HTTP status, exception class) so the adapter can
    log and persist the real cause instead of a bare "transient".
    """

    def __init__(self, message, *, failure_kind="transient", http_status=None,
                 error_type=None, error=None):
        super().__init__(message)
        self.failure_kind = failure_kind
        self.http_status = http_status
        self.error_type = error_type
        self.error = error


@dataclass(frozen=True)
class WorkdayFetchResult:
    jobs: list
    total: int
    outcome: str = "changed"
    failure_kind: str | None = None
    next_offset: int | None = None
    terminal: bool = True
    page_rows: int = 0
    # The cause of a failed page.  Kept for logs and the retry row, never for metric labels.
    http_status: int | None = None
    error_type: str | None = None
    error: str | None = None

    def __iter__(self):
        yield self.jobs
        yield self.total


def _json_request(session, method, url, **kwargs):
    """Use curl_cffi streaming in production, with a small fake-client fallback for tests."""
    call = getattr(session, method.lower())
    streamed = True
    try:
        response = call(url, stream=True, **kwargs)
    except TypeError:
        streamed = False
        response = call(url, **kwargs)
    try:
        if response.status_code != 200:
            return response.status_code, None
        if streamed and callable(getattr(response, "iter_content", None)):
            body = read_curl_bounded(response)
            return response.status_code, json.loads(body.decode("utf-8", "replace"))
        ensure_bounded(response)
        return response.status_code, response.json()
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _sess():
    from curl_cffi import requests as creq
    return creq.Session(impersonate="chrome124")

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _wd_col():
    return Database().db["workday_boards"]


def fetch_workday_page(session, host, tenant, site, *, offset=0, search="India"):
    """Fetch exactly one governed listing page; callers persist the continuation."""
    try:
        from src.dispatch.request_gate import before_request
        before_request()
        status, data = _json_request(
            session, "post", f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
            json={"appliedFacets": {}, "limit": 20, "offset": int(offset),
                  "searchText": search}, timeout=25)
    except Exception as exc:
        return WorkdayFetchResult([], 0, "failed", "transient", int(offset), False, 0,
                                  error_type=type(exc).__name__, error=str(exc)[:200])
    if status != 200:
        failure = ("rate_limited" if status == 429 else
                   "policy" if status in {401, 403, 407} else "transient")
        return WorkdayFetchResult([], 0, "failed", failure, int(offset), False, 0,
                                  http_status=status)
    if not isinstance(data, dict) or "jobPostings" not in data:
        return WorkdayFetchResult([], 0, "failed", "schema", int(offset), False, 0)
    postings = data.get("jobPostings") or []
    total = int(data.get("total") or 0)
    # Every posting of the page goes to the listing archive, before any filter.
    from src import archive
    archive.record("myworkdayjobs.com", postings, fields=lambda posting: {
        "title": posting.get("title"), "location": posting.get("locationsText")},
        board=f"{host}:{tenant}:{site}", company=tenant)
    jobs = []
    for posting in postings:
        if not isinstance(posting, dict):
            continue
        path = posting.get("externalPath") or ""
        jobs.append({
            "title": posting.get("title", ""),
            "location": posting.get("locationsText") or "",
            "url": f"https://{host}/{site}{path}" if path else "",
            "posted": posting.get("postedOn") or posting.get("postedOnDate"),
            "_externalPath": path,
        })
    next_offset = int(offset) + len(postings)
    terminal = (not postings or len(postings) < 20 or (total > 0 and next_offset >= total))
    return WorkdayFetchResult(jobs, total, "changed", None,
                              None if terminal else next_offset, terminal, len(postings))


def _fetch(session, host, tenant, site, pages=None, search="India"):
    """Page a board's India-matching postings. Returns (jobs, total).

    Raises BoardUnreachable if NOT ONE page came back — that is a health signal the caller
    cannot reconstruct from an empty list. A later page failing is fine: we keep what we got.
    """
    max_pages = int(pages if pages is not None else
                    getattr(Config, "WORKDAY_MAX_PAGES_PER_BOARD", 50))
    out, offset, total = [], 0, None
    reached = False
    pages_read = 0
    partial = False
    failure_kind = None
    failed_page = None
    for _ in range(max_pages):
        page = fetch_workday_page(
            session, host, tenant, site, offset=offset, search=search)
        if page.outcome == "failed":
            failed_page = page
            if reached:
                partial, failure_kind = True, page.failure_kind
            break
        reached = True          # a page arrived and parsed -> the board is alive
        pages_read += 1
        jp = page.jobs
        # Workday returns the real `total` on the FIRST page ONLY -- every later page sends
        # total=0 (verified: amat offset=0 -> 183, offset=20 -> 0, offset=40 -> 0). Assigning
        # it every iteration therefore clobbered the real count with 0, which then (a) made
        # the early-exit below fire at `offset >= 0` so the loop always stopped after 2 pages
        # regardless of `pages`, silently dropping ~32% of the requested depth, and (b) got
        # persisted as total_count=0, which makes the registry's tech_heavy signal
        # (total >= 5 and tech/total >= 0.30) impossible to satisfy -- so every multi-page
        # board scored 1 HPS point low and was polled less often than it earned.
        t = page.total
        if total is None and t:
            total = t
        if not jp:
            break
        out.extend(jp)
        offset = page.next_offset if page.next_offset is not None else offset + page.page_rows
        if page.terminal:
            break
        if total and offset >= total:   # `total` falsy = unknown, NOT "zero results left"
            break
    if not reached:
        cause = failed_page or WorkdayFetchResult([], 0, "failed", "transient")
        raise BoardUnreachable(
            f"{host}/{tenant}/{site}: no page could be fetched",
            failure_kind=cause.failure_kind or "transient", http_status=cause.http_status,
            error_type=cause.error_type, error=cause.error)
    if total and offset < total and pages_read >= max_pages:
        partial, failure_kind = True, "capacity"
        logger.warning("Workday pagination safety rail reached before reported total", extra={
            "event": "workday_pagination_rail", "service": "Workday",
            "host": host, "tenant": tenant, "site": site, "pages": pages_read,
            "rows": len(out), "reported_total": total,
            "jobs_not_fetched": max(0, int(total) - len(out))})
    cause = failed_page if partial and failed_page is not None else None
    return WorkdayFetchResult(out, total or 0,
                              "partial" if partial else "changed", failure_kind,
                              http_status=getattr(cause, "http_status", None),
                              error_type=getattr(cause, "error_type", None),
                              error=getattr(cause, "error", None))


def fetch_workday_jd_detail(session, host, tenant, site, external_path, timeout=12):
    """Fetch one Workday detail document without throwing away its role evidence."""
    try:
        # Listing externalPath is "/job/<path>"; the CXS detail endpoint already
        # carries "/job", so strip a leading "/job" to avoid ".../job/job/..." (404).
        # The no-leading-slash variant ("job/<path>") must keep a separator after the strip
        # -- it used to produce ".../job" + "ABC-123" = ".../jobABC-123", a guaranteed 404
        # that silently cost the experience for that posting.
        ep = external_path or ""
        if ep.startswith("/job"):
            ep = ep[len("/job"):]
        elif ep.startswith("job/"):
            ep = ep[len("job"):]        # keep the "/" so the join stays ".../job/<path>"
        if ep and not ep.startswith("/"):
            ep = "/" + ep
        url = f"https://{host}/wday/cxs/{tenant}/{site}/job{ep}"
        from src.dispatch.request_gate import before_request
        before_request()
        status, detail = _json_request(session, "get", url, timeout=timeout)
        if status != 200:
            return {}
        # Workday detail has jobPostingInfo.jobDescription (HTML)
        info = detail.get("jobPostingInfo") or detail
        jd = info.get("jobDescription") or info.get("description") or ""
        from src import archive
        archive.record("myworkdayjobs.com", [(detail, {
            "title": info.get("title"), "location": info.get("location"),
            "description": jd})], board=f"{host}:{tenant}:{site}", company=tenant,
            kind="detail")
        places = []
        for value in (info.get("location"), info.get("primaryLocation"),
                      *(info.get("additionalLocations") or [])):
            if isinstance(value, str) and value.strip():
                places.append({"name": value.strip()})
            elif isinstance(value, dict):
                places.append(value)
        requisition_location = info.get("jobRequisitionLocation") or {}
        if isinstance(requisition_location, dict):
            country = requisition_location.get("country") or {}
            if isinstance(country, dict) and country.get("alpha2Code"):
                places.append({"country_code": country.get("alpha2Code"),
                               "name": requisition_location.get("descriptor")})
        experience = extract_experience_from_jd(jd) if jd else None
        return {
            "experience": experience,
            "experience_raw": experience,
            "experience_source": "jd_numeric" if experience else None,
            "role_evidence_raw": str(jd)[:8000] if jd else "",
            "role_evidence_source": "workday_description" if jd else None,
            "structured_places": places,
            "work_mode": str(info.get("remoteType") or "").lower() or None,
            "published": info.get("startDate") or info.get("datePosted"),
            "source_posted_value": info.get("startDate") or info.get("datePosted"),
        }
    except Exception:
        return {}


def fetch_workday_jd(session, host, tenant, site, external_path, timeout=12):
    """Backward-compatible experience-only view used by callers and operator scripts."""
    return fetch_workday_jd_detail(
        session, host, tenant, site, external_path, timeout=timeout
    ).get("experience")


def fetch_workday_jds(session, host, tenant, site, jobs, jitter=(0.3, 1.0)):
    """Enrich `jobs` in place with an 'experience' key parsed from each Workday JD.

    Runs SERIALLY on the caller's thread, using the caller's own session — deliberately NOT a
    nested thread pool. Three reasons:
      1. curl_cffi sessions are not thread-safe; a nested pool would have to share this one
         session across its worker threads (a data race — the original bug here).
      2. Every one of these detail GETs hits the SAME Workday host, which throttles hard.
         Serial + jitter is gentler than N-wide concurrency to a single host, and it's the
         steady, spike-free pace the scheduler is designed around.
      3. The caller filters to India, but does not role-filter. A broad employer can therefore
         produce hundreds of detail requests; that latency is tracked as an operational issue and
         should eventually move to a resumable enrichment queue rather than a per-host burst.
    Concurrency across DIFFERENT boards/hosts is provided by the outer per-board pool in
    adapters/workday.py — that's where parallelism belongs (distinct hosts, own sessions).
    """
    paths = [(i, j.get("_externalPath", "")) for i, j in enumerate(jobs) if j.get("_externalPath")]
    for k, (idx, path) in enumerate(paths):
        detail = fetch_workday_jd_detail(session, host, tenant, site, path)
        if detail.get("experience"):
            jobs[idx]["experience"] = detail["experience"]
        if detail.get("role_evidence_raw"):
            jobs[idx]["role_evidence_raw"] = detail["role_evidence_raw"]
            jobs[idx]["role_evidence_source"] = detail["role_evidence_source"]
        for field in ("structured_places", "work_mode", "published", "source_posted_value"):
            if detail.get(field) is not None:
                jobs[idx][field] = detail[field]
        if k + 1 < len(paths):
            time.sleep(random.uniform(*jitter))   # one JD at a time, same host


# Tenant discovery + probing moved out of the app: BigQuery seeds the Mongo catalog and
# the SQLite polling engine (src/registry) scrapes + tiers. This module is fetch-only now.
