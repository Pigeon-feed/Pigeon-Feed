"""
ATS source — the fetch + registry layer for the ATS adapter (adapters/ats.py).

Pulls jobs DIRECTLY from public ATS job-board JSON APIs (Greenhouse / Lever / Ashby /
SmartRecruiters / Workable / Breezy / Keka / Zoho / greytHR / Zappyhire) and maintains
the company->ATS registry in the `ats_boards` collection (Common Crawl + OSS-repo slug
enumeration). Every posting has a stable ATS id, so dedup is free (job _id = md5(url)).

Classification / ghost-filtering / dedup / write live in the pipeline; category +
India + staffing intelligence in pipeline/categorize; delivery in the delivery worker.
The whole scheduled registry refresh is gated behind Config.ATS_INGESTER_ENABLED (OFF).
"""
import os
import re
import ssl
import json
import time
import hashlib
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

from src.config import Config, logger, run_context, in_current_context
from src.database.db import Database
from src.pipeline.categorize import is_india, _is_blocked

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
_CTX = ssl.create_default_context()

# Public job-list repos to seed slugs from — the ONLY enumeration path for Lever
# (Common Crawl can't see it: robots.txt-blocked). Slugs are regexed out of the text.
OSS_SEED_URLS = [
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2026-Internships/dev/README.md",
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md",
    "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/README.md",
    "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/NEW_GRAD_INTL.md",
    "https://raw.githubusercontent.com/vanshb03/Summer2026-Internships/dev/README.md",
]
_OSS_RE = {
    "gh": re.compile(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9][a-z0-9\-]{1,40})", re.I),
    "gh_api": re.compile(r"boards-api\.greenhouse\.io/v1/boards/([a-z0-9][a-z0-9\-]{1,40})", re.I),
    "lv": re.compile(r"jobs\.lever\.co/([a-z0-9][a-z0-9\-]{1,40})", re.I),
    "as": re.compile(r"jobs\.ashbyhq\.com/([a-z0-9][a-z0-9\-]{1,40})", re.I),
}

JUNK = {"", "embed", "jobs", "careers", "job", "api", "v1", "o", "apply", "static", "assets", "board",
    "boards", "posting", "postings", "search", "widget", "account", "accounts", "companies", "v3"}


