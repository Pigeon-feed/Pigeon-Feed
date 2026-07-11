"""
Workday ingester — MNC / GCC careers via Workday's public `wday/cxs` JSON API
(POST, no auth). Enumerates {tenant}.wd{N}.myworkdayjobs.com tenants from Common
Crawl, POSTs the cxs endpoint with an India searchText, filters to India tech,
ghost-filters, dedups. Registry in `workday_boards`. Gated by WORKDAY_ENABLED.

This tier is India-valuable: Workday is what big MNCs / global-capability-centers
run, and many hire heavily in Bangalore/Hyderabad.
"""
import re
import json
import hashlib
import urllib.parse
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

from src.config import Config, logger, run_context, in_current_context
from src.database.db import Database
from src.sources.ats import _get_text, _cc_latest
from src.pipeline.categorize import is_india, _is_blocked

_HOST_RE = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$")
_LOCALE = re.compile(r"^[a-z]{2}(-[a-zA-Z]{2,})?$")   # en, en-US, de-DE ...
_JUNK_SITE = {"robots.txt", "sitemap.xml", "favicon.ico", "wday", "cxs", "job", "jobs",
              "details", "apply", "search", "api", "assets", "static"}


def _sess():
    from curl_cffi import requests as creq
    return creq.Session(impersonate="chrome124")

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _wd_col():
    return Database().db["workday_boards"]


def _enumerate(cap):
    base = _cc_latest()
    if not base:
        return []
    txt = _get_text(f"https://index.commoncrawl.org/{base}-index?url=myworkdayjobs.com"
                    f"&matchType=domain&output=json&fl=url&limit=150000&from=20250101", timeout=150)
    found = {}
    for line in (txt or "").splitlines():
        try:
            u = json.loads(line).get("url", "")
        except Exception:
            continue
        pr = urllib.parse.urlparse(u)
        m = _HOST_RE.match(pr.netloc.lower())
        if not m:
            continue
        tenant, _wdn = m.groups()
        for seg in pr.path.strip("/").split("/"):
            sg = seg.strip()
            if sg and not _LOCALE.match(sg) and sg.lower() not in _JUNK_SITE and "." not in sg and not sg.isdigit():
                found[(pr.netloc.lower(), tenant, sg)] = True
                break
        if len(found) >= cap:
            break
    return list(found.keys())


def _fetch(session, host, tenant, site, pages=3, search="India"):
    out, offset, total = [], 0, None
    for _ in range(pages):
        try:
            r = session.post(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                             json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": search},
                             timeout=25)
            if r.status_code != 200:
                break
            d = r.json()
        except Exception:
            break
        jp = d.get("jobPostings") or []
        total = d.get("total")
        if not jp:
            break
        for j in jp:
            path = j.get("externalPath") or ""
            out.append({"title": j.get("title", ""), "location": j.get("locationsText") or "",
                        "url": f"https://{host}/{site}{path}" if path else "",
                        "posted": j.get("postedOn") or j.get("postedOnDate")})
        offset += 20
        if total is not None and offset >= total:
            break
    return out, (total or 0)


def refresh_workday(cap=None, max_workers=16):
    cap = cap if cap is not None else getattr(Config, "WORKDAY_ENUM_CAP", 1500)
    cands = _enumerate(cap)
    logger.info("Workday enumerate", extra={"service": "Workday", "candidates": len(cands)})
    session = _sess()

    def probe(t):
        host, tenant, site = t
        jobs, total = _fetch(session, host, tenant, site, pages=1)
        if total == 0 and not jobs:
            return None
        india = [j for j in jobs if is_india(j["location"])]
        return {"_id": f"{tenant}/{site}", "host": host, "tenant": tenant, "site": site,
                "company_name": re.sub(r"[-_]+", " ", tenant).title(), "total": total,
                "india_count": len(india), "has_india": len(india) > 0,
                "is_blocked": _is_blocked(tenant), "is_active": True,
                "last_checked_at": datetime.now(timezone.utc)}

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        rows = [r for r in ex.map(in_current_context(probe), cands) if r]   # preserve run_id
    from pymongo import UpdateOne
    ops = [UpdateOne({"_id": r["_id"]},
                     {"$set": {k: r[k] for k in r if k != "_id"},
                      "$setOnInsert": {"added_at": datetime.now(timezone.utc)}}, upsert=True) for r in rows]
    up = _wd_col().bulk_write(ops, ordered=False).upserted_count if ops else 0
    ib = sum(1 for r in rows if r["has_india"] and not r["is_blocked"])
    logger.info("Workday registry refreshed", extra={
        "event": "registry_refresh_complete", "service": "Workday", "registry": "workday",
        "outcome": "ok", "resolved": len(rows), "india_boards": ib, "new_boards": up})
    return {"resolved": len(rows), "india_boards": ib, "new": up}


def run_workday_registry_refresh():
    if getattr(Config, "WORKDAY_ENABLED", False):
        with run_context("workday_registry"):
            refresh_workday()
