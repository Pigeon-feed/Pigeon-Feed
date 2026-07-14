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
    (e.g. `xvfb-run -a python -m src.sources.naukri`)."""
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
