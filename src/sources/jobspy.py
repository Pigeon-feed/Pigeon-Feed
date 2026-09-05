"""JobSpy source — Indeed / LinkedIn / Naukri, one (term x location x site) at a time.

This is the highest-value tier: LinkedIn and Naukri are the #1 job platforms in India and
roughly 70-80% of companies post there, so coverage here matters more than anywhere else. See
docs/jobspy-adapter-design.md for the measurements behind every decision below.

Three things this module exists to hold:

  1. **Empty is not blocked, and empty is not unreachable.** Measured 2026-08-04: when Naukri
     blocks us it answers `406 recaptcha required` and python-jobspy returns an EMPTY DataFrame
     and raises nothing. From the caller's side that is identical to "no new jobs today". Measured
     again 2026-08-05 with a dead proxy: same empty DataFrame, no exception -- and that time jobspy
     logged nothing at all on its own logger. Three states that look alike and need opposite
     responses (wait / change IP / fix the phone).

     `_capture_site_errors` is what tells them apart. It listens on jobspy's per-site logger --
     named `JobSpy:<Site>` with `propagate = False`, and the colon is not a hierarchy separator,
     so only a handler on that exact name sees it -- AND on `urllib3.connectionpool`, because
     jobspy cannot be relied on to report a transport failure at all.

     Records are attributed to a query by the search term in the URL, never by thread id:
     `scrape_jobs` runs each site in its own ThreadPoolExecutor, so its records never carry the
     calling thread's id.
  2. **We choose the proxy, not jobspy.** Its `RotatingProxySession` builds `cycle([...])` over
     the proxy list, so passing both would put the second phone (a friend's) on half the traffic.
     We pass exactly one URL per call and let proxy_pool decide which.
  3. **Fetching sits behind a seam.** `fetch_target` returns `(rows, meta)` and nothing above it
     knows python-jobspy exists. If the library becomes the limit on LinkedIn or Naukri -- the
     two boards most likely to fight us -- a direct client for that one site drops in here
     without touching the queue, the proxy pool, the health model or the alerting.
"""
import hashlib
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from src.config import Config, logger
from src.pipeline import precision
from src.pipeline.experience import extract_experience_from_jd
from src.sources import indeed_raw

SITE_SOURCE = {"indeed": "indeed.com", "naukri": "naukri.com", "linkedin": "linkedin.com",
               "glassdoor": "glassdoor.com", "google": "google.com"}

# jobspy names its per-site loggers with the site capitalised this way.
_SITE_LOGGER = {"indeed": "JobSpy:Indeed", "linkedin": "JobSpy:LinkedIn",
                "naukri": "JobSpy:Naukri", "glassdoor": "JobSpy:Glassdoor",
                "google": "JobSpy:Google"}

# Indeed answers a plain IP happily, so spending phone capacity on it would starve the two
# boards that actually need one. LinkedIn worked unproxied at 10 results too, but its rate-limit
# bites when paging deep, so it keeps a proxy.
NO_PROXY_SITES = {"indeed"}

# Verdicts. The whole point of this module is that a caller can tell these apart.
OK = "ok"                   # rows came back
EMPTY = "empty"             # a real, healthy "nothing new"
BLOCKED = "blocked"         # 406 / 429 / recaptcha -- the IP or the pattern was refused
PROXY_ERROR = "proxy_error"  # never reached the board: dead phone, dropped link, DNS, TLS
BROKEN = "broken"           # bad config, or the library/site shape changed

