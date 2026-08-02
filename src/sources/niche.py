"""
Niche India-source ingester — Unstop (public API), Cutshort (Next.js JSON),
Internshala (server-rendered HTML). Fresher/campus-focused sources that complement
the ATS (differentiation) and JobSpy (Indeed/LinkedIn volume) tiers. All HTTP-only
(no proxy, no browser). Every source is India-native, so no India re-filter needed.
Gated by NICHE_ENABLED / NICHE_DELIVER.

Two invariants this module exists to hold:

  1. **Empty is not unreachable.** A listing that returns zero rows is a healthy answer; a
     listing we could not reach is a health failure. Collapsing the two hides an outage behind
     "no new jobs today", so a source that cannot be reached at all raises `SourceUnreachable`
     and the adapter turns that into a real run failure the circuit breaker can see.
  2. **Real date or None, never now().** The delivery freshness gate is
     `published_time >= now - MAX_DELIVER_AGE_HOURS`, and a faked date would push a months-old
     posting as new. Each source's own format is parsed here; anything unparseable stays None
     (stored for the corpus, never delivered).

See docs/niche-adapter.md for the per-source shape and why each choice was made.
"""
import re
import json
import time
import random
import hashlib
from datetime import datetime, timezone

from src.config import Config, logger
from src.pipeline.ghost import parse_relative_date

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
SRC_DOMAIN = {"unstop": "unstop.com", "internshala": "internshala.com", "cutshort": "cutshort.io"}


class SourceUnreachable(RuntimeError):
    """A niche source could not be reached AT ALL (every entry point failed).

    Mirrors `workday.BoardUnreachable`. Raised only when nothing came back; a source that
    answered and happened to have no rows returns an empty list instead.
    """


def _cfg(name, default):
    return getattr(Config, name, default)


def _session():
    from curl_cffi import requests as creq   # lazy: TLS-impersonation client
    return creq.Session(impersonate="chrome124")


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _get(session, url, *, timeout=30, retries=1):
    """GET with one retry. Returns the response, or None when the transport failed.

    `None` means "could not reach", never "was empty" — the callers depend on that distinction
    to tell a dead source from an exhausted listing. A single transient timeout on page 2 used
    to be indistinguishable from end-of-data and silently truncated the whole source.
    """
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=timeout)
        except Exception:
            r = None
        if r is not None and getattr(r, "status_code", 0) == 200:
            return r
        if attempt < retries:
            time.sleep(0.4 + random.random() * 0.6)
    return None


# Unstop stamps `approved_date` as "2026-07-29 00:38:24 GMT+0530" — not ISO, so a bare
# fromisoformat() rejects it and the value would be silently lost.
_GMT_OFFSET_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\s*GMT([+-]\d{2}):?(\d{2})$")


def _pub(v):
    """Parse a source's date into a real UTC datetime, or None. Never guesses now()."""
    if not v:
        return None                        # unknown -> freshness gate stays conservative
    s = str(v).strip()
    m = _GMT_OFFSET_RE.match(s)
    if m:
        try:
            return datetime.fromisoformat(
                f"{m.group(1)}T{m.group(2)}{m.group(3)}:{m.group(4)}").astimezone(timezone.utc)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:      # naive -> assume UTC, not the machine's local zone
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    return parse_relative_date(s)          # "posted 3 days ago" etc.; None if unparseable


# ---------------- Unstop ----------------

_UNSTOP_URL = ("https://unstop.com/api/public/opportunity/search-result"
               "?opportunity={opp}&per_page={per_page}&oppstatus=open&page={page}")


def _unstop_extra(j):
    """Skill/work-function text for RawJob.extra, so the classifier can judge the job on real
    signal instead of the title alone. Unstop has NO server-side tech filter (category=,
    specialization= and course= are all ignored — the row count never changes), so this text is
    the only thing that separates a VLSI internship from a telecalling role."""
    wf = [(w or {}).get("name") or "" for w in (j.get("workfunction") or []) if isinstance(w, dict)]
    sk = [(s or {}).get("skill") or "" for s in (j.get("required_skills") or []) if isinstance(s, dict)]
    return " ".join(x for x in wf + sk if x)[:400]


