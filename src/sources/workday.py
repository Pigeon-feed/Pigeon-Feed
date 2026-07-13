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

from src.database.db import Database


def _sess():
    from curl_cffi import requests as creq
    return creq.Session(impersonate="chrome124")

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _wd_col():
    return Database().db["workday_boards"]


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


# Tenant discovery + probing moved out of the app: BigQuery seeds the Mongo catalog and
# the SQLite polling engine (src/registry) scrapes + tiers. This module is fetch-only now.