# Search terms. One per category was the old design; measured coverage says the matrix is
# nowhere near saturated, so this is deliberately wider than the eight categories. Results are
# re-classified from the real title, so a term is only a query seed and does not decide the
# category.
#
# Measured term overlap 2026-08-05 (@ India, 50 rows, the CLOSEST pairs we could think of):
#
#   indeed    "software engineer"  vs "backend developer"  -> 58% of the second was new
#   indeed    "frontend developer" vs "react developer"    -> 68% new
#   indeed    "software engineer"  vs "security engineer"  -> 84% new
#   linkedin  "software engineer"  vs "backend developer"  -> 88% new
#
# Even near-synonyms return mostly-different jobs, and LinkedIn overlaps LESS than Indeed -- its
# search is more literal. So no term here is redundant, and trimming the list to "save" requests
# would just lose jobs.
#
# The goal is ALL the jobs on these boards, as fast as possible, with every category reachable.
# Subscriber demand deliberately does NOT shape this list: with a small user base that would
# freeze the feed around the people already here and stop it growing past them.
#
# "Every category reachable" also does not mean equal counts per category. There genuinely are
# more software engineering jobs than product management jobs, so an even split would be a made-up
# target. What each category needs is enough query surface that we are not the reason its jobs are
# missing -- at least one term per distinct role vocabulary a board would index separately.
#
# Since no board publishes its true total, coverage is measured by SATURATION instead: add a
# query, count how many of its results were never seen from any other query. While that marginal
# rate is high there is more to find; when it collapses toward zero, the matrix has the board
# covered. Measured marginals are still 58-98% (see the table above), so we are nowhere near it
# and every term added so far is still paying.
#
# Tested for holes 2026-08-05: the 29-term x 12-location matrix was run against Indeed in full
# (2,639 unique jobs), then 18 tech terms NOT in the matrix were run at country level. Those 18
# queries found 240 jobs the entire matrix had missed -- a 32% marginal rate -- so the matrix had
# real gaps, and the gaps were concentrated in ENTERPRISE/CONSULTING vocabulary:
#
#   erp consultant 80% new | sap consultant 60% | technical lead 29% | salesforce developer 29%
#   scrum master 28% | database administrator 26% | embedded engineer 24% | technical architect 20%
#
# Those are added below. Two probes were dropped as worthless on Indeed: "sde" (4 jobs, 0 new)
# and "programmer analyst" (11 jobs, 1 new).
CATEGORY_TERMS = [
    "software engineer", "backend developer", "frontend developer", "full stack developer",
    "python developer", "java developer", "android developer", "react developer",
    "php developer", "dotnet developer", "mern stack developer",
    "data scientist", "data analyst", "data engineer", "machine learning engineer",
    "power bi developer",
    "devops engineer", "cloud engineer", "site reliability engineer", "network engineer",
    "linux administrator", "database administrator",
    "security engineer", "security analyst", "soc analyst", "penetration tester",
    "information security",
    "qa engineer", "test automation engineer",
    "ui ux designer", "product designer", "product manager", "business analyst",
    "scrum master",
    "it support", "technical support engineer", "system administrator",
    # Enterprise / consulting. The single biggest measured hole on Indeed -- and these are large
    # employers in India (Infosys, TCS, Accenture, Deloitte all hire heavily here).
    "erp consultant", "sap consultant", "salesforce developer",
    "technical lead", "technical architect", "solution architect", "embedded engineer",
    # Added 2026-08-07 from the LinkedIn harvest (4,255 unique jobs, then 17 probe terms
    # deliberately outside the matrix). Those probes found 192 jobs the whole matrix had missed
    # -- a 40% marginal rate, so LinkedIn's matrix had the same kind of hole Indeed's did (32%).
    #
    # Chosen on KEPT-new jobs, not on raw marginal. A probe's marginal can lie here: LinkedIn
    # answers an unknown term with broader results rather than with nothing, so "kotlin
    # developer" looked busy and returned 0 new, while "release engineer" returned 11 new of
    # which almost none were about releases. What each of these actually contributed:
    #
    #   sap abap             22 new, 22 kept   erp/legacy vocabulary the matrix never reached
    #   servicenow developer 23 new, 22 kept   a whole ITSM job market with no query of its own
    #   mainframe developer  26 new, 19 kept   AS400/COBOL/iSeries maintenance, big in India
    #   technical writer     29 new, 18 kept   96.7% marginal -- nothing else finds these
    #   golang developer     13 new, 13 kept   100% kept; Go roles titled only by their stack
    #
    # Not added: kotlin developer (0 new), bi analyst (1), platform engineer (5), etl developer
    # and data warehouse engineer (6 each), and the presales/solutions pair, which returned
    # mostly sales-engineer roles the classifier drops anyway.
    "sap abap", "servicenow developer", "mainframe developer", "technical writer",
    "golang developer",
]

# Terms measured on ONE board and not (yet) on the others.
#
# The matrix is shared by design, but a term's value is not: it is a property of how that board
# indexes its titles. Adding a term to every site because it paid on one is the same
# unmeasured-assumption mistake this tier keeps being bitten by -- and it is not free, because
# every term is 12 more targets on every site, which is queue pressure and, on Indeed, pressure
# against the pace tier it promises.
#
# LinkedIn, measured 2026-08-07 (second probe round, after the first five were added): 27 terms
# with no query of their own were run at country level, 3 pages each. **All 27 paid**, together
# reaching 493 unique jobs the 49-term matrix could not see, most at 73-100% kept-new. That is
# not a saturated matrix -- it says LinkedIn indexes tool names and role vocabularies far more
# literally than a role-word matrix can reach.
#
#   react native 29 kept-new | ai engineer 29 | prompt engineer 29 | node js 28 | nlp 28
#   generative ai 27 | vue 26 | spark 26 | llm 26 | rpa 25 | sharepoint 25 | unity 25
#   devsecops 25 | power platform 24 | snowflake 24 | odoo 24 | computer vision 24
#   oracle developer 23 | informatica 23 | databricks 23 | flutter 23 | blockchain 22
#   pl/sql 22 | angular 22 | ios 22 | tableau 20 | middleware 13
#
# Indeed keeps the base list until the same probe is run against IT. Its depth is free but its
# queue is not, and 27 terms would be 324 more targets against a `hot` tier it must still serve.
EXTRA_TERMS = {
    "linkedin": [
        "ios developer", "react native developer", "flutter developer",
        "ai engineer", "generative ai engineer", "llm engineer", "nlp engineer",
        "computer vision engineer", "prompt engineer",
        "angular developer", "node js developer", "vue developer",
        "snowflake developer", "databricks engineer", "spark developer", "tableau developer",
        "informatica developer",
        "rpa developer", "power platform developer", "sharepoint developer",
        "oracle developer", "pl sql developer", "odoo developer",
        "blockchain developer", "unity developer", "devsecops engineer",
        "middleware administrator",
        # --- round 3, 2026-08-08. The first round with a MEASURED coverage figure behind
        # it rather than a marginal rate. An independent sample -- LinkedIn's own keyword-less
        # feed for one city, so our vocabulary is not involved at all -- put the 76-term matrix
        # at 62% of that city's tech jobs. The 38% missed was two coherent families: enterprise
        # product ECOSYSTEMS (SAP/Oracle/Workday/Shopify are module markets, not one job each)
        # and MANAGER-level titles, of which the matrix had almost none.
        #
        # The candidate list was not invented either. CATEGORY_RULES is a map of how Indian tech
        # jobs are actually titled, built by reading real titles across every source, and 132 of
        # its multi-word vocabularies had no query of their own -- software developer (one of
        # India's most common titles; we only searched software engineer), project manager,
        # program manager, quality assurance, help desk, cloud architect, ml engineer.
        #
        # Scored against a baseline fetched IN THE SAME RUN. The first attempt scored against a
        # 20-hour-old harvest, so today's jobs counted as new by construction and 134 of 135
        # terms "passed" -- it measured the clock, not coverage. Redone properly: 70 add, 41
        # marginal, 21 skip, which is a real distribution.
        #
        # What did NOT pay is as informative as what did: node developer, mobile developer,
        # back end, mean stack, deep learning, red team, pen test, ui designer and bi engineer
        # are all already reachable through terms we run. Those were skipped.
        #
        # Cost, at 2.71 requests per poll: 912 -> 1,752 targets. Two phones sweep that in 1.72h
        # (worst posted->delivered 2.30h, inside the 3h target); ONE phone takes 2.81h (3.40h,
        # over). That is a deliberate trade -- the promise holds in the normal two-phone state
        # and degrades on a single phone, rather than permanently capping coverage for a
        # failure mode. Queue order protects the jobs that matter either way: `hot` targets
        # carry an earlier next_poll_at, so the productive queries are served first.
        "ai scientist", "api engineer", "application developer", "application engineer",
        "application support", "applications developer", "applications engineer", "applied scientist",
        "associate product", "aws engineer", "azure engineer", "cloud architect",
        "cloud native", "data platform", "data science manager", "decision scientist",
        "delivery manager", "design system", "desktop engineer", "developer advocate",
        "development engineer", "engineering manager", "game developer", "gcp engineer",
        "guidewire developer", "integration engineer", "kafka developer", "l1 support",
        "magento developer", "member of technical staff", "ml ops", "murex developer",
        "performance test", "platform engineer", "product analyst", "product owner",
        "production support", "program manager", "project manager", "quality analyst",
        "quality engineer", "release manager", "rust developer", "sap ariba",
        "sap fico", "sap hana", "sap mm", "sap sd",
        "sap successfactors", "security architect", "shopify developer", "sitecore developer",
        "software dev", "software developer", "software development", "solutions engineer",
        "storage administration", "systems engineer", "teamcenter developer", "technical product",
        "technical program", "technical project manager", "test analyst", "test engineer",
        "validation engineer", "verification engineer", "wordpress developer", "workday consultant",
        "workday integration", "zoho developer",
    ],
}

