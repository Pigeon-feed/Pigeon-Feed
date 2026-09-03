"""Candidate-slug prober -> Mongo board catalog.

WHY THIS EXISTS
Common Crawl can only report boards it happened to crawl. Two large classes are invisible to it:
  * Lever  -- `jobs.lever.co/robots.txt` has `User-agent: CCBot / Disallow: /`, so CC holds ZERO
    Lever URLs and always will.
  * Embedded boards -- Stripe's Greenhouse board is iframed on stripe.com, so there is no
    crawlable `boards.greenhouse.io/stripe` page. But `boards-api.greenhouse.io/v1/boards/stripe`
    serves it fine: the embed token and the standalone slug are the SAME string.
So we invert the problem: generate candidate slugs, then ask each ATS directly.

SCOPE -- exactly the platforms with working adapters. Nothing else is probed; adding a
platform here without a fetcher in src/sources/ats.py would fill the catalog with boards the
feed cannot read.
    gh greenhouse | lv lever | as ashby | sr smartrecruiters | wk workable | bz breezy
    ke keka | zr zoho | gt greythr | zp zappyhire | ic icims | tk trakstar | sf successfactors
    hb hirebridge | tl taleo | wd workday
ORACLE (Oracle Recruiting Cloud) is deliberately absent: its identity is a (host, siteNumber)
pair rather than a slug, so it does not fit this tool's slug-probe shape. Use
`src.sources.oracle.probe()`, which fails closed the same way every predicate here does.
SUCCESSFACTORS is a special case in the other direction -- its "slug" IS the career-site host,
because SF sites live on the customer's own domain.

VALIDATION IS THE WHOLE BALLGAME
A status-code-only validator poisons the catalog. Measured 2026-07-28:
  * SmartRecruiters answers 200 with {"totalFound":0} for a company that does not exist.
  * Keka serves a 200 careers shell for ANY subdomain; only the portal GUID proves a tenant.
  * Zoho needs exact query params or a REAL board 400s (false negative).
Every predicate below was pinned against known-real AND known-fake slugs before shipping; the
results are in .plan/LOG.md. A phantom board is worse than a missing one -- it burns a poll slot
forever and never returns a job -- so every predicate fails CLOSED: anything ambiguous, any
transport error, any non-conforming body is NOT a board.

USAGE (dry-run is the default; nothing is written without --execute)
  # cheapest first pass: probe slugs we already know against the platforms they're NOT known on
  python tools/ats_prober.py --from-catalog --platform lv,bz,ke,zr,gt,zp --target prod
  # from a candidate file (one slug or domain per line; domains are normalised)
  python tools/ats_prober.py --candidates domains.txt --platform all --target prod --execute

Resumable: every (platform, slug) verdict is checkpointed to SQLite, so a killed run resumes
without re-probing. Safe to stop and restart at any point.
"""
import argparse
import asyncio
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

# The `tl` predicate reuses the fetcher's own career-section resolver, so the repo root has to
# be importable. Every other predicate here is self-contained HTTP.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

KEKA_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
UA = "Mozilla/5.0 (compatible; pigeon-discovery/1.0; +job-board-catalog)"

# board_url templates match tools/cc_duckdb_import.py so _id/board_url stay consistent
BOARD_URL = {
    "gh": "https://boards.greenhouse.io/{slug}",
    "lv": "https://jobs.lever.co/{slug}",
    "as": "https://jobs.ashbyhq.com/{slug}",
    "sr": "https://careers.smartrecruiters.com/{slug}",
    "wk": "https://apply.workable.com/{slug}",
    "bz": "https://{slug}.breezy.hr",
    "ke": "https://{slug}.keka.com/careers/",
    "zr": "https://{slug}.zohorecruit.com/jobs/Careers",
    "gt": "https://{slug}.greythr.com/hire/jobs",
    "zp": "https://recruitcareers.zappyhire.com/{slug}",
    "ic": "https://{slug}.icims.com/jobs/search",
    "tk": "https://{slug}.hire.trakstar.com",
    # SuccessFactors career sites live on the CUSTOMER's own domain, so the "slug" IS the host
    # and there is nothing to interpolate it into.
    "sf": "https://{slug}",
    # HireBridge boards are addressed by a NUMERIC company id, not a name-derived slug.
    "hb": "https://recruit.hirebridge.com/v3/jobs/list.aspx?cid={slug}",
    # Taleo Enterprise: the slug is the ZONE; the career-section number and portal code are
    # derived from it at fetch time (see src/sources/ats.py::_tl_resolve).
    "tl": "https://{slug}.taleo.net/careersection/",
}
ATS_CODES = list(BOARD_URL) + ["wd"]


