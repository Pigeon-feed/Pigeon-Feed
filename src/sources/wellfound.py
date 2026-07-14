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