# Naukri runs the same 146 terms LinkedIn does. The round-3 probe was scored on LinkedIn, but
# what it measured is how INDIAN TECH JOBS ARE TITLED -- "software developer" beats "software
# engineer", SAP is a module market, manager-level titles were missing -- and that is a property
# of the employers, not of the board. Both boards index the same postings from the same
# companies. Re-running the probe on Naukri is worth doing, but starting from the base 49 when
# 146 are already known to work would be throwing away the finding for no reason.
EXTRA_TERMS["naukri"] = EXTRA_TERMS["linkedin"]


def terms_for(site):
    """The query list for one board: the shared base plus anything measured on that board."""
    return CATEGORY_TERMS + EXTRA_TERMS.get(site, [])


# Naukri publishes its OWN department taxonomy and lets us filter on it, which no other board in
# this tier does. That turns coverage from a vocabulary problem into a filter, and it is ~50x
# cheaper per job: measured over one 3h window, the 146-term matrix found 249 tech jobs in 146
# requests while this sweep found 178 in THREE.
#
# It does not replace the keyword matrix. Reading the true `functionalArea` of 180 keyword-found
# tech jobs, only 75% carried one of the four tech departments -- the rest sit in `Other` (the
# employer never classified it) or under `Consulting`. The union of the two paths covers ~99% of
# the population they sample from. See src/sources/naukri.py for the full measurement.
DEPARTMENT_TERMS = {"naukri": ["dept:tech"]}


def department_specs(site, locations):
    """Queue targets for the department sweep, or [] for a board that has no such taxonomy."""
    out = []
    for term in DEPARTMENT_TERMS.get(site, []):
        for loc in locations:
            out.append({"source": "jobspy", "kind": site, "slug": make_slug(term, loc),
                        "page": 1, "floor_tier": floor_tier_for(site),
                        "poll_tier": floor_tier_for(site)})
    return out

# Indian tech hubs. Each city returned mostly-different jobs from the country-wide query
# (80-93% marginal), so these are not redundant with "India".
DEFAULT_LOCATIONS = ["India", "Bengaluru, India", "Hyderabad, India", "Pune, India",
                     "Mumbai, India", "Delhi, India", "Chennai, India", "Gurgaon, India",
                     "Noida, India", "Kolkata, India", "Ahmedabad, India", "Kochi, India"]

DEFAULT_SITES = ["indeed", "linkedin", "naukri"]