# ------------------------- low-level HTTP -------------------------
def _get_text(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.read().decode("utf-8", "replace") if r.status == 200 else None
    except Exception:
        return None

def _get_json(url, timeout=20, retries=1):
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
# each returns (company_name, [ {title, location, url, job_type} ]) or None if the board doesn't exist
def fetch_greenhouse(slug):
    d = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    meta = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    name = (meta or {}).get("name") or _slug_to_name(slug)
    jobs = [{"title": j.get("title", ""), "location": (j.get("location") or {}).get("name", "") or "",
             "url": j.get("absolute_url", ""), "job_type": None,
             "published": _epoch_or_iso(j.get("updated_at"))} for j in d["jobs"]]
    return name, jobs

def fetch_lever(slug):
    d = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(d, list):
        return None
    jobs = [{"title": j.get("text", ""), "location": (j.get("categories") or {}).get("location", "") or "",
             "url": j.get("hostedUrl", ""), "job_type": (j.get("categories") or {}).get("commitment"),
             "published": _epoch_or_iso(j.get("createdAt"))} for j in d]
    return _slug_to_name(slug), jobs

def fetch_ashby(slug):
    d = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    jobs = [{"title": j.get("title", ""), "location": j.get("location", "") or "",
             "url": j.get("jobUrl") or j.get("applicationUrl") or "",
             "job_type": j.get("employmentType"), "published": _epoch_or_iso(j.get("publishedDate"))} for j in d["jobs"]]
    return _slug_to_name(slug), jobs

def fetch_smartrecruiters(slug):
    d = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
    if not isinstance(d, dict) or "content" not in d:
        return None
    jobs = []
    for j in d["content"]:
        loc = j.get("location") or {}
        loc_str = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        jobs.append({"title": j.get("name", ""), "location": loc_str,
                     "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}" if j.get("id") else "",
                     "job_type": (j.get("typeOfEmployment") or {}).get("label"),
                     "published": _epoch_or_iso(j.get("releasedDate"))})
    return _slug_to_name(slug), jobs

def fetch_workable(slug):
    d = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    name = d.get("name") or _slug_to_name(slug)
    jobs = [{"title": j.get("title", ""),
             "location": ", ".join(x for x in [j.get("city"), j.get("country")] if x),
             "url": j.get("url") or j.get("application_url") or "",
             "job_type": j.get("employment_type"), "published": _epoch_or_iso(j.get("published_on"))} for j in d["jobs"]]
    return name, jobs

def _bz_part(v):
    if isinstance(v, dict):
        return str(v.get("name") or "")
    return str(v) if v else ""

def fetch_breezy(slug):
    d = _get_json(f"https://{slug}.breezy.hr/json")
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
        jobs.append({"title": j.get("name", ""), "location": loc_str,
                     "url": j.get("url") or f"https://{slug}.breezy.hr/p/{j.get('_id', '')}",
                     "job_type": jt.get("name") if isinstance(jt, dict) else jt,
                     "published": _epoch_or_iso(j.get("published_date"))})
    return _slug_to_name(slug), jobs

_KEKA_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

def fetch_keka(slug):
    """Keka (Indian HRMS, small/mid India cos). 2-step: careers page has a portal
    GUID -> the embedjobs API returns rich jobs (publishedOn ISO, jobLocations w/ country)."""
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
    return _slug_to_name(slug), jobs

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

def fetch_zoho(slug):
    """Zoho Recruit (huge among Indian SMBs) — public career API, no auth."""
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
    return _slug_to_name(slug), jobs

def fetch_greythr(slug):
    """greytHR Recruit (Indian HRMS) — public POST career API. India-native, so no
    location names (they're IDs) -> label India; the API's created_at is a real date."""
    d = _post_json_body(f"https://{slug}.greythr.com/hire/api/career/published_jobs/", {})
    raw = (d or {}).get("data") if isinstance(d, dict) else None
    if not raw:
        return None
    jobs = [{"title": j.get("title", ""), "location": "India",
             "url": f"https://{slug}.greythr.com/hire/jobs/{j.get('slug') or j.get('id')}",
             "job_type": j.get("job_type"), "published": _epoch_or_iso(j.get("created_at"))} for j in raw]
    return _slug_to_name(slug), jobs

def fetch_zappyhire(slug):
    """Zappyhire (small Ernakulam ATS, India). Public jobsearch API."""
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
    return _slug_to_name(slug), jobs

FETCHERS = {"gh": fetch_greenhouse, "lv": fetch_lever, "as": fetch_ashby, "sr": fetch_smartrecruiters,
            "wk": fetch_workable, "bz": fetch_breezy, "ke": fetch_keka, "zr": fetch_zoho, "gt": fetch_greythr,
            "zp": fetch_zappyhire}
ATS_NAME = {"gh": "greenhouse", "lv": "lever", "as": "ashby", "sr": "smartrecruiters", "wk": "workable",
            "bz": "breezy", "ke": "keka", "zr": "zoho", "gt": "greythr", "zp": "zappyhire"}
ATS_SOURCE = {"gh": "greenhouse.io", "lv": "lever.co", "as": "ashbyhq.com", "sr": "smartrecruiters.com",
              "wk": "workable.com", "bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com",
              "gt": "greythr.com", "zp": "zappyhire.com"}
CC_HOSTS = {"gh": ["boards.greenhouse.io", "job-boards.greenhouse.io"], "lv": ["jobs.lever.co"],
            "as": ["jobs.ashbyhq.com"], "sr": ["jobs.smartrecruiters.com"], "wk": ["apply.workable.com"]}
# Subdomain-based ATS ({company}.host) — enumerated separately (see refresh_registry)
CC_SUBDOMAIN_HOSTS = {"bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com", "gt": "greythr.com",
                      "zp": "zappyhire-multitenant-be-prod.zappyhire.com"}


# ------------------------- helpers -------------------------
def _slug_to_name(slug):
    return re.sub(r"[-_]+", " ", slug).strip().title()

def _epoch_or_iso(v):
    """Parse a real posted date from epoch-ms OR an ISO string. Returns None if
    unparseable (caller decides fallback) — NEVER silently stamp now() here, or
    the freshness gate + ghost-age signal break."""
    if not v:
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc)
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ------------------------- Common Crawl enumeration -------------------------
def _cc_latest():
    d = _get_json("https://index.commoncrawl.org/collinfo.json", timeout=30)
    return d[0].get("id") if isinstance(d, list) and d else None