def _load_repo_env():
    """Best-effort load of feed/.env so tools work without manual exports."""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(env_path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
        return
    except Exception:
        pass

    for raw_line in open(env_path, encoding="utf-8").read().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


# Workday identity is (host, tenant, site), not a slug. A fake tenant answers 422 and a real
# tenant with a wrong site answers 404 -- so one probe rules out a tenant entirely (cheap),
# and only surviving tenants pay for the site sweep.
WD_NUMBERS = ["wd1", "wd3", "wd5", "wd2", "wd103", "wd101"]
WD_SITES = ["External", "Careers", "External_Careers", "careers", "external",
            "ExternalCareers", "Professional", "Search", "jobs", "External_Career_Site"]


# --------------------------- per-platform predicates ---------------------------
# Each returns True ONLY on positive proof of a live board. Fail closed everywhere else.

async def _text(sess, url, method="GET", json_body=None, timeout=25):
    """Returns (status, text). status 0 = transport failure. 429 is surfaced so the caller backs off."""
    try:
        async with sess.request(method, url, json=json_body,
                                timeout=__import__("aiohttp").ClientTimeout(total=timeout)) as r:
            return r.status, await r.text(errors="replace")
    except Exception:
        return 0, ""


async def _cffi_text(url, timeout=25, profile="chrome124"):
    """(status, text) through a Chrome-impersonating client, off the event loop.

    Two platforms need this, and they need DIFFERENT profiles: iCIMS blocks on the TLS/HTTP2
    fingerprint and is cleared by `chrome124`, while HireBridge refuses precisely `chrome124`
    and answers every other profile. curl_cffi is sync, hence the thread.
    """
    def _go():
        try:
            from curl_cffi import requests as creq
        except ImportError:
            # Do NOT let this look like "no board found". Without the shout, a missing wheel
            # reports a clean `ic: 0 hits` run and the platform is quietly never seeded.
            print("[prober] FATAL: curl_cffi is not installed — iCIMS cannot be probed. "
                  "Run `uv sync --frozen` and retry.", file=sys.stderr)
            raise SystemExit(2)
        try:
            r = creq.Session(impersonate=profile).get(url, timeout=timeout)
            return r.status_code, r.text
        except Exception:
            return 0, ""
    return await asyncio.to_thread(_go)


async def check(sess, code, slug):
    if code == "gh":
        s, _ = await _text(sess, f"https://boards-api.greenhouse.io/v1/boards/{slug}")
        return s == 200, s
    if code == "lv":
        s, _ = await _text(sess, f"https://api.lever.co/v0/postings/{slug}?mode=json&limit=1")
        return s == 200, s
    if code == "as":
        s, _ = await _text(sess, f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        return s == 200, s
    if code == "wk":
        # STATUS IS NOT ENOUGH -- same trap as SmartRecruiters, found the hard way.
        # Measured 2026-07-31: a status-only check returned 200 for 649 of 1,800 arbitrary slugs
        # (36%), including `0101`, `01net`, `02`, `06yahoo`, `037hddmovie` -- Tranco domains, not
        # companies. My original validation used only three long obviously-fake slugs, which DID
        # 404; short plausible strings do not. Require a JSON object that actually describes an
        # account, and reject the HTML error/challenge page a throttled edge serves with a 200.
        s, t = await _text(sess, f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
        if s != 200:
            return False, s
        try:
            import json as _j
            d = _j.loads(t)
        except Exception:
            return False, s                      # HTML (error/challenge page) -> not a board
        if not isinstance(d, dict):
            return False, s
        # Requiring name + a jobs ARRAY is still not enough. Workable is full of abandoned trial
        # accounts on short slugs, and they answer 200 with a perfectly well-formed body:
        #     /accounts/0101 -> {"name": "porcupine colors", "description": ..., "jobs": []}
        #     /accounts/02   -> {"name": "Aventurine",      "description": ..., "jobs": []}
        # (those auto-generated names are Workable's placeholders for unused signups). A truly
        # unknown slug DOES 404, so the account exists -- it just has nothing to offer.
        # The only field that separates a hiring board from a dead trial is a NON-EMPTY jobs
        # array. Same rule, and the same deliberate trade-off, as SmartRecruiters' totalFound>0:
        # a real board with no current openings is rejected, because we cannot prove it is one.
        jobs = d.get("jobs")
        has_name = bool((d.get("name") or d.get("title") or "").strip())
        return (has_name and isinstance(jobs, list) and len(jobs) > 0), s
    if code == "sr":
        # 200 even for a non-existent company -> the BODY decides. totalFound==0 is rejected,
        # which also (deliberately) drops real boards with zero open roles: a board we cannot
        # prove is a board we do not insert.
        s, t = await _text(sess, f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1")
        if s != 200:
            return False, s
        try:
            import json as _j
            return _j.loads(t).get("totalFound", 0) > 0, s
        except Exception:
            return False, s
    if code == "bz":
        s, t = await _text(sess, f"https://{slug}.breezy.hr/json")
        return s == 200 and t.lstrip().startswith("["), s
    if code == "ke":
        # ANY subdomain returns a 200 shell; only the portal GUID proves a real tenant.
        s, t = await _text(sess, f"https://{slug}.keka.com/careers/")
        return s == 200 and bool(KEKA_GUID.search(t)), s
    if code == "zr":
        s, t = await _text(
            sess, f"https://{slug}.zohorecruit.com/recruit/v2/public/Job_Openings"
                  f"?pagename=Careers&source=CareerSite&extra_fields=%5B%22Date_Opened%22%5D")
        return s == 200 and '"data"' in t, s          # fake tenants answer 403 ORG_NOT_FOUND
    if code == "gt":
        # greytHR is slow and flaky: fake -> 503 upstream error, real-but-down -> 500.
        # Both are rejected (false negatives are safe; phantom boards are not).
        s, t = await _text(sess, f"https://{slug}.greythr.com/hire/api/career/published_jobs/",
                           method="POST", json_body={}, timeout=35)
        return s == 200 and '"data"' in t, s
    if code == "zp":
        s, _ = await _text(sess, f"https://{slug}.zappyhire-multitenant-be-prod.zappyhire.com"
                                 f"/api/jobs/jobsearch/?page=1&page_size=1")
        return s == 200, s
    if code == "ic":
        # iCIMS REFUSES aiohttp/urllib outright -- 405 "Human Verification" on every header
        # combination tried, including the exact UA curl_cffi gets a 200 with -- so this one
        # predicate goes through the impersonating client. A dead tenant answers 404
        # ("gone: careers-x.icims.com"), so the status alone is nearly enough; the card marker
        # is required anyway, because a tenant that answers but renders no job table is not a
        # board we can read.
        s, t = await _cffi_text(f"https://{slug}.icims.com/jobs/search?ss=1&in_iframe=1")
        return s == 200 and "iCIMS_JobCardItem" in t, s
    if code == "tk":
        # `{slug}.recruiterbox.com` 301s here. A non-tenant 404s, but a CANCELLED tenant
        # answers 200 with the Recruiterbox marketing shell (it links `recruiterbox.com/
        # inactive-ats`), so status is not enough. Requiring a rendered opening also rejects a
        # live tenant that happens to have zero openings today -- the same deliberate trade-off
        # as `wk` and `sr` above: a board we cannot prove is a board we do not insert.
        s, t = await _text(sess, f"https://{slug}.hire.trakstar.com/")
        return s == 200 and "js-careers-page-job-list-item" in t, s
    if code == "hb":
        # curl_cffi, and NOT the chrome124 iCIMS needs -- that is the one profile HireBridge
        # refuses (a "Blocked" page). An unknown cid answers 200 with a "Hirebridge ATS Error"
        # page, so status alone would insert a phantom board; the job-detail link is the proof.
        s, t = await _cffi_text(f"https://recruit.hirebridge.com/v3/jobs/list.aspx?cid={slug}",
                                profile="chrome120")
        if s != 200 or re.search(r"(?i)hirebridge\s+ats\s+error", t[:4000]):
            return False, s
        return "JobDetails.aspx" in t, s
    if code == "tl":
        # A zone publishes several career sections, of which usually one is real -- the rest
        # answer 200 with a ~1.5KB empty shell. Proof of a board is a section that yields the
        # `portal` code the jobs API requires; status alone would insert every dead zone.
        def _go():
            from src.sources.ats import _tl_resolve
            try:
                cs, portal, _name = _tl_resolve(slug)
                return bool(portal)
            except Exception:
                return False
        ok = await asyncio.to_thread(_go)
        return ok, 200 if ok else 0
    if code == "sf":
        # `slug` is the full career-site host. The tile fragment is the platform's own markup
        # (`job-tile job-id-<n>`), NOT the tenant's theme, so it is the one thing every CSB
        # site emits identically.
        s, t = await _text(sess, f"https://{slug}/tile-search-results/?q=&startrow=0")
        return s == 200 and "job-tile job-id-" in t, s
    raise ValueError(code)


async def check_workday(sess, tenant):
    """Returns (boards, status) where boards is a list of (host, tenant, site).

    The STATUS matters as much as the boards, and getting it wrong broke a whole run:
    an empty list is ambiguous on its own -- it can mean "this company has no Workday tenant"
    (a real negative, worth recording) or "we could not reach Workday at all" (no verdict).
    Collapsing both to 0 made every non-tenant look like a throttle, so a 2026-08-01 run over
    35,459 candidates aborted instantly with "100% of the last 200 got no answer" when in fact
    Workday was answering perfectly -- with 422, which is exactly the definitive "no such tenant".

      200 -> board(s) found
      422 -> at least one cluster positively denied the tenant  => a REAL negative
        0 -> nothing answered anywhere                          => no verdict, retry later

    Probe order is a cost optimisation: one (cluster, site) pair rules a tenant out, so a dead
    candidate costs len(WD_NUMBERS) requests instead of len(WD_NUMBERS) * len(WD_SITES).
    """
    found, saw_denial = [], False
    for wd in WD_NUMBERS:
        host = f"{tenant}.{wd}.myworkdayjobs.com"
        s, _ = await _text(sess, f"https://{host}/wday/cxs/{tenant}/{WD_SITES[0]}/jobs",
                           method="POST", json_body={"limit": 1, "offset": 0, "searchText": ""})
        if s == 422:
            saw_denial = True              # Workday answered: no such tenant on this cluster
            continue
        if s == 0 or s == 429:
            continue                       # unreachable -- tells us nothing about this cluster
        if s == 200:
            found.append((host, tenant, WD_SITES[0]))
        if s in (200, 404):                # tenant EXISTS here -> the site sweep is worth paying for
            for site in WD_SITES[1:]:
                s2, _ = await _text(sess, f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                                    method="POST",
                                    json_body={"limit": 1, "offset": 0, "searchText": ""})
                if s2 == 200:
                    found.append((host, tenant, site))
            break                          # a tenant lives on exactly one cluster
    if found:
        return found, 200
    return [], (422 if saw_denial else 0)


# --------------------------- candidates ---------------------------
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
_STOP = {"www", "jobs", "careers", "career", "job", "apply", "hire", "hiring", "work",
         "about", "home", "index", "app", "api", "mail", "blog", "shop", "store", "help",
         "support", "docs", "portal", "login", "team", "people", "talent"}
_PUBLIC_SUFFIX_HINT = ("co.uk", "com.au", "co.in", "co.jp", "com.br", "co.za", "com.sg")


def slug_variants(raw):
    """domain or name -> plausible ATS slugs. Conservative on purpose: every extra variant
    multiplies request volume across every probed platform."""
    s = (raw or "").strip().lower()
    if not s:
        return []
    s = re.sub(r"^https?://", "", s).split("/")[0].split("?")[0]
    s = re.sub(r"^www\.", "", s)
    if "." in s:                                     # looks like a domain -> take the label
        parts = s.split(".")
        if len(parts) > 2 and ".".join(parts[-2:]) in _PUBLIC_SUFFIX_HINT:
            base = parts[-3]
        else:
            base = parts[0] if len(parts) == 2 else parts[-2]
    else:
        base = s
    base = re.sub(r"[^a-z0-9-]+", "-", base).strip("-")
    if not base or base in _STOP or len(base) < 2:
        return []
    out = [base]
    if "-" in base:
        out.append(base.replace("-", ""))
    return [v for v in dict.fromkeys(out) if _SLUG_RE.match(v)]


def catalog_candidates(db, platforms):
    """Cross-platform transfer: a company on Greenhouse is a strong candidate on Lever/Breezy/etc.
    Costs nothing to generate and directly targets our weakest platforms.

    NOTE the `p not in on` filter -- this deliberately returns slugs NOT already known on platform
    p. It is a DISCOVERY source. For re-checking boards we already hold, use recheck_candidates().
    """
    known = {}
    for d in db.ats_boards.find({}, {"ats": 1, "slug": 1}):
        known.setdefault(d.get("slug"), set()).add(d.get("ats"))
    return {p: sorted(s for s, on in known.items() if s and p not in on) for p in platforms}


def recheck_candidates(db, platforms):
    """The EXISTING boards for each platform -- catalog hygiene, not discovery.

    Why this is needed: Common Crawl and Wayback record that a board EXISTED when it was crawled.
    Only a probe shows it exists NOW. A 2026-08-01 spot-audit found the two platforms whose boards
    were never probe-validated audit far worse than the rest:
        prober-validated platforms   87-100% still live
        wk (100% commoncrawl)        53%
        gt (100% commoncrawl)        67%
    Those aren't phantoms -- they're real companies (betfair, ryanair, neural-magic) that closed
    their boards since. Each dead row still costs a poll slot forever, so re-checking and retiring
    them is pure win.
    """
    return {p: sorted(d["slug"] for d in db.ats_boards.find({"ats": p}, {"slug": 1}) if d.get("slug"))
            for p in platforms}


# --------------------------- checkpoint ---------------------------
class Checkpoint:
    def __init__(self, path):
        self.cx = sqlite3.connect(path)
        self.cx.execute("CREATE TABLE IF NOT EXISTS probed "
                        "(platform TEXT, slug TEXT, ok INT, status INT, ts INT, "
                        "PRIMARY KEY (platform, slug))")
        self.cx.commit()

    def done(self, platform):
        return {r[0] for r in self.cx.execute("SELECT slug FROM probed WHERE platform=?", (platform,))}

    def record(self, rows):
        self.cx.executemany("INSERT OR REPLACE INTO probed VALUES (?,?,?,?,?)", rows)
        self.cx.commit()

    def hits(self, platform):
        return [r[0] for r in self.cx.execute(
            "SELECT slug FROM probed WHERE platform=? AND ok=1", (platform,))]


# --------------------------- runner ---------------------------
async def probe_platform(code, slugs, ckpt, concurrency, delay, log_every=500):
    import aiohttp
    from collections import deque
    sem = asyncio.Semaphore(concurrency)
    hits, batch, done, t0 = [], [], 0, time.time()
    throttled = {"n": 0, "streak": 0, "aborted": False}
    # Windowed breaker, not a streak. Workable INTERLEAVES successes with 429s, so a
    # consecutive-only counter kept resetting and never fired -- the 2026-08-01 run had to be
    # killed by hand after 862 throttles. A rolling failure RATE catches that; a streak cannot.
    recent = deque(maxlen=200)
    ABORT_RATE, ABORT_MIN = 0.6, 200

    conn = aiohttp.TCPConnector(limit=concurrency, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=conn, headers={"User-Agent": UA}) as sess:
        async def one(slug):
            nonlocal done
            # Backoff must happen OUTSIDE the semaphore. Sleeping while holding a slot means N
            # concurrent workers each burn a 60 s nap on one slot, so throughput collapses to
            # concurrency/60 req/s (~0.2) and the run looks frozen -- no log line for 40 min,
            # because the counter only prints every 500 probes.
            if throttled["streak"]:
                await asyncio.sleep(min(30, 2 ** min(throttled["streak"], 5)))
            async with sem:
                if throttled["aborted"]:
                    return
                if len(recent) >= ABORT_MIN and sum(recent) / len(recent) >= ABORT_RATE:
                    if not throttled["aborted"]:
                        throttled["aborted"] = True
                        pct = 100 * sum(recent) / len(recent)
                        print(f"  [{code}] ABORTED -- {pct:.0f}% of the last {len(recent)} requests "
                              f"got no answer (429 / connection failure). The host has cut us off. "
                              f"Nothing was recorded for those slugs, so a rerun resumes cleanly. "
                              f"Wait a few hours before retrying {code}.", flush=True)
                    return
                if delay:
                    await asyncio.sleep(delay)
                if code == "wd":
                    boards, status = await check_workday(sess, slug)
                    ok = bool(boards)
                    if boards:
                        hits.extend(boards)
                else:
                    ok, status = await check(sess, code, slug)
                    if ok:
                        hits.append(slug)
                # NO-VERDICT STATUSES. Neither of these says anything about the board:
                #   429 -> the host is throttling us
                #   0   -> the request never got an answer (connection refused/reset/timeout)
                # Recording either as ok=0 checkpoints a LIVE board as dead forever, because
                # reruns skip already-probed slugs. Both have now bitten us for real:
                #   2026-07-31  Workable   ->    905 false negatives from 429s
                #   2026-08-01  Greenhouse -> 152,219 false negatives from status 0, and because
                #               a refused connection returns instantly the run "sped up" to
                #               500 req/s and reported 0 hits, which looks like a clean result.
                # Leave the slug unrecorded so the next run retries it.
                if status in (429, 0):
                    throttled["n"] += 1
                    throttled["streak"] += 1
                    recent.append(1)
                    done += 1
                    return              # backoff happens OUTSIDE the semaphore -- see below
                throttled["streak"] = 0
                recent.append(0)
                batch.append((code, slug, 1 if ok else 0, status or 0, int(time.time())))
                done += 1
                if len(batch) >= 200:
                    ckpt.record(batch[:])
                    batch.clear()
                if done % log_every == 0:
                    rate = done / max(1e-6, time.time() - t0)
                    print(f"  [{code}] {done}/{len(slugs)}  hits={len(hits)}  "
                          f"{rate:.1f} req/s  429s={throttled['n']}", flush=True)

        await asyncio.gather(*(one(s) for s in slugs))
    if batch:
        ckpt.record(batch)
    return hits


def upsert(db, code, items, source="prober"):
    from pymongo import UpdateOne
    now = datetime.now(timezone.utc)
    if code == "wd":
        ops = [UpdateOne({"_id": f"{t}/{site}"},
                         {"$set": {"host": h, "tenant": t, "site": site,
                                   "company_name": str(t).title(), "source": source,
                                   "updated_at": now},
                          "$setOnInsert": {"has_india": False, "is_active": True,
                                           "added_at": now, "total_count": 0, "india_count": 0}},
                         upsert=True) for (h, t, site) in items]
        coll, meta = "workday_boards", "workday_boards_version"
    else:
        ops = [UpdateOne({"_id": f"{code}:{s}"},
                         {"$set": {"ats": code, "slug": s,
                                   "board_url": BOARD_URL[code].format(slug=s),
                                   "source": source, "updated_at": now},
                          "$setOnInsert": {"has_india": False, "is_active": True,
                                           "added_at": now, "total_count": 0, "india_count": 0}},
                         upsert=True) for s in items]
        coll, meta = "ats_boards", "ats_boards_version"
    if not ops:
        return {"upserted_new": 0, "matched_existing": 0, "total": 0}
    res = db[coll].bulk_write(ops, ordered=False)
    db["registry_meta"].update_one({"_id": meta},
        {"$set": {"version": int(time.time()), "updated_at": now}}, upsert=True)
    return {"upserted_new": res.upserted_count, "matched_existing": res.matched_count,
            "total": len(ops)}


def main():
    _load_repo_env()
    ap = argparse.ArgumentParser(description="Probe candidate slugs against the 11 supported ATS")
    ap.add_argument("--platform", default="all",
                    help=f"comma-separated codes or 'all' ({','.join(ATS_CODES)})")
    ap.add_argument("--candidates", help="file with one slug/domain per line")
    ap.add_argument("--from-catalog", action="store_true",
                    help="DISCOVERY: probe known slugs on platforms they are NOT yet on")
    ap.add_argument("--recheck", action="store_true",
                    help="HYGIENE: re-probe the boards we ALREADY hold for these platforms and "
                         "report (or with --retire, deactivate) the dead ones")
    ap.add_argument("--retire", action="store_true",
                    help="with --recheck --execute: set is_active=0 on boards that failed")
    ap.add_argument("--limit", type=int, default=0, help="cap candidates per platform")
    ap.add_argument("--concurrency", type=int, default=12)
    ap.add_argument("--delay", type=float, default=0.0, help="per-request delay (politeness)")
    ap.add_argument("--checkpoint", default="data/prober.db")
    ap.add_argument("--target", choices=["dev", "prod"])
    ap.add_argument("--mongo-uri")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    codes = ATS_CODES if args.platform == "all" else [c.strip() for c in args.platform.split(",")]
    bad = [c for c in codes if c not in ATS_CODES]
    if bad:
        sys.exit(f"ERROR: unsupported platform(s) {bad}. Supported: {','.join(ATS_CODES)}")

    uri = args.mongo_uri
    if (args.execute or args.from_catalog or args.recheck) and not uri:
        if not args.target:
            sys.exit("ERROR: --target dev|prod required (or an explicit --mongo-uri).")
        uri = os.getenv("MONGO_URI_DEV") if args.target == "dev" else os.getenv("MONGO_URI")
        if not uri:
            sys.exit(f"ERROR: env var for --target {args.target} not set.")
        print(f"[prober] target = {args.target.upper()}")

    db = None
    if uri:
        from pymongo import MongoClient
        db = MongoClient(uri)[args.db_name]

    pools = {}
    if args.from_catalog:
        pools = catalog_candidates(db, codes)
    if args.recheck:
        pools = {c: sorted(set(pools.get(c, [])) | set(v))
                 for c, v in recheck_candidates(db, codes).items()}
    if args.candidates:
        # Two accepted shapes:
        #   *.json  -> {"lv": ["slug", ...], ...} as emitted by tools/wayback_import.py --out.
        #              Candidates stay SCOPED to their platform (a Keka tenant is not a Lever
        #              candidate), which is both correct and far cheaper than cross-probing.
        #   *.txt   -> one slug/domain per line, applied to every requested platform.
        text = open(args.candidates, encoding="utf-8").read().strip()
        as_json = None
        if args.candidates.lower().endswith(".json") or text.startswith("{"):
            try:
                loaded = __import__("json").loads(text)
                if isinstance(loaded, dict):
                    as_json = loaded
            except Exception:
                as_json = None
        if as_json is not None:
            unknown = [k for k in as_json if k not in ATS_CODES]
            if unknown:
                print(f"[prober] ignoring unknown platform keys in json: {unknown}")
            for c in codes:
                got = [s for s in (as_json.get(c) or []) if _SLUG_RE.match(str(s))]
                pools[c] = sorted(set(pools.get(c, [])) | set(got))
                print(f"[prober] {c}: {len(as_json.get(c) or [])} in json -> {len(got)} usable")
        else:
            raw = [l.strip() for l in text.splitlines() if l.strip()]
            variants = sorted({v for r in raw for v in slug_variants(r)})
            print(f"[prober] {len(raw)} input lines -> {len(variants)} candidate slugs")
            for c in codes:
                pools[c] = sorted(set(pools.get(c, [])) | set(variants))
    if not pools:
        sys.exit("ERROR: pass --recheck, --from-catalog and/or --candidates.")

    os.makedirs(os.path.dirname(args.checkpoint) or ".", exist_ok=True)
    ckpt = Checkpoint(args.checkpoint)

    for code in codes:
        pool = pools.get(code, [])
        already = ckpt.done(code)
        todo = [s for s in pool if s not in already]
        if args.limit:
            todo = todo[: args.limit]
        print(f"\n[{code}] pool={len(pool)} already-probed={len(already)} to-probe={len(todo)}")
        if todo:
            hits = asyncio.run(probe_platform(code, todo, ckpt, args.concurrency, args.delay))
        else:
            hits = []
        confirmed = ckpt.hits(code) if code != "wd" else hits
        print(f"[{code}] new hits this run: {len(hits)} | confirmed total: {len(confirmed)}")

        if args.recheck and code != "wd":
            # Hygiene report. `dead` = boards we hold that answered a definite NO. Slugs that got
            # no answer at all (429 / connection failure) were never recorded, so they simply do
            # not appear here -- a throttled run under-reports deaths, it never invents them.
            held = set(pools.get(code, []))
            verdicts = {s: ok for s, ok in ckpt.cx.execute(
                "SELECT slug, ok FROM probed WHERE platform=?", (code,))}
            dead = sorted(s for s in held if verdicts.get(s) == 0)
            unknown = sorted(s for s in held if s not in verdicts)
            alive = len(held) - len(dead) - len(unknown)
            print(f"[{code}] RECHECK: held={len(held):,} alive={alive:,} dead={len(dead):,} "
                  f"no-answer={len(unknown):,}")
            if dead[:8]:
                print(f"[{code}]   dead sample: {', '.join(dead[:8])}")
            if args.retire and args.execute and db is not None and dead:
                res = db.ats_boards.update_many(
                    {"_id": {"$in": [f"{code}:{s}" for s in dead]}},
                    {"$set": {"is_active": False,
                              "retired_at": datetime.now(timezone.utc),
                              "retired_reason": "recheck: board no longer served"}})
                print(f"[{code}]   retired (is_active=0): {res.modified_count:,}")
            elif dead:
                print(f"[{code}]   (pass --retire --execute to deactivate these)")
            continue        # a recheck must never re-upsert; it only prunes

        if args.execute and db is not None and confirmed:
            print(f"[{code}] upsert:", upsert(db, code, confirmed))
        elif not args.execute:
            for h in hits[:10]:
                print("   ", h)

    print("\nDone." if args.execute else "\n(dry-run: nothing written -- pass --execute)")


if __name__ == "__main__":
    main()