# Rows to ask for, per site. Measured 2026-08-05 on "software engineer" @ India:
#
#   indeed     20 rows 1.5s | 50 rows 1.4s | 100 rows 1.6s   <- FLAT
#   linkedin   20 rows 6.5s | 50 rows 28s  | 100 rows 55s    <- LINEAR, ~0.55s/row
#
# Indeed's scraper reads a GraphQL endpoint that returns a full page at a time, so depth there
# is free and asking for 20 was throwing away 80% of the answer for nothing. LinkedIn pages 10
# at a time over separate requests, so depth costs both wall-clock and block risk -- it stays
# shallow and gets its coverage from the width of the matrix instead.
# Naukri has never answered us (406 from every IP tried), so its number is a placeholder.
#
# LinkedIn's 15 was originally sized against jobspy's 0.55s/row. Our own client pages at
# ~0.05s/row (src/sources/linkedin.py), so that rationale is void -- but 15 is still right, for
# a better reason. Measured over the 2026-08-07 harvest, across 543 targets, the number of NEW
# jobs a target produces inside one sweep interval is:
#
#   within 2h   median 1, p90 4, p99 7, max 7
#   within 3h   median 1, p90 4, p99 7, max 8
#   within 6h   median 2, p90 5, p99 7, max 10
#
# So at any cadence we would actually run, 15 covers the tail on EVERY target -- 0 of 543 lose
# anything. Depth past that is spent re-reading jobs the seen-cache already knows, and on this
# board a request is the scarce resource: it goes through one phone, and a job whose experience
# we cannot place costs a detail request anyway.
#
# Naukri's 100 is a HARD SERVER LIMIT, not a choice: `noOfResults=150` returns a 400 naming the
# threshold. Depth there is nearly free the way Indeed's is -- one request returns a full page of
# 100 complete rows with no second stage behind any of them -- and the client stops paging as
# soon as a row falls outside the freshness window, so a quiet term still costs exactly one
# request. A department target is the one that actually uses the depth.
RESULTS_PER_QUERY = {"indeed": 100, "linkedin": 15, "naukri": 100}

# Phrases that mean "refused", not "broken". Read out of the site's own log line.
#
# The refusal STATUS CODES are matched separately, word-bounded, by `_BLOCK_CODE_RE`. They used
# to sit in this tuple as bare substrings and that is a live hazard on the exception path added
# below: curl and urllib3 both quote elapsed milliseconds, so "Failed to connect ... after 21403
# ms" contains "403" and a plain timeout would be read as a refusal -- the exact substring bug
# family guardrail #3 exists for.
_BLOCK_MARKERS = ("recaptcha", "too many requests", "captcha",
                  "blocked", "rate limit", "forbidden")

# 999 is LinkedIn's long-standing anti-automation code; the rest are the ordinary refusals.
# The lookarounds are what stop a millisecond count or a port number matching.
_BLOCK_CODE_RE = re.compile(r"(?<!\d)(403|406|429|999)(?!\d)")

# The same codes as a set, for callers holding a real status rather than a log line. One
# definition so a board added tomorrow reads refusal the way every other board already does.
REFUSAL_STATUSES = frozenset({403, 406, 429, 999})

# Substrings that mean "the request never reached the board" -- a dead phone, a dropped mobile
# link, DNS, TLS. jobspy catches these internally and only LOGS them, exactly like it does with a
# block, so they arrive as an empty DataFrame with no exception raised.
#
# Measured 2026-08-05, and this is why the list exists: with both Proxidize phones offline, every
# proxied target produced "Max retries exceeded ... ProxyError('Unable to connect to proxy',
# ConnectTimeoutError(...))". None of that matches a block marker, so the verdict fell through to
# BROKEN -- and BROKEN is the one verdict that means "our code is wrong". The consequences ran all
# the way down: the adapter reported the dead proxy to the pool as `ok` (a live run showed
# requests=3, errors=0 on a phone that answered nothing), so it was never benched, never fell back
# to the second phone and never degraded to Indeed-only; it raised a "scraper broken" admin alert
# asking someone to fix a scraper that was fine; and the throttle counted a clean tick and stayed
# at full rate. A dead phone must look like a dead phone.
#
# This is the ONE list for the whole tier. src/sources/linkedin.py used to keep a second, longer
# copy of it, and the copies were the problem rather than either list: the curl_cffi wordings in
# the second half below were learned from a live phone going offline on the LinkedIn path and
# never travelled back here, so Indeed stayed blind to them. Two lists cannot agree for long --
# linkedin and naukri now import this one.
_TRANSPORT_MARKERS = ("proxyerror", "unable to connect to proxy", "tunnel connection failed",
                      "max retries exceeded", "connecttimeout", "readtimeout", "timed out",
                      # urllib3's retry line is always "after connection broken by '<Cause>'",
                      # so this one phrase covers every cause it can name, including ones we have
                      # not seen yet. Kept alongside the specific names because jobspy's own
                      # messages quote the cause without the urllib3 wrapper.
                      "connection broken",
                      "connection refused", "connection aborted", "connection reset",
                      "newconnectionerror", "nameresolutionerror", "sslerror",
                      # curl_cffi's wording, measured on a live phone that went offline mid-run.
                      # Nothing above matched any of it.
                      "curlerror", "operation timed out", "failed to connect",
                      "could not connect", "failed to perform", "curl: (", "timeout")


def is_block(text):
    """Does this text say the board REFUSED us? Phrase or word-bounded status code."""
    low = (text or "").lower()
    return any(m in low for m in _BLOCK_MARKERS) or bool(_BLOCK_CODE_RE.search(low))


def is_transport(text):
    """Does this text say the request never REACHED the board?"""
    low = (text or "").lower()
    return any(m in low for m in _TRANSPORT_MARKERS)


def verdict_for_exception(e):
    """A RAISED exception -> the same verdict vocabulary a LOGGED failure gets.

    This function exists because those two paths disagreed, and the disagreement cost two days
    of Indeed. `_verdict_from` below has always read a logged failure through the marker lists,
    so a read timeout jobspy only LOGGED came back PROXY_ERROR. A read timeout jobspy RAISED hit
    a two-token check -- `"Proxy" in type(e).__name__` -- fell through to BROKEN, and BROKEN is
    the one verdict that means "our code is wrong".

    Measured consequence, 2026-08-29: `ReadTimeout: HTTPSConnectionPool(host='apis.indeed.com',
    port=443): Read timed out. (read timeout=10)` raised a false SCRAPER BROKEN alert asking a
    human to check Indeed for a shape change, and parked every target it touched for 48 hours
    (see src/registry/listing_tiers.py). Indeed's own recovery could not shorten that -- the feed
    came back exactly 48h later, on our timer, not theirs.

    Order matches `_verdict_from`: a refusal outranks transport noise, because a real 429 can
    arrive wrapped in retry wording and hammering a board that already said no is the worse
    mistake.
    """
    blob = f"{type(e).__name__}: {e}"
    if is_block(blob):
        return BLOCKED
    if is_transport(blob):
        return PROXY_ERROR
    return BROKEN