def _cc_slugs(base, host, cap):
    # UNION of recency-filtered + all-time queries — maximizes distinct coverage
    # (the `from` filter helps some hosts, zeros others; union gets the best of both).
    out, seen = [], set()
    for params in ({"from": "20250101"}, {}):
        p = {"url": f"{host}/*", "output": "json", "fl": "url", "limit": "150000"}
        p.update(params)
        txt = _get_text(f"{base}?{urllib.parse.urlencode(p)}", timeout=150)
        if not txt:
            continue
        for line in txt.splitlines():
            try:
                u = json.loads(line).get("url", "")
            except Exception:
                continue
            seg = urllib.parse.urlparse(u).path.strip("/").split("/")[0].lower()
            if seg and seg not in JUNK and seg not in seen and "." not in seg and "?" not in seg:
                seen.add(seg); out.append(seg)
                if len(out) >= cap:
                    return out
    return out

def _cc_subdomains(base, host, cap):
    """Enumerate distinct {sub}.host subdomains from Common Crawl (for subdomain-based
    ATS like Breezy: {company}.breezy.hr)."""
    import json as _json
    q = urllib.parse.urlencode({"url": host, "matchType": "domain", "output": "json",
                                "fl": "url", "limit": "120000", "from": "20250101"})
    txt = _get_text(f"{base}?{q}", timeout=150)
    out, seen = [], set()
    sub_re = re.compile(rf"([a-z0-9][a-z0-9-]*)\.{re.escape(host)}$")
    for line in (txt or "").splitlines():
        try:
            h = urllib.parse.urlparse(_json.loads(line).get("url", "")).netloc.lower()
        except Exception:
            continue
        m = sub_re.match(h)
        if m:
            sub = m.group(1)
            if sub not in ("www", "app", "api", "static", "cdn") and sub not in seen:
                seen.add(sub); out.append(sub)
                if len(out) >= cap:
                    break
    return out

def _oss_seed_slugs():
    """Regex ATS board slugs out of public job-list repos. Primary source for
    Lever (Common Crawl can't index it) + supplements Greenhouse/Ashby."""
    seeds = {"gh": set(), "lv": set(), "as": set()}
    for url in OSS_SEED_URLS:
        txt = _get_text(url, timeout=30)
        if not txt:
            continue
        for s in _OSS_RE["gh"].findall(txt) + _OSS_RE["gh_api"].findall(txt):
            if s.lower() not in JUNK:
                seeds["gh"].add(s.lower())
        for s in _OSS_RE["lv"].findall(txt):
            if s.lower() not in JUNK:
                seeds["lv"].add(s.lower())
        for s in _OSS_RE["as"].findall(txt):
            if s.lower() not in JUNK:
                seeds["as"].add(s.lower())
    return seeds


# ------------------------- registry (ats_boards collection) -------------------------
def _boards_col():
    return Database().db["ats_boards"]

