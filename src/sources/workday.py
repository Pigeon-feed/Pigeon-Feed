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
    """


@dataclass(frozen=True)
class WorkdayFetchResult:
    jobs: list
    total: int
    outcome: str = "changed"
    failure_kind: str | None = None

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
    for _ in range(max_pages):
        try:
            from src.dispatch.request_gate import before_request
            before_request()
            status, d = _json_request(
                session, "post", f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                json={"appliedFacets": {}, "limit": 20, "offset": offset,
                      "searchText": search}, timeout=25)
            if status != 200:
                if reached:
                    partial, failure_kind = True, (
                        "rate_limited" if status == 429 else
                        "policy" if status in {401, 403, 407} else "transient")
                break
        except Exception:
            if reached:
                partial, failure_kind = True, "transient"
            break
        reached = True          # a page arrived and parsed -> the board is alive
        pages_read += 1
        jp = d.get("jobPostings") or []
        # Workday returns the real `total` on the FIRST page ONLY -- every later page sends
        # total=0 (verified: amat offset=0 -> 183, offset=20 -> 0, offset=40 -> 0). Assigning
        # it every iteration therefore clobbered the real count with 0, which then (a) made
        # the early-exit below fire at `offset >= 0` so the loop always stopped after 2 pages
        # regardless of `pages`, silently dropping ~32% of the requested depth, and (b) got
        # persisted as total_count=0, which makes the registry's tech_heavy signal
        # (total >= 5 and tech/total >= 0.30) impossible to satisfy -- so every multi-page
        # board scored 1 HPS point low and was polled less often than it earned.
        t = d.get("total")
        if total is None and t:
            total = t
        if not jp:
            break
        for j in jp:
            if not isinstance(j, dict):
                continue      # a null/garbage element used to AttributeError out of the whole
                              # board, recording a healthy board as a failed fetch
            path = j.get("externalPath") or ""
            out.append({"title": j.get("title", ""), "location": j.get("locationsText") or "",
                        "url": f"https://{host}/{site}{path}" if path else "",
                        "posted": j.get("postedOn") or j.get("postedOnDate"),
                        "_externalPath": path})
        offset += 20
        if total and offset >= total:   # `total` falsy = unknown, NOT "zero results left"
            break
        if len(jp) < 20:         # authoritative end when a tenant omits/zeros `total`
            break
    if not reached:
        raise BoardUnreachable(f"{host}/{tenant}/{site}: no page could be fetched")
    if total and offset < total and pages_read >= max_pages:
        partial, failure_kind = True, "capacity"
        logger.warning("Workday pagination safety rail reached before reported total", extra={
            "event": "workday_pagination_rail", "service": "Workday",
            "host": host, "tenant": tenant, "site": site, "pages": pages_read,
            "rows": len(out), "reported_total": total,
            "jobs_not_fetched": max(0, int(total) - len(out))})
    return WorkdayFetchResult(out, total or 0,
                              "partial" if partial else "changed", failure_kind)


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
        return {
            "experience": extract_experience_from_jd(jd) if jd else None,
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