def _cfg(name, default):
    return getattr(Config, name, default)


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _clean(v):
    """DataFrame cells can be pandas NaN (a float), so str() would give the string 'nan'."""
    try:
        import pandas as pd
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
    except Exception:
        pass
    s = str(v).strip()
    return "" if s.lower() == "nan" else s


def _pub(v):
    """A real date or None -- never now(). An undated job stamped 'now' would jump the freshness
    gate and be delivered as new."""
    try:
        if v is None:
            return None
        try:
            import pandas as pd
            if isinstance(v, float) and pd.isna(v):
                return None
        except Exception:
            pass
        # A real datetime keeps its TIME. This has to come before the `hasattr(v, "year")` branch
        # below, which builds a date-only value and would silently throw the clock away -- the
        # very thing the Indeed raw capture exists to recover.
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        if hasattr(v, "to_pydatetime"):
            d = v.to_pydatetime()
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        if isinstance(v, str):
            d = datetime.fromisoformat(v)
            return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
        if hasattr(v, "year"):
            return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    except Exception:
        pass
    return None


# The state each city sits in, for the recovery below. Only cities we actually query.
_CITY_STATE = {
    "bengaluru": "ka", "hyderabad": "tg", "pune": "mh", "mumbai": "mh", "delhi": "dl",
    "chennai": "tn", "gurgaon": "hr", "noida": "up", "kolkata": "wb", "ahmedabad": "gj",
    "kochi": "kl",
}
_STATE_ONLY_RE = re.compile(r"^\s*([A-Za-z]{2})\s*,\s*IN\s*$", re.I)


def _city_from_query(row_location, query_location):
    """Put the queried city back when Indeed reports only a state.

    Measured 2026-08-05 over 2,879 live Indeed jobs: **96.9% carry no city at all** -- the
    location field is just "KA, IN" or "TN, IN". Only 0.9% resolved to a city. That is close to
    useless for this product, because subscribers choose cities ("Hyderabad", "Bengaluru"), not
    states, so almost every Indeed job would fail a city preference.

    We do know something Indeed did not tell us: which city we asked about. A "Bengaluru, India"
    query returns jobs within Indeed's default 50-mile radius of Bengaluru, so attributing such a
    result to Bengaluru is far closer to the truth than "Karnataka".

    Two guards keep this honest. The country-wide "India" query gets no city, because it says
    nothing about where the job is. And the row's own state must MATCH the queried city's state --
    a Bengaluru query that returns a "TN, IN" job really is in Tamil Nadu, and that row keeps its
    state. Anything Indeed did label with a city is left exactly as it is.
    """
    m = _STATE_ONLY_RE.match(row_location or "")
    if not m:
        return row_location                      # Indeed gave a real location; trust it
    city = (query_location or "").split(",")[0].strip()
    want = _CITY_STATE.get(city.lower())
    if not want or want != m.group(1).lower():
        return row_location                      # country-wide query, or a different state
    return f"{city}, India"


def _job_type(row, title):
    jt = row.get("job_type")
    if jt and str(jt).lower() not in ("nan", "none", ""):
        return str(jt)
    return "Full-time"   # Internship is decided, word-bounded, by the pipeline


# Loggers watched during a fetch. The site logger is where jobspy reports a refusal; urllib3 is
# there because jobspy CANNOT BE RELIED ON to report a transport failure at all.
#
# Measured 2026-08-05 against a proxy whose TCP port was timing out: jobspy returned an empty
# DataFrame, raised nothing, and logged nothing to `JobSpy:LinkedIn`. Its own handler only covers
# one of several paths -- the one that catches per-page and logs. So a dead proxy came back as a
# perfectly healthy EMPTY, the pool recorded 12 requests with 0 errors, and neither phone was ever
# benched. urllib3, underneath everything, does log every retry with the real cause, so watching
# it makes the detection independent of whichever path jobspy happens to take.
_WATCHED_LOGGERS = ("urllib3.connectionpool",)


def _mentions_another_query(msg, term):
    """True when a log line clearly belongs to a DIFFERENT query than ours.

    Attribution cannot use the thread id: `scrape_jobs` dispatches each site to its own
    ThreadPoolExecutor, so its records never carry the calling thread's id. Filtering by thread
    therefore dropped every message and turned a dead proxy into a healthy EMPTY -- measured, with
    the caller on thread 24480 and every record on 16144.

    The board's own query string is the reliable marker instead: LinkedIn uses `keywords=` and
    Naukri `keyword=`, both carrying the search term. A line with no such parameter cannot be
    attributed and is accepted -- Naukri's bare `406 recaptcha required` is one of those, and it
    is site-wide anyway, so sharing it across concurrent Naukri calls says the right thing.
    """
    low = msg.lower()
    if "keyword=" not in low and "keywords=" not in low:
        return False
    t = (term or "").lower()
    return not any(v and v in low for v in (t.replace(" ", "+"), t.replace(" ", "%20"), t))


