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

from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.services.ats_ingester import (classify_category, guess_experience, _push_to_bot,
                                       _is_blocked, _get_text, _cc_latest, is_india)
from src.services.ghost_filter import hard_reject, ghost_tier, dedup_key, dedup_against_db, parse_relative_date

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
        rows = [r for r in ex.map(probe, cands) if r]
    from pymongo import UpdateOne
    ops = [UpdateOne({"_id": r["_id"]},
                     {"$set": {k: r[k] for k in r if k != "_id"},
                      "$setOnInsert": {"added_at": datetime.now(timezone.utc)}}, upsert=True) for r in rows]
    up = _wd_col().bulk_write(ops, ordered=False).upserted_count if ops else 0
    ib = sum(1 for r in rows if r["has_india"] and not r["is_blocked"])
    logger.info("Workday registry refreshed", extra={"service": "Workday", "resolved": len(rows),
                "india_boards": ib, "new": up, "event_category": "job_lifecycle"})
    return {"resolved": len(rows), "india_boards": ib, "new": up}


def ingest(deliver=False, max_boards=None, max_deliver=200):
    db = Database()
    session = _sess()
    now = datetime.now(timezone.utc)
    boards = list(_wd_col().find({"is_active": True, "has_india": True, "is_blocked": {"$ne": True}}))
    if max_boards:
        boards = boards[:max_boards]
    schemas, seen, dropped = [], set(), {"scam": 0, "ghost": 0}

    for b in boards:
        jobs, _ = _fetch(session, b["host"], b["tenant"], b["site"], pages=3)
        for j in jobs:
            url = j["url"]
            if not url or url in seen or not is_india(j["location"]):
                continue
            cat = classify_category(j["title"])
            if not cat:
                continue
            if hard_reject(j["title"]):
                dropped["scam"] += 1; continue
            pub = parse_relative_date(j.get("posted"), now)   # "Posted 3 Days Ago" -> real date
            tier, _s, _r = ghost_tier(j["title"], pub, now)
            if tier == "likely_ghost":
                dropped["ghost"] += 1; continue
            seen.add(url)
            schemas.append(JobSchema(
                _id=_job_id(url), title=j["title"][:200], company=b["company_name"][:120],
                location=j["location"][:120], job_type="Full-time", job_url=url, source_url=b["host"],
                source="myworkdayjobs.com", category=cat, published_time=pub,
                experience_required=guess_experience(j["title"]),
                job_summary=f"{cat.title()} role at {b['company_name']}. Via Workday.",
                status="processed", updated_at=now,
                dedup_key=dedup_key(j["title"], b["company_name"]), ghost_tier=tier))

    schemas = dedup_against_db(schemas, db.jobs)
    inserted = db.add_jobs(schemas)
    logger.info("Workday ingest wrote jobs", extra={"service": "Workday", "candidates": len(schemas),
                "net_new": inserted, "dropped": dropped, "event_category": "job_lifecycle"})

    delivered = 0
    if deliver and inserted:
        found = {d["_id"] for d in db.jobs.find(
            {"_id": {"$in": [s.id for s in schemas]}, "source": "myworkdayjobs.com"}, {"_id": 1})}
        for s in schemas:
            if delivered >= max_deliver:
                break
            if s.id in found and _push_to_bot(s):
                delivered += 1
    return {"candidates": len(schemas), "net_new": inserted, "dropped": dropped, "delivered": delivered}


def run_workday_registry_refresh():
    if getattr(Config, "WORKDAY_ENABLED", False):
        refresh_workday()

def run_workday_ingest():
    if getattr(Config, "WORKDAY_ENABLED", False):
        if _wd_col().estimated_document_count() == 0:
            refresh_workday()
        ingest(deliver=getattr(Config, "WORKDAY_DELIVER", False))


if __name__ == "__main__":
    print(refresh_workday(cap=500))
    print(ingest(deliver=False))