def _unstop_row(j, opp):
    jd = j.get("jobDetail") or {}
    elig = [(f.get("name") or "").lower() for f in (j.get("filters") or [])
            if isinstance(f, dict) and f.get("type") == "eligible"]
    if opp == "internships" or any("student" in e or "fresher" in e for e in elig):
        exp = "Entry-level"
    elif jd.get("min_experience"):
        exp = f"{jd.get('min_experience')}+ years"
    else:
        exp = None
    loc = "Remote" if jd.get("type") == "wfh" else (
        ", ".join(str(x) for x in (jd.get("locations") or [])) or "India")
    # `approved_date` is when the listing went LIVE. `updated_at` is a last-MODIFIED stamp that
    # any employer edit bumps: measured over 300 rows it ran >24h ahead of approved_date on 28%
    # of them (worst drift 144 days), which would launder a stale posting straight through the
    # 24h freshness gate. Prefer the true go-live date; fall back only when it is absent.
    published = j.get("approved_date") or j.get("updated_at") or j.get("posting_date")
    return {"title": j.get("title", ""),
            "company": (j.get("organisation") or {}).get("name", ""),
            "location": loc,
            "url": j.get("seo_url") or j.get("public_url", ""),
            "exp": exp, "published": published, "extra": _unstop_extra(j), "src": "unstop"}


def fetch_unstop(session, pages=None, per_page=30):
    """Both jobs (~1k) AND internships (~770, all fresher).

    Walks the whole listing. The API is NOT ordered by recency (page 5 held rows four days older
    than page 17) and exposes no sort parameter, so reading only the first few pages leaves a
    newly-posted job invisible forever rather than merely late. `last_page` is authoritative for
    where to stop; `pages` is a safety rail.
    """
    cap = int(pages if pages is not None else _cfg("NICHE_UNSTOP_MAX_PAGES", 40))
    out, reached, truncated = [], False, False
    for opp in ("jobs", "internships"):
        for p in range(1, cap + 1):
            r = _get(session, _UNSTOP_URL.format(opp=opp, per_page=per_page, page=p))
            if r is None:
                if p > 1:      # keep what we have; a later-page failure is not a dead source
                    logger.warning("Niche page fetch failed", extra={
                        "event": "niche_page_failed", "service": "Niche",
                        "source": "unstop", "opportunity": opp, "page": p})
                break
            try:
                d = (r.json() or {}).get("data") or {}
            except Exception:
                break
            reached = True
            rows = d.get("data") or []
            if not rows:
                break
            for j in rows:
                if isinstance(j, dict):
                    out.append(_unstop_row(j, opp))
            last_page = d.get("last_page")
            if last_page and p >= int(last_page):
                break
            if p >= cap and last_page and int(last_page) > cap:
                truncated = True
    if not reached:
        raise SourceUnreachable("unstop")
    if truncated:
        logger.warning("Niche listing truncated by page cap", extra={
            "event": "niche_truncated", "service": "Niche", "source": "unstop",
            "status": "truncated", "cap": cap})
    return out


# ---------------- Cutshort ----------------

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

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_LD_DATE_RE = re.compile(r'"datePosted"\s*:\s*"([^"]+)"')


def _cutshort_jobs(text):
    m = _NEXT_DATA_RE.search(text or "")
    if not m:
        return None
    try:
        return _deep_find_jobs(json.loads(m.group(1)))
    except Exception:
        return None


def _cutshort_detail_date(session, url):
    """Read `datePosted` off a job's own page. It appears in both the JSON-LD JobPosting block
    and the page's __NEXT_DATA__; one regex covers both. Returns None on any failure — a missing
    date must stay missing rather than become a guess."""
    r = _get(session, url, timeout=20, retries=0)
    if r is None:
        return None
    m = _LD_DATE_RE.search(r.text or "")
    return _pub(m.group(1)) if m else None