@contextmanager
def _capture_site_errors(site, term=""):
    """Collect the WARNING/ERROR records emitted about ONE fetch, on THIS thread.

    Needed because jobspy swallows failures: Naukri's 406 produces an empty DataFrame and no
    exception, so the status code exists only in a log line. The site logger is created as
    `logging.getLogger(f"JobSpy:{name}")` with `propagate = False`, and the colon is not a
    hierarchy separator in Python -- so it is a top-level logger and only a handler attached to
    that exact name can see it.
    """
    records = []

    class _Collector(logging.Handler):
        def emit(self, record):
            # These loggers are global and shared, so with several proxied fetches in flight every
            # handler sees every message. Without attribution one target's block would mark all
            # its concurrent neighbours blocked, and a tick of blocks reads as an outage.
            try:
                msg = record.getMessage()
            except Exception:
                return
            if _mentions_another_query(msg, term):
                return
            records.append(msg)

    handler = _Collector()
    handler.setLevel(logging.WARNING)
    names = (_SITE_LOGGER.get(site, f"JobSpy:{site.capitalize()}"),) + _WATCHED_LOGGERS
    watched = [logging.getLogger(n) for n in names]
    # Force each logger to emit at WARNING for the duration. These records are the ONLY evidence a
    # refusal or a transport failure happened, so anything that raises a level turns them into a
    # healthy-looking EMPTY -- a silent outage across a whole board. Measured: a harness that
    # quieted logging made Naukri's 406 report as `empty` instead of `blocked`.
    prev_levels = [lg.level for lg in watched]
    prev_disabled = logging.root.manager.disable
    for lg in watched:
        lg.addHandler(handler)
        lg.setLevel(logging.WARNING)
    if prev_disabled >= logging.WARNING:
        logging.disable(logging.NOTSET)
    try:
        yield records
    finally:
        for lg, lvl in zip(watched, prev_levels):
            lg.removeHandler(handler)
            lg.setLevel(lvl)
        if prev_disabled >= logging.WARNING:
            logging.disable(prev_disabled)


def _verdict_from(messages, rows):
    """Turn captured log lines + a row count into a verdict.

    Order matters. A refusal is checked first because a real 429 can arrive wrapped in retry
    noise, and mistaking it for a transport fault would keep hammering a board that has already
    said no. A transport fault is checked next, because it is the difference between "the phone is
    dead" and "our scraper is broken" -- two problems with opposite fixes.
    """
    blob = " ".join(messages)
    if is_block(blob):
        return BLOCKED
    # Rows outrank transport noise. urllib3 logs a warning for every RETRY, and a retry that then
    # succeeded is not a failure -- on a mobile link that is routine. Only a call that came back
    # empty AND complained about the connection is a real transport failure.
    if rows:
        return OK
    if is_transport(blob):
        return PROXY_ERROR
    if blob:
        # It complained about something that is neither a refusal nor a failure to connect --
        # a shape change, most likely. This is the verdict that means "our problem".
        return BROKEN
    return EMPTY


# Indeed rounds `datePublished` to the start of the day in its OWN timezone. Measured over 380
# live jobs (2026-09-05, temp_files/indeed_dates): testing every whole-hour UTC offset, midnight
# at UTC-05 explains 84.7% of them and no other offset explains more than 1.3% -- so it is a
# FIXED US-Eastern-standard offset, not a DST-aware one, and 334 of the 380 carried zero
# milliseconds. 05:00 UTC is 10:30 IST, which is why 62% of production Indeed cards told the
# reader the employer posted at exactly 10:30 AM.
_INDEED_DAY_OFFSET = timezone(timedelta(hours=-5))


def _indeed_precision(published, on_indeed):
    """How much of Indeed's `datePublished` is a real clock reading?

    Rounded to midnight US-Eastern -> the value carries a DATE and nothing else. The one
    exception is a listing that really was published at that instant, which `dateOnIndeed`
    agreeing to the second proves: those keep EXACT. Measured at production's hours_old=6,
    that split is 37% exact / 63% day, and the exact rows have a median true age of 2.3h --
    which is Indeed's real freshness, and is in the same class as LinkedIn and Naukri.

    No capture at all -> jobspy hands us its own `date_posted`, which it built with
    strftime("%Y-%m-%d"). That is a date by construction.
    """
    if not isinstance(published, datetime):
        return precision.DAY
    local = published.astimezone(_INDEED_DAY_OFFSET)
    if not (local.hour == 0 and local.minute == 0 and local.second == 0):
        return precision.EXACT
    if isinstance(on_indeed, datetime) and abs((on_indeed - published).total_seconds()) < 1:
        return precision.EXACT       # published and listed at the same instant: a real reading
    return precision.DAY


