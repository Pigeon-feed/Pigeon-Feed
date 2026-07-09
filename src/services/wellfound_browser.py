"""
Wellfound (AngelList) browser fetcher — startup/tech jobs, India-scoped. Wellfound
is DataDome-gated (plain HTTP -> 403), so like Naukri it needs a HEADED stealth
browser through the proxy. Jobs render into __NEXT_DATA__ Apollo state (no clean
public XHR). We read the SEO role pages /role/l/{role}/india (India by construction)
and pull the JobListingSearchResult nodes (title/location/liveStartAt/jobType).
Note: Wellfound hides the company name in search results -> company left blank.
Gated by WELLFOUND_ENABLED; needs xvfb on a headless server (like Naukri).
"""
import re
import ast
import json
import hashlib
from datetime import datetime, timezone

from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.services.ats_ingester import classify_category, guess_experience, _push_to_bot
from src.services.ghost_filter import hard_reject, ghost_tier, dedup_key, dedup_against_db

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
ROLES = ["software-engineer", "data-scientist", "devops-engineer", "machine-learning-engineer",
         "backend-engineer", "frontend-engineer", "full-stack-engineer", "product-manager",
         "designer", "qa-engineer"]


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _proxy_dict():
    proxies = getattr(Config, "JOBSPY_PROXIES", None)
    if not proxies:
        return None
    m = re.match(r"(?:https?://)?([^:]+):([^@]+)@(.+)", proxies[0])
    return {"server": f"http://{m.group(3)}", "username": m.group(1), "password": m.group(2)} if m else None

def _epoch(v):
    try:
        return datetime.fromtimestamp(int(v), tz=timezone.utc)
    except Exception:
        return None

def _locs(v):
    try:
        got = ast.literal_eval(v) if isinstance(v, str) else v
        return ", ".join(str(x) for x in got) if isinstance(got, list) else str(got or "")
    except Exception:
        return str(v or "")


def fetch_wellfound(roles=None):
    from patchright.sync_api import sync_playwright
    roles = roles or ROLES
    headless = getattr(Config, "NAUKRI_HEADLESS", False)   # MUST be headed (DataDome); reuse the flag
    out, seen = [], set()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless, proxy=_proxy_dict(), args=["--start-maximized"])
        page = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}).new_page()
        for role in roles:
            try:
                page.goto(f"https://wellfound.com/role/l/{role}/india",
                          wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(4000)
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page.content(), re.S)
                if not m:
                    continue
                apollo = json.loads(m.group(1))["props"]["pageProps"].get("apolloState", {})
                apollo = apollo.get("data", apollo)
            except Exception as e:
                logger.warning("Wellfound nav failed", extra={"service": "Wellfound", "role": role, "error": str(e)[:120]})
                continue
            for k, n in apollo.items():
                if not (isinstance(n, dict) and n.get("__typename") == "JobListingSearchResult"):
                    continue
                jid = n.get("id")
                url = f"https://wellfound.com/jobs/{jid}" if jid else ""
                if not url or url in seen:
                    continue
                seen.add(url)
                out.append({"title": n.get("title", ""), "company": "",
                            "location": _locs(n.get("locationNames")) or ("Remote" if str(n.get("remote")) == "True" else "India"),
                            "url": url, "job_type": n.get("jobType"), "published": _epoch(n.get("liveStartAt"))})
        browser.close()
    return out


def ingest(deliver=False, roles=None, max_deliver=200):
    rows = fetch_wellfound(roles=roles)
    db = Database()
    now = datetime.now(timezone.utc)
    schemas, dropped = [], {"scam": 0, "ghost": 0}
    for j in rows:
        title = (j.get("title") or "").strip()
        url = j.get("url") or ""
        if not title or not url:
            continue
        cat = classify_category(title, source_scoped=True)   # /role/ pages are tech-scoped
        if not cat:
            continue
        if hard_reject(title):
            dropped["scam"] += 1; continue
        pub = j.get("published")
        tier, _s, _r = ghost_tier(title, pub, now)
        if tier == "likely_ghost":
            dropped["ghost"] += 1; continue
        schemas.append(JobSchema(
            _id=_job_id(url), title=title[:200], company="", location=(j.get("location") or "India")[:120],
            job_type=(j.get("job_type") or "Full-time"), job_url=url, source_url="wellfound:browser",
            source="wellfound.com", category=cat, published_time=pub,
            experience_required=guess_experience(title),
            job_summary=f"{cat.title()} startup role ({j.get('location')}). Via Wellfound.",
            status="processed", updated_at=now,
            dedup_key=dedup_key(title, j.get("location") or ""), ghost_tier=tier))

    schemas = dedup_against_db(schemas, db.jobs)
    inserted = db.add_jobs(schemas)
    logger.info("Wellfound ingest wrote jobs", extra={"service": "Wellfound", "fetched": len(rows),
                "candidates": len(schemas), "net_new": inserted, "dropped": dropped, "event_category": "job_lifecycle"})
    delivered = 0
    if deliver and inserted:
        found = {d["_id"] for d in db.jobs.find({"_id": {"$in": [s.id for s in schemas]}, "source": "wellfound.com"}, {"_id": 1})}
        for s in schemas:
            if delivered >= max_deliver:
                break
            if s.id in found and _push_to_bot(s):
                delivered += 1
    return {"fetched": len(rows), "candidates": len(schemas), "net_new": inserted, "dropped": dropped, "delivered": delivered}


def run_wellfound_ingest():
    if getattr(Config, "WELLFOUND_ENABLED", False):
        ingest(deliver=getattr(Config, "WELLFOUND_DELIVER", False))


if __name__ == "__main__":
    print(ingest(deliver=False, roles=["software-engineer", "data-scientist", "product-manager"]))
