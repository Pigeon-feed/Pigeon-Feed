"""
Naukri browser fetcher — the ONLY way to scrape Naukri (its jobapi/v3/search
requires a reCAPTCHA v3 token that only the page's JS can generate; HTML is an
empty SPA). Launches headless Chromium through the mobile proxy, navigates the
search pages, lets Naukri's own JS mint the recaptcha token, and INTERCEPTS the
jobapi/v3/search JSON response. No paid solver, no DOM scraping.

HEAVY: needs Playwright + Chromium. Gated by NAUKRI_ENABLED (default OFF) so it
never runs until the server can handle a browser. Reuses JOBSPY_PROXIES.
"""
import re
import hashlib
from datetime import datetime, timezone

from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.services.ats_ingester import classify_category, guess_experience, _push_to_bot, _is_blocked
from src.services.ghost_filter import hard_reject, ghost_tier, dedup_key, dedup_against_db, parse_relative_date

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
# Naukri URL-slug keywords, one per tech category
KEYWORDS = ["software-developer", "data-scientist", "devops-engineer", "qa-engineer",
            "full-stack-developer", "backend-developer", "machine-learning-engineer",
            "cyber-security", "product-manager", "ui-ux-designer"]


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()

def _proxy_dict():
    proxies = getattr(Config, "JOBSPY_PROXIES", None)
    if not proxies:
        return None
    m = re.match(r"(?:https?://)?([^:]+):([^@]+)@(.+)", proxies[0])
    if not m:
        return None
    return {"server": f"http://{m.group(3)}", "username": m.group(1), "password": m.group(2)}


def fetch_naukri(keywords=None, pages=3):
    """Drive a HEADED stealth Chromium through the proxy; capture jobapi/v3/search
    JSON. Must be HEADED — Naukri's Akamai edge returns 'Access Denied' to headless
    Chromium (even patchright-headless), but a headed browser passes AND its JS mints
    the reCAPTCHA token so the API returns 200. On a headless server run under xvfb
    (e.g. `xvfb-run -a python -m src.services.naukri_browser`)."""
    from patchright.sync_api import sync_playwright   # stealth Playwright drop-in
    keywords = keywords or KEYWORDS
    captured = []
    proxy = _proxy_dict()
    headless = getattr(Config, "NAUKRI_HEADLESS", False)   # MUST be False in prod (via xvfb)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless, proxy=proxy, args=["--start-maximized"])
        ctx = browser.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 900})
        page = ctx.new_page()

        def on_resp(resp):
            if "jobapi/v3/search" in resp.url:
                try:
                    captured.append(resp.json())
                except Exception:
                    pass
        page.on("response", on_resp)

        for kw in keywords:
            for p in range(1, pages + 1):
                url = f"https://www.naukri.com/{kw}-jobs" + ("" if p == 1 else f"-{p}") + "?sort=f"  # freshness
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(3500)   # let the jobapi XHR fire (recaptcha token minted by JS)
                except Exception as e:
                    logger.warning("Naukri nav failed", extra={"service": "NaukriBrowser",
                                   "kw": kw, "page": p, "error": str(e)[:120]})
        browser.close()

    out = []
    for d in captured:
        for j in (d.get("jobDetails") or []):
            ph = {x.get("type"): x.get("label") for x in (j.get("placeholders") or [])}
            jd = j.get("jdURL") or ""
            url = ("https://www.naukri.com" + jd) if jd.startswith("/") else jd
            if not url:
                continue
            out.append({"title": j.get("title", ""), "company": j.get("companyName", ""),
                        "location": ph.get("location", "India"), "exp": ph.get("experience"),
                        "url": url, "published": j.get("footerPlaceholderLabel")})
    return out


def ingest(deliver=False, keywords=None, pages=8, max_deliver=200):
    session_jobs = fetch_naukri(keywords=keywords, pages=pages)
    db = Database()
    now = datetime.now(timezone.utc)
    schemas, seen = [], set()
    dropped = {"scam": 0, "ghost": 0, "nontech": 0}

    for j in session_jobs:
        url = (j.get("url") or "").strip()
        title = (j.get("title") or "").strip()
        if not url or not title or url in seen:
            continue
        cat = classify_category(title, source_scoped=True)   # tech-keyword search on Naukri
        if not cat:
            dropped["nontech"] += 1; continue
        company = (j.get("company") or "").strip()
        if hard_reject(f"{title} {company}"):
            dropped["scam"] += 1; continue
        pub = parse_relative_date(j.get("published"), now)   # "3 days ago" -> real date
        tier, _s, _r = ghost_tier(title, pub, now, is_staffing=_is_blocked(company))
        if tier == "likely_ghost":
            dropped["ghost"] += 1; continue
        seen.add(url)
        schemas.append(JobSchema(
            _id=_job_id(url), title=title[:200], company=company[:120],
            location=(j.get("location") or "India")[:120],
            job_type=("Internship" if "intern" in title.lower() else "Full-time"),
            job_url=url, source_url="naukri:browser", source="naukri.com", category=cat,
            published_time=pub, experience_required=(j.get("exp") or guess_experience(title)),
            job_summary=f"{cat.title()} role at {company}. Via Naukri.",
            status="processed", updated_at=now,
            dedup_key=dedup_key(title, company), ghost_tier=tier))

    schemas = dedup_against_db(schemas, db.jobs)
    inserted = db.add_jobs(schemas)
    logger.info("Naukri ingest wrote jobs", extra={"service": "NaukriBrowser", "fetched": len(session_jobs),
                "candidates": len(schemas), "net_new": inserted, "dropped": dropped,
                "event_category": "job_lifecycle"})

    delivered = 0
    if deliver and inserted:
        found = {d["_id"] for d in db.jobs.find({"_id": {"$in": [s.id for s in schemas]}, "source": "naukri.com"}, {"_id": 1})}
        for s in schemas:
            if delivered >= max_deliver:
                break
            if s.id in found and _push_to_bot(s):
                delivered += 1
    return {"fetched": len(session_jobs), "candidates": len(schemas), "net_new": inserted,
            "dropped": dropped, "delivered": delivered}


def run_naukri_ingest():
    if not getattr(Config, "NAUKRI_ENABLED", False):
        return
    fresh = getattr(Config, "FRESH_MODE", True)
    ingest(deliver=getattr(Config, "NAUKRI_DELIVER", False), pages=3 if fresh else 8)


if __name__ == "__main__":
    print(ingest(deliver=False, keywords=["software-developer", "data-scientist"], pages=2))