def _row_to_dict(r, site, location):
    url = _clean(r.get("job_url"))
    title = _clean(r.get("title"))
    if not url or not title:
        return None
    desc = _clean(r.get("description"))
    # Indeed's API carries a real place and a real timestamp; jobspy drops both. Prefer them when
    # the capture is working, and fall back to jobspy's coarse values otherwise -- see
    # src/sources/indeed_raw.py.
    jd_exp = extract_experience_from_jd(desc) if desc else None
    raw = indeed_raw.get(r.get("id")) if site == "indeed" else None
    loc = (raw or {}).get("location") or _clean(r.get("location")) or "India"
    published = (raw or {}).get("published") or r.get("date_posted")
    on_indeed = (raw or {}).get("on_indeed")
    # LinkedIn and Naukri answer from their own clients and set this themselves; only the
    # jobspy path (Indeed) lands here.
    published_precision = (_indeed_precision(_pub(published), on_indeed) if site == "indeed"
                           else precision.EXACT)
    return {
        "title": title,
        "url": url,
        "company": _clean(r.get("company")),
        # The query-city fallback only fires when Indeed gave a bare state code, which now only
        # happens if the raw capture is unavailable.
        "location": _city_from_query(loc, location),
        # When the BOARD last refreshed this listing (Indeed's `dateOnIndeed`).
        #
        # Not to be confused with three other things that sound similar and are unrelated:
        #   dedup_key (pipeline/ghost.py)  identity for collapsing the same role across platforms
        #   first_seen (pipeline.py)       when OUR pipeline first wrote the job
        #   seen_listings (registry)       the URL cache: "have we already processed this url"
        #
        # This one is a clock, not an identity, and it is deliberately NOT the posting time -- a
        # refresh would then read as a new job. It feeds two measurements only: an honest ingest
        # lag (over listings never refreshed, where this equals `published`) and the share of a
        # tick that is recycled postings.
        "source_refreshed_at": on_indeed,
        # How much of `published` is real. See _indeed_precision.
        "published_precision": published_precision,
        "job_type": _job_type(r, title),
        "published": published,
        # Read the experience out of the WHOLE description before it is truncated. Indeed
        # publishes no structured experience field at all (measured: `experience_range` and
        # `job_level` are empty on 2,879/2,879 jobs), so the title and the JD are the only
        # sources. Measured coverage: title alone 35.8%, title + full JD 60.5%. Doing this
        # after truncation would have found only 7.7% of the gap -- the requirement almost
        # always sits in a "Qualifications" section far past the 400th character.
        "experience": jd_exp,
        "experience_source": "jd" if jd_exp else None,
        # The whole JD used to go through the classifier and the scam regex for every row.
        # Truncated like the niche tier: the first 400 characters carry the signal.
        "extra": desc[:400],
        "src": site,
        "source_tag": f"jobspy:{site}:{location}",
    }


def native_fetcher_for(site):
    """The site's OWN client, or None to use python-jobspy.

    This is the seam §5 of the design doc promised: "if jobspy is the limit on Naukri or
    LinkedIn, a direct client for that one site drops in without touching the queue, the proxy
    pool, the health model or the alerting". LinkedIn took it 2026-08-06 -- see
    src/sources/linkedin.py for the measurements that justified the swap.

    **There is deliberately no fall-back-to-jobspy switch for LinkedIn.** One was written and
    then removed, because it could not do the job it looked like it was doing:

      * It protects against nothing. jobspy reads the SAME guest endpoint with the SAME card
        classes, so the two most likely failures -- LinkedIn changing its markup, or refusing
        our IP -- take out both paths identically.
      * It is actively harmful if it ever fires. jobspy loses the posting date on ~98% of fresh
        jobs, so falling back would keep returning rows, keep reporting `verdict=ok`, and
        quietly gut the one field this product is built on. That is the same
        healthy-verdict-hiding-a-quality-loss failure the session-lifetime bug caused, promoted
        to a config option.

    If our client breaks it must break LOUDLY -- BROKEN, alert, fix the parser.
    """
    if site == "linkedin":
        from src.sources import linkedin
        return linkedin.fetch_target
    if site == "naukri":
        # Taken 2026-08-08. jobspy could NEVER reach Naukri -- it sends a hardcoded `Nkparam`
        # from 2024 and every request came back `406 recaptcha required`, from every IP, which
        # is why 588 Naukri targets had sat in the proxied queue producing nothing. Our client
        # mints that header instead of hardcoding it. Same reasoning as LinkedIn applies to the
        # absence of a fallback: jobspy's path is not a degraded version of this one, it is a
        # path that returns zero rows.
        from src.sources import naukri
        return naukri.fetch_target
    return None


def fetch_target(target, filter_new, proxy_url=None, scrape=None, results=None, hours=None,
                 pace_fn=None):
    """Fetch ONE (term x location x site) -> (rows, meta).

    `filter_new(url_hashes) -> set of hashes not processed before` is injected, so this module
    never touches the registry and stays trivially testable. `scrape` is injected for the same
    reason; it defaults to python-jobspy.

    A site with its own client is dispatched to it here, and everything above -- the queue, the
    proxy pool, the throttle, the tiering, the metrics, the alerting -- is unchanged. Passing
    `scrape` explicitly forces the jobspy path, which is what the library-level tests want.

    meta: verdict / rows_seen / new_rows / blocked_reason.
    """
    site = target["kind"]
    if scrape is None:
        native = native_fetcher_for(site)
        if native is not None:
            return native(target, filter_new, proxy_url=proxy_url, results=results, hours=hours,
                          pace_fn=pace_fn)
    term, location = _split_slug(target.get("slug", ""))
    results = int(results if results is not None else results_for(site))
    hours = int(hours if hours is not None else _cfg("JOBSPY_HOURS_OLD", 6))

    if scrape is None:
        from jobspy import scrape_jobs as scrape           # lazy: heavy dependency
        if site == "indeed":
            indeed_raw.install()      # idempotent; recovers the real timestamp and city

    meta = {"verdict": EMPTY, "rows_seen": 0, "new_rows": 0, "blocked_reason": ""}
    try:
        with _capture_site_errors(site, term) as messages:
            df = scrape(site_name=[site], search_term=term, location=location,
                        results_wanted=results, country_indeed="india", hours_old=hours,
                        # ONE url, never the list: jobspy would round-robin it.
                        proxies=[proxy_url] if proxy_url else None,
                        verbose=0)
    except Exception as e:
        # Read through the SAME markers a logged failure gets. A KeyError on an unknown site name
        # still lands on BROKEN, which is what that verdict is for; a read timeout no longer does.
        name = type(e).__name__
        return [], dict(meta, verdict=verdict_for_exception(e),
                        blocked_reason=f"{name}: {str(e)[:150]}")

    rows_seen = 0 if df is None or len(df) == 0 else len(df)
    verdict = _verdict_from(messages, rows_seen)
    meta.update(verdict=verdict, rows_seen=rows_seen,
                blocked_reason=(" | ".join(messages))[:200] if messages else "")
    if verdict in (BLOCKED, BROKEN) or not rows_seen:
        return [], meta

    # Cheap first: hash the urls and ask the cache before building anything.
    pairs = []
    for _, r in df.iterrows():
        u = _clean(r.get("job_url"))
        if u:
            pairs.append((u, r))
    fresh = filter_new([_job_id(u) for u, _ in pairs])
    meta["new_rows"] = len(fresh)
    if not fresh:
        return [], meta

    rows, emitted = [], set()
    for u, r in pairs:
        h = _job_id(u)
        if h not in fresh or h in emitted:
            continue
        emitted.add(h)
        row = _row_to_dict(r, site, location)
        if row:
            row["url_hash"] = h
            rows.append(row)
    return rows, meta