def fetch_cutshort(session, skills=None, detail_budget=None, detail_offset=None):
    """Listing pass over the skill slugs, then a BOUNDED date-resolution pass.

    The listing payload has no date field of any kind, so listing-only output is 100%
    undeliverable (the freshness gate never matches a null `published_time`). The date exists
    only on each job's own page, so we spend a capped number of detail GETs per run, paced with
    jitter against the single host. The window ROTATES on the clock so successive runs sweep the
    corpus instead of re-dating the same head forever — there is no recency order to exploit.
    """
    budget = int(_cfg("NICHE_CUTSHORT_DETAIL_BUDGET", 80) if detail_budget is None else detail_budget)
    out, seen, reached = [], set(), False
    for sk in (skills if skills is not None else CUTSHORT_SKILLS):
        r = _get(session, f"https://cutshort.io/jobs/{sk}-jobs", timeout=25)
        if r is None:
            continue
        reached = True
        for j in (_cutshort_jobs(r.text) or []):
            if not isinstance(j, dict):
                continue
            url = j.get("publicUrl", "")
            if not url or url in seen:
                continue
            seen.add(url)
            cd = j.get("companyDetails") or {}
            out.append({"title": j.get("headline", ""),
                        "company": cd.get("name") or cd.get("companyName") or "",
                        "location": ", ".join(str(l) for l in (j.get("locations") or [])) or "India",
                        "url": url, "exp": _cutshort_exp(j.get("expRange")),
                        "published": None, "extra": " ".join(j.get("allSkills") or [])[:400],
                        "src": "cutshort"})
    if not reached:
        raise SourceUnreachable("cutshort")

    if out and budget > 0:
        if detail_offset is None:
            detail_offset = (int(time.time()) // 3600) * budget
        dated = 0
        for i in range(min(budget, len(out))):
            job = out[(detail_offset + i) % len(out)]
            if job["published"]:
                continue
            d = _cutshort_detail_date(session, job["url"])
            if d:
                job["published"] = d
                dated += 1
            time.sleep(0.2 + random.random() * 0.4)
        logger.info("Cutshort detail dates resolved", extra={
            "event": "niche_cutshort_dated", "service": "Niche", "source": "cutshort",
            "dated": dated, "attempted": min(budget, len(out)), "total": len(out)})
    return out


# ---------------- Internshala ----------------

# Internshala tech-category slugs (verified) — query these directly so we're not
# fetching 76% non-tech from the generic /jobs/ feed.
INTERNSHALA_CATS = ["software-development-jobs", "computer-science-jobs", "programming-jobs",
    "data-science-jobs", "web-development-jobs", "it-jobs"]

# The /internships/ tree is a SEPARATE corpus from /jobs/ above, and it is where this platform's
# fresh fresher supply actually lives. Sampled the same day, /jobs/ pages ran 10-12% posted
# within 24h; /internships/ ran 52-76%. It also behaves differently: it IS ordered by recency
# (page 1 median age 1 day, page 5 → 6 days, page 10 → 14 days, exhausted by page 20), so unlike
# the jobs tree a SHALLOW walk already sees everything deliverable. Same markup, same selectors,
# so it costs no new parsing — only this list and a page cap.
#
# Every slug below was verified live. Internshala does NOT 404 an unknown slug: it silently
# serves a generic all-categories listing instead. So each candidate was diffed against a
# nonsense-slug control and kept only where the results differed. "testing", "database" and "it"
# read like valid tech slugs and are exactly such fallbacks — they return 50 cards of video
# editing and graphic design. Do not add a slug here without running that check.
INTERNSHALA_INTERNSHIP_CATS = [
    "computer-science-internship", "software-development-internship",
    "web-development-internship", "full-stack-development-internship",
    "mobile-app-development-internship", "android-app-development-internship",
    "ios-app-development-internship", "data-science-internship",
    "data-analytics-internship", "machine-learning-internship",
    "artificial-intelligence-internship", "python-django-internship",
    "java-internship", "javascript-internship", "react-internship", "node-js-internship",
    "php-development-internship", "flutter-internship", "devops-internship",
    "cloud-computing-internship", "cyber-security-internship", "blockchain-internship",
    "game-development-internship", "ui-ux-design-internship",
]

_IS_DATE_RE = re.compile(
    r"(today|just posted|few hours ago|\d+\s*(?:day|week|hour|month)s?\s+ago)", re.I)
_IS_NO_EXP_RE = re.compile(r"\bno experience\b", re.I)


def _txt(node):
    return node.get_text(" ", strip=True) if node else ""


def _internshala_exp(card):
    """The experience chip is the `.row-1-item` carrying the briefcase icon (the siblings are
    location and salary, which have their own icons)."""
    for item in card.select(".row-1-item"):
        if item.select_one("[class*='ic-16-briefcase']"):
            t = _txt(item)
            if not t:
                return None
            # "No experience required" is Internshala's fresher marker; normalize_experience has
            # no pattern for it and would pass the raw sentence through as a display string.
            return "Entry-level" if _IS_NO_EXP_RE.search(t) else t
    return None


def _internshala_card(c, internship=False):
    """One card -> a normalized dict, or None if it has no usable title/URL.

    Every field gets its OWN select_one. A comma-separated selector list returns the first
    element in DOCUMENT ORDER matching ANY branch — not the first branch that matches — so
    `.company-name, .company` resolved to the outer `.company` container and glued the title
    onto the company ("Full Stack DeveloperInfoware"). That corrupts the display name, the
    staffing blocklist, and `dedup_key` (company is part of the key, so cross-source collapse
    never fired).

    `internship` says which TREE the card came from, and it decides two fields the markup does
    not carry. Cards under /internships/ render NO experience chip at all (verified live: the
    briefcase `.row-1-item` is simply absent), so `_internshala_exp` returns None — and a null
    experience is scored NEUTRAL by the bot for every user, which would put an unpaid internship
    in front of an eight-year engineer at the same weight as a fresher. The URL tree is itself
    the experience signal, so use it.
    """
    title = _txt(c.select_one(".job-internship-name"))
    a = c.select_one("a.job-title-href") or c.select_one("a.view_detail_button")
    url = (a.get("href") if a else "") or ""
    if url.startswith("/"):
        url = "https://internshala.com" + url
    if not title or not url:
        return None
    # Read the posted date from the row that CARRIES it, not the whole card: a regex over the
    # full card text can match a date phrase inside the job description ("...launched 2 weeks
    # ago..."). The row also trails badges ("3 weeks agoFresher Job"), hence the leading match.
    m = _IS_DATE_RE.search(_txt(c.select_one(".detail-row-2")))
    skills = " ".join(_txt(x) for x in c.select(".job_skills .job_skill, .job_skills span"))
    return {"title": title,
            "company": _txt(c.select_one(".company-name")),
            "location": _txt(c.select_one(".row-1-item.locations")) or "India",
            "url": url,
            "exp": "Entry-level" if internship else _internshala_exp(c),
            "job_type": "Internship" if internship else None,
            "published": m.group(0) if m else None,
            "extra": skills[:400], "src": "internshala"}


def _internshala_walk(session, soup, tree, cats, cap, internship):
    """Depth-walk one Internshala tree (`jobs` or `internships`) across its category slugs.

    Returns (rows, reached, truncated). Both trees share this markup exactly, so the only
    per-tree differences are the URL segment and what `_internshala_card` infers from it.
    """
    out, reached, truncated = [], False, False
    for cat in cats:
        for p in range(1, cap + 1):
            url = (f"https://internshala.com/{tree}/{cat}/" if p == 1
                   else f"https://internshala.com/{tree}/{cat}/page-{p}/")
            r = _get(session, url)
            if r is None:
                if p > 1:
                    logger.warning("Niche page fetch failed", extra={
                        "event": "niche_page_failed", "service": "Niche",
                        "source": "internshala", "tree": tree, "category": cat, "page": p})
                break
            reached = True
            try:
                cards = soup(r.text, "html.parser").select(".individual_internship")
            except Exception:
                break
            if not cards:
                break
            for c in cards:
                row = _internshala_card(c, internship=internship)
                if row:
                    out.append(row)
            if len(cards) < 40:      # short slate -> last page for this category
                break
            if p >= cap:
                truncated = True
    return out, reached, truncated


def fetch_internshala(session, pages_per_cat=None, internship_pages_per_cat=None):
    """Walk BOTH Internshala trees: /jobs/ (deep) and /internships/ (shallow).

    They need opposite strategies, which is why the caps are separate. The jobs listing is not
    recency-ordered and accepts no sort parameter (`sort`, `sort_by` and `filter` are all
    ignored), so depth is the only way to reach a new posting there — fresh rows sit as readily
    on page 80 as on page 1. The internships listing IS recency-ordered, so its first few pages
    hold everything the 24h delivery gate can use and walking deeper only buys stale corpus.
    A page holding fewer than a full slate is the last one, in either tree.

    A cap of 0 skips that tree entirely — the supported way to run one tree without the other,
    whether from a test or from a NICHE_INTERNSHALA_*_MAX_PAGES=0 env var.
    """
    from bs4 import BeautifulSoup
    cap = int(pages_per_cat if pages_per_cat is not None
              else _cfg("NICHE_INTERNSHALA_MAX_PAGES", 100))
    icap = int(internship_pages_per_cat if internship_pages_per_cat is not None
               else _cfg("NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES", 6))

    jobs, j_reached, j_trunc = _internshala_walk(
        session, BeautifulSoup, "jobs", INTERNSHALA_CATS, cap, False)
    interns, i_reached, i_trunc = _internshala_walk(
        session, BeautifulSoup, "internships", INTERNSHALA_INTERNSHIP_CATS, icap, True)
    out = jobs + interns

    # Unreachable means NEITHER tree answered. One tree failing while the other works is a
    # partial outage, not a dead source, and must not throw away the half that succeeded.
    if not (j_reached or i_reached):
        raise SourceUnreachable("internshala")
    logger.info("Internshala trees walked", extra={
        "event": "niche_internshala_trees", "service": "Niche", "source": "internshala",
        "jobs_rows": len(jobs), "internship_rows": len(interns),
        "jobs_reached": j_reached, "internships_reached": i_reached})
    for tree, trunc, c in (("jobs", j_trunc, cap), ("internships", i_trunc, icap)):
        if trunc:
            # INFO, not WARNING: `it-jobs` runs past 120 pages and the cap is deliberately set to
            # the fresh-bearing depth, so this fires on every healthy run. Kept as a queryable
            # event (status=truncated) rather than an alert everyone learns to ignore.
            logger.info("Niche listing stopped at the page cap", extra={
                "event": "niche_truncated", "service": "Niche", "source": "internshala",
                "tree": tree, "status": "truncated", "cap": c})
    return out


FETCHERS = {"unstop": fetch_unstop, "cutshort": fetch_cutshort, "internshala": fetch_internshala}
