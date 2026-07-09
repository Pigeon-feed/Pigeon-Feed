"""
Niche India-source ingester — Unstop (public API), Cutshort (Next.js JSON),
Internshala (server-rendered HTML). Fresher/campus-focused sources that complement
the ATS (differentiation) and JobSpy (Indeed/LinkedIn volume) tiers. All HTTP-only
(no proxy, no browser). Every source is India-native, so no India re-filter needed.
Gated by NICHE_ENABLED / NICHE_DELIVER.
"""
import re
import json
import hashlib
from datetime import datetime, timezone

from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.services.ats_ingester import classify_category, guess_experience, _push_to_bot, _is_blocked
from src.services.ghost_filter import hard_reject, ghost_tier, dedup_key, dedup_against_db, parse_relative_date

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
SRC_DOMAIN = {"unstop": "unstop.com", "internshala": "internshala.com", "cutshort": "cutshort.io"}


def _session():
    from curl_cffi import requests as creq   # lazy: TLS-impersonation client
    return creq.Session(impersonate="chrome124")

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _pub(v):
    if not v:
        return None                        # unknown -> freshness gate stays conservative
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        pass
    return parse_relative_date(str(v))     # "posted 3 days ago" etc.; None if unparseable


# ---------------- fetchers (each returns normalized dicts) ----------------
def fetch_unstop(session, pages=60, per_page=30):
    out = []
    # BOTH jobs (~1.6k) AND internships (~800, all fresher) — was jobs-only before.
    for opp in ("jobs", "internships"):
        for p in range(1, pages + 1):
            try:
                r = session.get("https://unstop.com/api/public/opportunity/search-result"
                                f"?opportunity={opp}&per_page={per_page}&oppstatus=open&page={p}", timeout=30)
                data = (r.json().get("data") or {}).get("data") or []
            except Exception:
                break
            if not data:
                break
            for j in data:
                jd = j.get("jobDetail") or {}
                elig = [(f.get("name") or "").lower() for f in (j.get("filters") or []) if f.get("type") == "eligible"]
                if opp == "internships" or any("student" in e or "fresher" in e for e in elig):
                    exp = "Entry-level"
                elif jd.get("min_experience"):
                    exp = f"{jd.get('min_experience')}+ years"
                else:
                    exp = None
                loc = "Remote" if jd.get("type") == "wfh" else (
                    ", ".join(str(x) for x in (jd.get("locations") or [])) or "India")
                out.append({"title": j.get("title", ""), "company": (j.get("organisation") or {}).get("name", ""),
                            "location": loc, "url": j.get("seo_url") or j.get("public_url", ""),
                            "exp": exp, "published": j.get("updated_at") or j.get("posting_date"), "src": "unstop"})
    return out


def _deep_find_jobs(o):
    """Find the jobs list inside Cutshort's __NEXT_DATA__ (identified by job-shaped dicts)."""
    if isinstance(o, dict):
        for v in o.values():
            r = _deep_find_jobs(v)
            if r:
                return r
    elif isinstance(o, list):
        if o and isinstance(o[0], dict) and "headline" in o[0] and "publicUrl" in o[0]:
            return o
        for v in o:
            r = _deep_find_jobs(v)
            if r:
                return r
    return None

def _cutshort_exp(exp_range):
    if isinstance(exp_range, dict):
        lo = exp_range.get("min")
        if lo == 0:
            return "Entry-level"
        if lo is not None:
            return f"{lo}+ years"
    return None

# Cutshort's ?page=N doesn't paginate (SSR always renders page 1). But its
# per-skill URLs each render ~50 jobs — so iterate skills instead.
CUTSHORT_SKILLS = ["python", "java", "javascript", "nodejs", "reactjs", "angular", "php",
    "dotnet", "android", "ios", "devops", "aws", "machine-learning", "golang", "fullstack",
    "sql", "qa-automation", "testing"]

def fetch_cutshort(session, skills=None):
    out = []
    for sk in (skills or CUTSHORT_SKILLS):
        try:
            r = session.get(f"https://cutshort.io/jobs/{sk}-jobs", timeout=25)
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
            jobs = _deep_find_jobs(json.loads(m.group(1))) if m else None
        except Exception:
            continue
        if not jobs:
            continue
        for j in jobs:
            cd = j.get("companyDetails") or {}
            out.append({"title": j.get("headline", ""),
                        "company": cd.get("name") or cd.get("companyName") or "",
                        "location": ", ".join(str(l) for l in (j.get("locations") or [])) or "India",
                        "url": j.get("publicUrl", ""), "exp": _cutshort_exp(j.get("expRange")),
                        "published": None, "src": "cutshort"})
    return out


# Internshala tech-category slugs (verified) — query these directly so we're not
# fetching 76% non-tech from the generic /jobs/ feed.
INTERNSHALA_CATS = ["software-development-jobs", "computer-science-jobs", "programming-jobs",
    "data-science-jobs", "web-development-jobs", "it-jobs"]