# ---------------- targets ----------------

def _split_slug(slug):
    term, _, location = (slug or "").partition("|")
    return term, location or "India"


def make_slug(term, location):
    return f"{term}|{location}"


def needs_proxy(site):
    return site not in NO_PROXY_SITES


# Naukri is the one board that needs no city split, and the reason is NOT capacity.
#
# The city list exists to buy DEPTH on a board that returns few rows per query: LinkedIn hands
# back 15, so "python developer @ India" cannot reach the Bengaluru jobs sitting below the cut.
# Naukri returns 100 rows per request, pages cleanly by freshness, and its country query is a
# strict superset of its city queries. Measured 2026-08-08 over 3 terms x 6 cities in a 6h
# window: the India-wide feed already contained **217 of 217** of every city's fresh jobs, with
# nothing missing in any cell.
#
# So this is coverage-NEUTRAL, which is what separates it from the earlier mistake of giving the
# proxied boards a shorter list "sized to what one phone could take". That cut real coverage to
# fit a guess. This drops 11 of 12 queries per term because they were returning jobs we already
# had -- and it is what keeps the proxied matrix sweepable: 1,752 + 1,752 targets does not fit
# a 3h sweep at any budget the phones can serve, while 1,752 + 147 does.
_SINGLE_LOCATION_SITES = {"naukri"}


def locations_for(site):
    """The location list for one board -- the full set, unless the board pages deep enough.

    An earlier version gave every proxied board a shorter list, sized to a guess about what one
    phone could take. That was backwards twice over: LinkedIn and Naukri are where 70-80% of
    Indian companies post, so they are the last place to cut coverage -- and pre-shrinking the
    matrix to a guessed capacity guarantees we never learn the real one.

    Coverage is now set by the product requirement. The phone's actual ceiling is discovered by
    the adaptive throttle in proxy_pool (blocks halve the per-tick budget, clean ticks ramp it
    back), which also reports what it settled on.

    Naukri is the exception, and only because it was MEASURED to lose nothing -- see
    _SINGLE_LOCATION_SITES.
    """
    if site in _SINGLE_LOCATION_SITES:
        return ["India"]
    return DEFAULT_LOCATIONS


def floor_tier_for(site):
    """The slowest tier a target may decay to -- 2h for every site.

    The proxied boards used to sit at 4h purely because of assumed capacity. They matter more
    than Indeed, not less, so they get the same freshness target; if the phones cannot sustain
    it, the throttle backs the RATE off rather than the coverage, and says so in the logs.
    """
    return "fast"


def results_for(site):
    """How deep to page THIS site. See RESULTS_PER_QUERY for the measurements.

    A single global number was wrong in both directions at once: it starved Indeed, where depth
    is free, and it would overrun the tick on LinkedIn, where depth is the expensive axis.
    """
    default = int(_cfg("JOBSPY_RESULTS_PER_QUERY", 20))
    return int(RESULTS_PER_QUERY.get(site, default))


def max_pages_for(site):
    return 1        # jobspy handles paging internally via results_wanted


def seed_specs(terms=None, locations=None, sites=None):
    """One target per (term x location x site). Proxied sites get the shorter location list.

    Sizing, at the configured defaults:
      indeed   22 terms x 12 locations       = 264 targets, 2h floor -> ~3,200 fetches/day
      proxied  22 terms x  6 locations x 2   = 264 targets, 4h floor -> ~1,600 fetches/day
    against per-tick budgets of 5 and 3 on a 2-minute tick (3,600 and 2,160/day). Both fit with
    headroom, which is what keeps the queue drainable instead of permanently behind.
    """
    sites = sites if sites is not None else DEFAULT_SITES
    out = []
    for site in sites:
        # PER SITE: a term's value is a property of how that board indexes titles, and the
        # LinkedIn probe was not run against Indeed. See EXTRA_TERMS.
        site_terms = terms if terms is not None else terms_for(site)
        locs = locations if locations is not None else locations_for(site)
        for t in site_terms:
            for loc in locs:
                out.append({"source": "jobspy", "kind": site, "slug": make_slug(t, loc),
                            "page": 1, "floor_tier": floor_tier_for(site),
                            "poll_tier": floor_tier_for(site)})
        # Only Naukri has these. They are added when the caller did not pin an explicit term
        # list, because a caller passing `terms=` is asking for exactly those queries.
        if terms is None:
            out.extend(department_specs(site, locs))
    return out