def refresh_registry(per_host_cap=None, max_workers=24):
    """Enumerate board slugs (Common Crawl for GH/Ashby/SmartRec/Workable + OSS
    repos for Lever), probe them, and upsert resolved boards (WITH company names,
    India counts, and a recruiter-shell `is_blocked` flag) into `ats_boards`.
    Expensive — meant to run on a slow cadence (see run_ats_registry_refresh)."""
    cap = per_host_cap if per_host_cap is not None else getattr(Config, "ATS_ENUM_CAP", 2500)
    candidates = {ats: set() for ats in FETCHERS}

    # 1) Common Crawl (Lever is robots-blocked -> yields 0; that's why OSS below)
    base = _cc_latest()
    if base:
        cc_base = f"https://index.commoncrawl.org/{base}-index"
        logger.info("ATS registry: Common Crawl enumeration", extra={"service": "ATSIngester",
                    "collection": base, "cap": cap})
        for ats, hosts in CC_HOSTS.items():
            for host in hosts:
                for s in _cc_slugs(cc_base, host, cap):
                    candidates[ats].add(s)
        for ats, host in CC_SUBDOMAIN_HOSTS.items():   # Breezy etc. (subdomain-based)
            for s in _cc_subdomains(cc_base, host, cap):
                candidates[ats].add(s)
    # 2) OSS job-list repos — the enumeration path for Lever + supplements GH/Ashby
    oss = _oss_seed_slugs()
    for ats in ("gh", "lv", "as"):
        candidates[ats].update(oss.get(ats, set()))
    logger.info("ATS registry: OSS seed", extra={"service": "ATSIngester",
                "lever": len(oss.get("lv", [])), "gh": len(oss.get("gh", [])), "as": len(oss.get("as", []))})

    tasks = [(ats, slug) for ats, slugs in candidates.items() for slug in slugs]
    logger.info("ATS registry: probing candidates", extra={"service": "ATSIngester", "candidates": len(tasks)})

    def probe(t):
        ats, slug = t
        try:
            res = FETCHERS[ats](slug)
        except Exception:
            res = None
        if not res:
            return None
        name, jobs = res
        india = [j for j in jobs if is_india(j["location"])]
        return {"_id": f"{ats}:{slug}", "ats": ATS_NAME[ats], "slug": slug, "company_name": name,
                "board_url": _board_url(ats, slug), "total_count": len(jobs), "india_count": len(india),
                "has_india": len(india) > 0, "is_blocked": _is_blocked(name), "is_active": True,
                "last_checked_at": datetime.now(timezone.utc)}

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        # in_current_context: raw executor threads don't inherit contextvars -> preserve run_id
        rows = [r for r in ex.map(in_current_context(probe), tasks) if r]

    col = _boards_col()
    from pymongo import UpdateOne
    ops = [UpdateOne({"_id": r["_id"]},
                     {"$set": {k: r[k] for k in r if k != "_id"},
                      "$setOnInsert": {"added_at": datetime.now(timezone.utc)}}, upsert=True) for r in rows]
    upserted = 0
    if ops:
        res = col.bulk_write(ops, ordered=False)
        upserted = res.upserted_count
    india_boards = sum(1 for r in rows if r["has_india"] and not r["is_blocked"])
    logger.info("ATS registry refreshed", extra={
        "event": "registry_refresh_complete", "service": "ATSIngester", "registry": "ats",
        "outcome": "ok", "resolved": len(rows), "india_boards": india_boards, "new_boards": upserted})
    return {"resolved": len(rows), "india_boards": india_boards, "new": upserted,
            "blocked": sum(1 for r in rows if r["is_blocked"])}

def _board_url(ats, slug):
    return {"gh": f"https://boards.greenhouse.io/{slug}", "lv": f"https://jobs.lever.co/{slug}",
            "as": f"https://jobs.ashbyhq.com/{slug}", "sr": f"https://jobs.smartrecruiters.com/{slug}",
            "wk": f"https://apply.workable.com/{slug}", "bz": f"https://{slug}.breezy.hr",
            "ke": f"https://{slug}.keka.com/careers", "zr": f"https://{slug}.zohorecruit.com/jobs/Careers",
            "gt": f"https://{slug}.greythr.com/hire/jobs/",
            "zp": f"https://recruitcareers.zappyhire.com/{slug}"}.get(ats, "")


# ------------------------- scheduler entrypoint -------------------------
def run_ats_registry_refresh():
    """SLOW cadence (e.g., every 2 weeks): rebuild the company->ATS registry from
    Common Crawl + OSS repos. Boards change slowly, so this is deliberately rare."""
    if not getattr(Config, "ATS_INGESTER_ENABLED", False):
        return
    with run_context("ats_registry"):
        refresh_registry()