def fetch_internshala(session, pages_per_cat=10):
    from bs4 import BeautifulSoup
    out = []
    for cat in INTERNSHALA_CATS:
      for p in range(1, pages_per_cat + 1):
        url = f"https://internshala.com/jobs/{cat}/" if p == 1 else f"https://internshala.com/jobs/{cat}/page-{p}/"
        try:
            r = session.get(url, timeout=30)
            cards = BeautifulSoup(r.text, "html.parser").select(".individual_internship")
        except Exception:
            break
        if not cards:
            break
        for c in cards:
            te = c.select_one(".job-internship-name, .profile, h3 a, h3")
            ce = c.select_one(".company-name, .company_name, .company p, .company")
            le = c.select_one(".locations, .location_link, .row-1-item.locations")
            a = c.select_one("a.job-title-href, h3 a, a.view_detail_button")
            url = (a.get("href") if a else "") or ""
            if url.startswith("/"):
                url = "https://internshala.com" + url
            pe = c.select_one(".status-success, .status-info, [class*='posted']")
            posted = pe.get_text(strip=True) if pe else ""
            if not posted:
                mm = re.search(r"(today|few hours ago|\d+\s+(?:day|week|hour|month)s?\s+ago)",
                               c.get_text(" ", strip=True), re.I)
                posted = mm.group(0) if mm else ""
            out.append({"title": te.get_text(strip=True) if te else "",
                        "company": ce.get_text(strip=True) if ce else "",
                        "location": le.get_text(strip=True) if le else "India",
                        "url": url, "exp": None, "published": posted or None, "src": "internshala"})
    return out


FETCHERS = {"unstop": fetch_unstop, "cutshort": fetch_cutshort, "internshala": fetch_internshala}


# ---------------- ingest ----------------
def ingest(deliver=False, sources=None, max_deliver=200, fresh=True):
    sources = sources or ["unstop", "cutshort", "internshala"]
    # shallow (newest pages) for frequent scheduled runs; deep for a one-off backfill
    depth = {"unstop": {"pages": 3 if fresh else 60},
             "internshala": {"pages_per_cat": 2 if fresh else 10},
             "cutshort": {}}
    session = _session()
    db = Database()
    now = datetime.now(timezone.utc)
    schemas, seen = [], set()
    dropped = {"scam": 0, "ghost": 0, "nontech": 0}

    for src in sources:
        try:
            rows = FETCHERS[src](session, **depth.get(src, {}))
        except Exception as e:
            logger.warning("Niche fetch failed", extra={"service": "NicheIngester", "src": src,
                           "error_type": type(e).__name__, "error": str(e)[:150]})
            continue
        logger.info("Niche source fetched", extra={"service": "NicheIngester", "src": src, "rows": len(rows)})
        for j in rows:
            url = (j.get("url") or "").strip()
            title = (j.get("title") or "").strip()
            if not url or not title or url in seen:
                continue
            cat = classify_category(title, source_scoped=True)   # Unstop IT / Internshala tech cats
            if not cat:
                dropped["nontech"] += 1; continue
            company = (j.get("company") or "").strip()
            if hard_reject(f"{title} {company}"):
                dropped["scam"] += 1; continue
            pub = _pub(j.get("published"))
            tier, _s, _r = ghost_tier(title, pub, now, is_staffing=_is_blocked(company))
            if tier == "likely_ghost":
                dropped["ghost"] += 1; continue
            seen.add(url)
            schemas.append(JobSchema(
                _id=_job_id(url), title=title[:200], company=company[:120],
                location=(j.get("location") or "India")[:120],
                job_type=("Internship" if "intern" in title.lower() else "Full-time"),
                job_url=url, source_url=f"niche:{src}", source=SRC_DOMAIN[src], category=cat,
                published_time=pub, experience_required=(j.get("exp") or guess_experience(title)),
                job_summary=f"{cat.title()} role at {company}. Via {src}.",
                status="processed", updated_at=now,
                dedup_key=dedup_key(title, company), ghost_tier=tier))

    schemas = dedup_against_db(schemas, db.jobs)
    inserted = db.add_jobs(schemas)
    logger.info("Niche ingest wrote jobs", extra={"service": "NicheIngester", "sources": sources,
                "candidates": len(schemas), "net_new": inserted, "dropped": dropped,
                "event_category": "job_lifecycle"})

    delivered = 0
    if deliver and inserted:
        new_ids = _which_are_new([s.id for s in schemas])
        for s in schemas:
            if delivered >= max_deliver:
                break
            if s.id in new_ids and _push_to_bot(s):
                delivered += 1
        logger.info("Niche ingest delivered", extra={"service": "NicheIngester", "delivered": delivered})

    return {"candidates": len(schemas), "net_new": inserted, "dropped": dropped, "delivered": delivered}


def _which_are_new(ids):
    found = Database().jobs.find({"_id": {"$in": ids}, "source": {"$in": list(SRC_DOMAIN.values())}}, {"_id": 1})
    return {d["_id"] for d in found}


def run_niche_ingest():
    if not getattr(Config, "NICHE_ENABLED", False):
        return
    ingest(deliver=getattr(Config, "NICHE_DELIVER", False), fresh=getattr(Config, "FRESH_MODE", True))


if __name__ == "__main__":
    print(ingest(deliver=False))
