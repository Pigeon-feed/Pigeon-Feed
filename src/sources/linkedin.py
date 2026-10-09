"""LinkedIn — our own client for the public guest endpoint, replacing python-jobspy.

Same seam as before: `fetch_target(target, filter_new, ...) -> (rows, meta)`. The queue, the
proxy pool, the throttle, the verdicts, the tiering, the alerting and the metrics above this
module are unchanged. Only the fetch is ours. Indeed still goes through jobspy, deliberately.

**Why this exists.** Measured 2026-08-06 against the live endpoint, jobspy's LinkedIn scraper
loses most of what LinkedIn actually sends:

  | | LinkedIn sends | jobspy hands us |
  |---|---|---|
  | posting date | `datetime="2026-08-06"` AND text `"4 hours ago"` | **nothing on 59 of 60 fresh jobs** |
  | job id       | `data-entity-urn="urn:li:jobPosting:4450283552"` | `href.split("-")[-1]`, guessed from URL text |
  | url          | canonical `/jobs/view/software-engineer-at-cisco-4450283552` | rebuilt `/jobs/view/{id}` |
  | seniority / employment type / job function | in the detail fragment | all-or-nothing extra request |
  | applicants   | `"Be among the first 25 applicants"` | never read |

The date row is the one that matters. LinkedIn marks a job posted within ~24h with the class
`job-search-card__listdate--new`; jobspy only matches `job-search-card__listdate`, so the
FRESHEST jobs -- the only ones this product is trying to be first on -- arrive with no date at
all. Measured: 59 of 60 jobs in a 24h window carried the `--new` class.

And the text jobspy throws away is better than anything Indeed has. Of those 60: 55 said
"N hours ago", 3 "an hour ago", 1 "N minutes ago". That is hour-level precision on essentially
every fresh job, against Indeed's 15.7% minute-precision.

**Three more things this buys, all measured the same day:**

  * **Speed.** 0.5s per page of 10 = ~0.05s/row, against jobspy's 0.55s/row. jobspy's cost is
    not LinkedIn being slow, it is `time.sleep(random.uniform(3, 7))` between its own pages.
  * **Coverage.** jobspy pages with `start += len(job_list)` where job_list is the RUNNING
    TOTAL, so it requests offsets 0, 10, 30, 60, 100 and never fetches rows 20-29, 40-59,
    70-99. We walk `start += PAGE_SIZE` and got 260 unique jobs over 26 pages with zero
    duplicates and zero refusals.
  * **Honest failures.** A refusal is an HTTP 429. None of the log-scraping in
    `jobspy._capture_site_errors` -- the per-site logger with propagate=False, the urllib3
    fallback, attributing records by search term -- is needed here. The status code says it.

**Empty is unambiguous, and that is measured too.** A genuinely empty result is a 26-byte body,
`<!DOCTYPE html>\\n\\n<!---->`. So zero cards in a SMALL body is a real "nothing new", and zero
cards in a full body means the markup moved under us. Those need opposite responses and the
byte count separates them without a heuristic.

**One trap found while probing:** a nonsense search term does NOT come back empty. LinkedIn
substitutes broader results -- "zzqqxx nonsense role" returned 10 real cards. So an empty
result never means "bad term", and a term that LinkedIn does not understand quietly returns
generic jobs. Harmless for correctness because every row is re-classified from its real title,
but it means marginal-yield numbers must be read with that in mind.
"""
import hashlib
import html as _htmllib
import re
import time
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from src.config import Config, logger
from src.pipeline.experience import extract_experience_from_jd
from src.pipeline.ghost import parse_relative_date
# The verdict vocabulary is shared with the rest of the tier. It lives in sources/jobspy.py for
# historical reasons -- that module owns the queue's term/location matrix and the target model
# as well as the library call. Importing it here is safe: jobspy.py only imports THIS module
# lazily, inside fetch_target, so there is no cycle.
from src.sources.jobspy import BLOCKED, BROKEN, EMPTY, OK, PROXY_ERROR

BASE = "https://www.linkedin.com"
SEARCH_URL = f"{BASE}/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = f"{BASE}/jobs-guest/jobs/api/jobPosting/{{}}"

# LinkedIn serves exactly ten cards per page and `start` is a row offset, not a page number.
PAGE_SIZE = 10

# A real empty answer is 26 bytes. Anything larger with no cards in it means the markup changed.
_EMPTY_BODY_BYTES = 200

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# Statuses LinkedIn uses to refuse. 999 is its long-standing anti-automation code.
_REFUSAL_STATUSES = {403, 429, 999}

# Substrings that mean the request never reached LinkedIn. Same list of causes the jobspy path
# learned the hard way, minus everything specific to that library's logging.
_TRANSPORT_MARKERS = ("proxyerror", "unable to connect to proxy", "tunnel connection failed",
                      "max retries exceeded", "connecttimeout", "readtimeout", "timed out",
                      "connection broken", "connection refused", "connection aborted",
                      "connection reset", "newconnectionerror", "nameresolutionerror",
                      "sslerror", "curlerror", "operation timed out",
                      # curl_cffi's wording, measured on a live phone that went offline
                      # mid-run. Nothing above matched any of it.
                      "failed to connect", "could not connect", "failed to perform",
                      "curl: (", "timeout")

# LinkedIn's seniority values. "Not Applicable" is the DEFAULT on most postings -- 6 of 8 in the
# first sample -- and it is not an experience statement. Left in, `normalize_experience` matches
# none of its patterns and falls through to `s[:40]`, so jobs would display "Not Applicable" as
# their experience band. Dropped here rather than in normalize, because it is this board's
# encoding, not a general rule.
_SENIORITY_NULLISH = {"not applicable", "", "-"}

# Consecutive failed detail requests before a target gives up on the rest of its rows. Two, not
# one: a mobile link drops single requests routinely and carries on, and abandoning a target on
# the first miss was measured halving experience coverage on a flapping phone. The counter
# resets on any success, so only a link that is really gone reaches the limit.
_DETAIL_MISS_LIMIT = 2


def _cfg(name, default):
    return getattr(Config, name, default)


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- http

def _session(proxy_url=None):
    """A TLS-impersonating session when curl_cffi is available, else plain requests.

    LinkedIn fingerprints the TLS handshake as well as the headers, and curl_cffi is already a
    dependency (the niche tier uses it for the same reason). Falling back keeps this module
    importable and testable anywhere.
    """
    try:
        from curl_cffi import requests as creq
        s = creq.Session(impersonate="chrome124")
    except Exception:
        import requests
        s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    if proxy_url:
        s.proxies = {"http": proxy_url, "https": proxy_url}
    return s


class TransportError(Exception):
    """The request never reached LinkedIn -- a dead phone, a dropped link, DNS, TLS.

    A TYPE, not a phrase. The first version of this module decided "was this transport?" by
    matching substrings against the exception's text, and that failed on the very first live
    run through a real phone: curl_cffi says

        Timeout: Failed to perform, curl: (28) Failed to connect to asc1.proxi.es port 2197
                 after 21251 ms: Could not connect to server.

    and not one of the markers -- written from `requests` wording like "Max retries exceeded"
    and "Unable to connect to proxy" -- appears in it. So a phone that had gone offline was
    reported BROKEN, which means "our code is wrong": it raised a false scraper-broken admin
    alert, and `pool.report` maps anything that is not PROXY_ERROR to `ok`, so the pool recorded
    the dead phone as 15 requests with 0 errors and never benched it.

    That is the same failure jobspy's path hit in 6.10 of the adapter design, arrived at from a
    different direction. Raising a dedicated type at the one place transport actually happens
    removes the guesswork instead of adding more phrases to guess with.
    """


def _default_http(session, timeout):
    """-> get(url, params) -> (status, text). Raises TransportError if it never reached the board."""
    def get(url, params=None):
        try:
            r = session.get(url, params=params, timeout=timeout)
        except Exception as e:
            raise TransportError(f"{type(e).__name__}: {str(e)[:150]}") from e
        return r.status_code, r.text
    return get


def _paced(http, pace):
    """Space requests at least `pace` apart, counting each request's OWN latency toward the gap.

    The rate limit is about how often LinkedIn is asked, so the thing to control is the interval
    between request STARTS -- not the idle time we add after one finishes.

    Sleeping a flat `pace` after every call gets that wrong the moment the link is slow, and in
    production every LinkedIn request goes through a mobile phone. Measured on one
    (docs/archive/jobspy-adapter-design.md 6.11): 1.8-19.1 s, median 3.9 s. A flat sleep makes that 5.4 s
    per request when the link had already spaced them by 3.9 s -- 28% of the tick spent waiting
    for a limit that was already satisfied. Against the wall-clock guard that is the difference
    between a 2.9 h sweep and a 2.1 h one, which is the difference between missing and meeting
    the freshness target.

    Unproxied it changes nothing: a 0.5 s request still waits out the remaining 1.0 s.
    """
    # -inf, not 0: a fresh wrapper is built per target, and starting at 0 made the FIRST request
    # of every target wait a full pace against a clock it had never used. At 10 targets a tick
    # that is 15s of the 90s guard spent idle before any work happens. Cross-target spacing is
    # the proxy pool's job (`pool.pace`), not this wrapper's.
    last = [float("-inf")]

    def get(url, params=None):
        gap = pace - (time.monotonic() - last[0])
        if gap > 0:
            time.sleep(gap)
        last[0] = time.monotonic()
        return http(url, params)
    return get


# ---------------------------------------------------------------- parsing

def _cards(html):
    return BeautifulSoup(html, "html.parser").find_all("div", class_="base-search-card")


def _text(node):
    """Card text, with entities decoded ONE MORE TIME than BeautifulSoup does.

    LinkedIn double-encodes some titles: the HTML holds `&amp;#8211;`, so get_text() correctly
    decodes it to the literal string `&#8211;` and stops. That string then goes to Mongo and out
    to a subscriber's Telegram exactly as written -- measured on a live run, "DevOps Engineer
    &#8211; Jenkins | Ci/Cd | AWS". Rare (1 of 227 rows) and purely cosmetic, but it is the part
    a reader actually sees.

    Unescaping plain text is a no-op, and the ampersands that appear in real titles ("R&D",
    "AT&T") are not valid entities, so they are left alone.
    """
    if not node:
        return ""
    return _htmllib.unescape(node.get_text(strip=True)).strip()


def _card_id(card):
    """LinkedIn's own id, from the urn. jobspy takes `href.split("-")[-1]` instead, which is the
    same number only as long as every job slug ends in the id -- a guess we do not need to make.
    """
    urn = card.get("data-entity-urn") or ""
    return urn.rsplit(":", 1)[-1] if urn else ""


def _card_published(card, now=None):
    """The posting time and source precision -> (datetime|None, raw_text, precision).

    The relative text is preferred over the `datetime` attribute because it is strictly more
    precise: the attribute is a DATE ("2026-08-06") while the text carries the hour ("4 hours
    ago"). Both come off the same tag. If the text is unparseable we fall back to the date, and
    if there is no tag at all we return None -- never now(), which would jump the freshness gate.

    The tag is found by NAME, not by class. LinkedIn uses `job-search-card__listdate` for older
    jobs and `job-search-card__listdate--new` for anything inside ~24h, and matching only the
    first is precisely the jobspy bug that loses the date on the freshest jobs.
    """
    tag = card.find("time")
    if not tag:
        return None, "", "unknown"
    raw = _text(tag)
    when = parse_relative_date(raw, now=now) if raw else None
    precision = "hour" if re.search(r"\b(?:minutes?|mins?|hours?|seconds?|just now)\b", raw, re.I) else "day"
    if when is None:
        attr = tag.get("datetime")
        if attr:
            try:
                when = datetime.strptime(attr, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                when = None
        precision = "day" if when is not None else "unknown"
        raw = attr or raw
    return when, raw, precision


def _card_row(card, location, now=None):
    """One search card -> the row dict the adapter expects, or None if it is unusable."""
    jid = _card_id(card)
    link = card.find("a", class_="base-card__full-link")
    url = (link.get("href") or "").split("?")[0] if link else ""
    title = _text(card.find("h3", class_="base-search-card__title")) or _text(
        card.find("span", class_="sr-only"))
    if not url or not title:
        return None
    published, posted_text, precision = _card_published(card, now=now)
    return {
        "id": jid,
        "title": title,
        "url": url,
        "company": _text(card.find("h4", class_="base-search-card__subtitle")),
        # Measured 91.7% "City, State, India" over 60 fresh jobs -- LinkedIn states the city
        # itself, so none of Indeed's query-city reconstruction is needed here.
        "location": _text(card.find("span", class_="job-search-card__location")) or "",
        "published": published,
        "posted_text": posted_text,
        "source_posted_value": posted_text or None,
        "publication_precision": precision,
        "publication_provenance": ("linkedin.relative_text" if precision == "hour"
                                   else "linkedin.time_date" if precision == "day" else None),
        # LinkedIn has no second "refreshed" clock the way Indeed does, so there is nothing
        # honest to put here. Left None rather than copied from `published`, which would make
        # the freshness sample look like a measurement it is not.
        "source_refreshed_at": None,
        # Every configured LinkedIn retrieval shard is inside India. This context admits a
        # bare "Remote" card while explicit foreign-only place evidence still fails closed.
        "india_context": True,
        "job_type": "Full-time",     # Internship is decided, word-bounded, by the pipeline
        "experience": None,
        "extra": "",
        # Flipped on in _enrich for rows it could not reach. See RawJob.detail_pending.
        "detail_pending": False,
        "src": "linkedin",
        "source_tag": f"linkedin:{location}",
    }


_CRIT_KEYS = {"seniority level": "seniority", "employment type": "employment_type",
              "job function": "job_function", "industries": "industries"}


def _parse_detail(html):
    """The guest job fragment -> {description, seniority, employment_type, job_function,
    industries, applicants}. Everything is optional; a missing block is not an error."""
    soup = BeautifulSoup(html, "html.parser")
    out = {}
    body = soup.find("div", class_=re.compile("description__text|show-more-less-html"))
    if body:
        out["description"] = body.get_text(" ", strip=True)
    for item in soup.find_all("li", class_=re.compile("job-criteria__item|"
                                                      "description__job-criteria-item")):
        head = _text(item.find(class_=re.compile("subheader"))).lower().rstrip(":")
        val = _text(item.find(class_=re.compile("job-criteria__text|criteria-text")))
        key = _CRIT_KEYS.get(head)
        if key and val:
            out[key] = val
    appl = soup.find(class_=re.compile("num-applicants"))
    if appl:
        out["applicants"] = _text(appl)
    return out


def _apply_detail(row, detail):
    """Fold a detail fragment into a row. The card stays authoritative for title/company/date."""
    desc = detail.get("description") or ""
    if desc:
        # Read experience from the WHOLE description before truncating. The Indeed measurement
        # applies here for the same reason: only 7.7% of the gap sat in the first 400 chars,
        # because the requirement lives in a Qualifications section far down the page.
        from_jd = extract_experience_from_jd(desc)
        if from_jd:
            row["experience"], row["experience_raw"] = from_jd, from_jd
            row["experience_source"] = "jd_numeric"
        row["extra"] = desc[:400]
        row["role_evidence_raw"] = desc[:8000]
        row["role_evidence_source"] = "linkedin_description"
    sen = (detail.get("seniority") or "").strip()
    if not row.get("experience") and sen:
        # A weaker signal than the JD, so it is only consulted when the JD said nothing -- and
        # it is MAPPED, never passed through raw. LinkedIn publishes the same seven labels
        # SmartRecruiters does, and `normalize_experience` matches none of "Associate",
        # "Executive" or "Not Applicable", so each falls through to `s[:40]` and reaches a
        # subscriber as its own experience band. Measured in dev Mongo: 5 jobs banded
        # "Associate". `_SR_EXP_MAP` returns None for the tiers that say nothing useful.
        from src.pipeline.experience import smartrecruiters_exp
        mapped = smartrecruiters_exp(sen)
        if mapped:
            row["experience"], row["experience_raw"] = mapped, mapped
            row["experience_source"] = "board_label"
    emp = (detail.get("employment_type") or "").strip()
    if emp:
        row["job_type"] = emp
    for k in ("job_function", "industries", "applicants"):
        if detail.get(k):
            row[k] = detail[k]
    return row


# ---------------------------------------------------------------- fetch

def _externally_paced(http, pace_fn):
    """Space requests using someone else's clock -- proxy_pool's per-phone pacer.

    The pool holds one `last_used` per proxy behind a lock, so every caller sharing that phone
    queues behind the same interval however many targets are in flight. That is the only way a
    per-IP rate limit can actually be honoured under concurrency.
    """
    def get(url, params=None):
        pace_fn()
        return http(url, params)
    return get


def _verdict_for_status(status):
    """A refusal is a status code here, not a log line to be scraped.

    5xx maps to BLOCKED deliberately. It is not a refusal and not our bug, so strictly it wants
    a sixth verdict -- but BLOCKED does the right things (back the target off, stop asking this
    board for a while, no false "scraper broken" alert), while adding a verdict would touch the
    adapter, the bounded metric label and their tests for a case we have never actually seen.
    Revisit if it ever fires.
    """
    if status == 200:
        return None
    if status in _REFUSAL_STATUSES or 500 <= status < 600:
        return BLOCKED
    return BROKEN        # 404 on the endpoint, or anything else: the shape moved


def _is_transport(err):
    """Did the request fail to reach LinkedIn?

    The type is authoritative for the real path. The marker list stays as a second net, for a
    transport error raised by an injected `http` (tests, and any future caller that supplies its
    own client) which cannot know about our exception type.
    """
    if isinstance(err, TransportError):
        return True
    low = f"{type(err).__name__}: {err}".lower()
    return any(m in low for m in _TRANSPORT_MARKERS)


def fetch_target(target, filter_new, proxy_url=None, results=None, hours=None, http=None,
                 detail_budget=None, now=None, pace_fn=None):
    """Fetch ONE (term x location) from LinkedIn -> (rows, meta).

    Same contract as the jobspy path, so nothing above this function changes.
    meta: verdict / rows_seen / new_rows / blocked_reason, plus pages/detail_calls for pacing.
    """
    from src.sources.jobspy import _split_slug, results_for

    term, location = _split_slug(target.get("slug", ""))
    want = int(results if results is not None else results_for("linkedin"))
    if not term or target.get("query_kind") in {"geography_backbone", "nationwide_control"}:
        want = max(want, int(_cfg("LINKEDIN_BACKBONE_MAX_RESULTS", 200)))
    hours = int(hours if hours is not None else _cfg("JOBSPY_HOURS_OLD", 6))
    budget = int(detail_budget if detail_budget is not None
                 else _cfg("LINKEDIN_DETAIL_PER_TARGET", 5))
    pace = float(_cfg("LINKEDIN_PACE_SECONDS", 1.5))
    timeout = float(_cfg("LINKEDIN_TIMEOUT_SECONDS", 25))

    session = None
    if http is None:
        session = _session(proxy_url)
        http = _default_http(session, timeout)
    # Pacing wraps the transport, so every request -- search AND detail -- is spaced by the
    # same rule, and an injected `http` in tests is left alone (tests supply their own timing).
    #
    # `pace_fn` is the PER-PHONE pacer from proxy_pool, and passing it is what makes the rate
    # limit mean anything under concurrency. LinkedIn rate-limits an IP, so the interval that
    # matters is between requests leaving the PHONE -- not between requests inside one target.
    # With a per-target pacer only, two concurrent targets each spaced themselves 1.5s apart and
    # the phone actually emitted ~80 requests/minute, against the ~38/minute the harvest
    # demonstrated at a 0.06% refusal rate. Same code, double the tested rate.
    if session is not None:
        paced = _paced(http, pace) if pace_fn is None else _externally_paced(http, pace_fn)
    else:
        paced = http
    try:
        continuation = target.get("_scan_continuation")
        return _fetch(filter_new, paced, want, hours, budget, term, location, now,
                      continuation=continuation)
    finally:
        # AFTER enrichment, not after the page walk. An earlier version closed the session at
        # the end of the paging block, so every detail request then failed with SessionClosed
        # and experience/description/job-function came back empty on a live run -- silently,
        # because a failed detail call correctly keeps its rows.
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def _fetch(filter_new, http, want, hours, budget, term, location, now, continuation=None):
    meta = {"verdict": EMPTY, "rows_seen": 0, "new_rows": 0, "blocked_reason": "",
            "pages": 0, "detail_calls": 0}
    cards, seen_ids = [], set()
    start = int((continuation or {}).get("offset") or 0)
    one_page = continuation is not None
    try:
        while len(cards) < want:
            params = {"keywords": term, "location": location, "start": start,
                      # Newest first. The whole product is about being early, and it also means
                      # a truncated page walk keeps the freshest rows rather than a random slice.
                      "sortBy": "DD"}
            if hours > 0:
                params["f_TPR"] = f"r{hours * 3600}"
            meta["pages"] += 1
            status, body = http(SEARCH_URL, params)
            bad = _verdict_for_status(status)
            if bad:
                meta.update(verdict=bad, blocked_reason=f"HTTP {status} on search")
                return [], meta
            page = _cards(body)
            if not page:
                # 26 bytes = a real empty answer. A full body with no cards means the markup
                # moved, which is our problem and must not read as "no new jobs".
                if len(body or "") > _EMPTY_BODY_BYTES:
                    meta.update(verdict=BROKEN,
                                blocked_reason=f"200 with {len(body)} bytes and no cards "
                                               f"(markup changed?)")
                    return [], meta
                break
            fresh_on_page = 0
            for c in page:
                cid = _card_id(c)
                if cid and cid in seen_ids:
                    continue          # LinkedIn repeats a row across page boundaries sometimes
                if cid:
                    seen_ids.add(cid)
                cards.append(c)
                fresh_on_page += 1
            if fresh_on_page == 0:
                break                 # the walk stopped producing anything new
            start += PAGE_SIZE
            if one_page:
                break
    except Exception as e:
        verdict = PROXY_ERROR if _is_transport(e) else BROKEN
        meta.update(verdict=verdict,
                    blocked_reason=f"{type(e).__name__}: {str(e)[:150]}")
        return [], meta

    # Every card that was fetched goes to the listing archive: before the depth budget, the
    # seen-cache and the detail queue. A card has no description yet; its detail is archived
    # separately when it is fetched (fetch_detail).
    def beyond_budget(card):
        try:
            return _card_row(card, location, now=now)
        except Exception:
            return None             # a card the feed never evaluates must not fail the page

    parsed = ([_card_row(c, location, now=now) for c in cards[:want]]
              + [beyond_budget(c) for c in cards[want:]])
    from src import archive
    archive.record("linkedin.com", parsed, fields=lambda row: {
        "title": row.get("title"), "company": row.get("company"),
        "location": row.get("location")}, board=f"{term}|{location}")

    # Cards past the depth budget were fetched but never evaluated, so counting them would make
    # `rows_seen` disagree with `new_rows` about what this target actually looked at.
    cards = cards[:want]
    meta["rows_seen"] = len(cards)
    if not cards:
        return [], meta
    meta["verdict"] = OK

    # Cheap first: hash the urls and ask the seen-cache before parsing or fetching anything.
    built = [row for row in parsed[:want] if row]
    fresh_hashes = filter_new([_job_id(r["url"]) for r in built])
    rows = []
    for r in built:
        h = _job_id(r["url"])
        if h not in fresh_hashes:
            continue
        r["url_hash"] = h
        rows.append(r)
    meta["new_rows"] = len(rows)
    if one_page:
        fetched_count = len(cards)
        more_depth = fetched_count >= PAGE_SIZE and start < want
        meta["next_continuation"] = ({"page": int((continuation or {}).get("page") or 1) + 1,
                                      "offset": start, "cursor": None,
                                      "old_page_streak": 0}
                                     if more_depth else None)
        meta["terminal_reason"] = (None if more_depth else
                                   "empty_page" if not fetched_count else
                                   "depth_limit")
        # Detail calls are separate durable phone work in dispatcher mode.  Mark every row
        # that actually needs that evidence; the adapter withholds it until detail completes.
        for row in rows:
            row["detail_pending"] = bool(needs_detail(row.get("title")))
        return rows, meta
    if not rows:
        return [], meta

    if budget > 0:
        rows = _enrich(rows, budget, http, meta)
    return rows, meta


def fetch_detail(row, proxy_url=None, http=None, pace_fn=None):
    """Fetch exactly one LinkedIn detail fragment and fold it into a copied row."""
    timeout = float(_cfg("LINKEDIN_TIMEOUT_SECONDS", 25))
    session = None
    if http is None:
        session = _session(proxy_url)
        http = _default_http(session, timeout)
    if session is not None:
        request = (_paced(http, float(_cfg("LINKEDIN_PACE_SECONDS", 1.5)))
                   if pace_fn is None else _externally_paced(http, pace_fn))
    else:
        request = http
    try:
        status, body = request(DETAIL_URL.format(row.get("id")), None)
        if status in {404, 410}:
            return None, "gone"
        if status in {403, 429}:
            return None, f"blocked_{status}"
        if status != 200:
            return None, "retry_http"
        parsed = _parse_detail(body)
        from src import archive
        archive.record("linkedin.com", [(
            {"id": row.get("id"), "url": row.get("url"), "title": row.get("title"),
             "company": row.get("company"), "location": row.get("location"), **parsed},
            {"title": row.get("title"), "company": row.get("company"),
             "location": row.get("location"), "description": parsed.get("description")})],
            kind="detail")
        if not parsed.get("description"):
            return None, "schema_failure"
        updated = dict(row)
        _apply_detail(updated, parsed)
        updated["detail_pending"] = False
        return updated, "complete"
    except Exception:
        return None, "retry_transport"
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


# Only an explicit YEARS figure in the title places the experience. A seniority WORD does not.
_TITLE_YEARS_RE = re.compile(r"(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2})?\s*(?:years?|yrs?)", re.I)


def needs_detail(title):
    """True when the TITLE alone cannot place this job's experience level.

    This is the whole cost-control rule for this source, and it is a quality decision before it
    is a cost one. A row that goes out with no experience is read by the bot's scorer as
    MATCH-ALL, so it is sent to freshers and to ten-year engineers alike.

    **A seniority word used to count as decisive, and it is not.** The rule was "skip the
    request when `guess_experience(title)` returns anything", so "Senior Backend Engineer" and
    "Junior Software Engineer" never had their description read at all -- the band was inferred
    from the word. Measured 2026-08-27 by re-fetching the public description of 72 such live
    jobs:

        titles guessed "Senior-level"  36 sampled, the JD agreed  0 times
        titles guessed "Entry-level"   36 sampled, the JD agreed  0 times

    The JD stated a real figure on 26 of the 36 senior ones, and it ranged from "2+ years" to
    "10+ years" -- "Senior Software Engineer" asking 3+, "Cloud Engineer, Senior Associate"
    asking 2-4. The feed was asserting 5-100 years for all of them, which is how a job that
    wants three years never reaches anyone with three years. On the entry side the JD asked 3-4
    years for a "Junior Software Engineer" and 4+ for a "Jr. Program Manager", while the feed
    asserted 0-1.

    So only a real NUMBER in the title is decisive ("Java Developer - 5 years", 1.8% of rows).
    Everything else is worth the request. Cost, measured on the same 10 days: the detail
    population goes from 67% to 98% of rows, about +351 requests a day against a per-IP wall
    measured at ~1,200/hour -- and `_enrich` spends the budget worst-first, so if the phone
    cannot cover it, the rows that lose out are the ones a title guess can at least approximate.
    """
    return not _TITLE_YEARS_RE.search(title or "")


def _enrich(rows, budget, http, meta):
    """Fetch the detail fragment for every row whose title left the experience unknown.

    `budget` is a safety cap, not a ration -- see Config.LINKEDIN_DETAIL_PER_TARGET. Rows whose
    title is already decisive are skipped entirely, which is what pays for the rest.
    """
    need = [r for r in rows if r.get("id") and needs_detail(r.get("title"))]
    meta["detail_skipped"] = len(rows) - len(need)
    # Worst-first. `budget` is a cap, and since a seniority word no longer counts as decisive
    # the queue can now exceed it. A row whose title says NOTHING about experience goes out
    # match-all if it is not enriched, which is the worst outcome available; a row whose title
    # at least carries a seniority word degrades to an approximation. So spend the requests on
    # the silent titles first. Stable within each group, so a target's own order is preserved.
    from src.pipeline.categorize import guess_experience
    need.sort(key=lambda r: guess_experience(r.get("title") or "") is not None)
    # Owed by default, cleared on success. Deriving it afterwards from a success COUNT would be
    # wrong the moment a request fails mid-loop: the successes are not the first N of the list.
    for row in need:
        row["detail_pending"] = True
    enriched, misses = 0, 0
    for row in need[:budget]:
        try:
            # Counted BEFORE the call, so a request that fails still shows as spent. It cost the
            # phone a round trip either way, and this number is what prices the source.
            meta["detail_calls"] += 1
            status, body = http(DETAIL_URL.format(row["id"]), None)
            if status != 200:
                # A refused DETAIL call is not a refused target -- the rows we already have are
                # good. Record it, and stop only once the link looks genuinely gone.
                meta["blocked_reason"] = (meta.get("blocked_reason")
                                          or f"HTTP {status} on detail")
                misses += 1
            else:
                _apply_detail(row, _parse_detail(body))
                # The JD was read. Whether it stated a requirement or not, nothing is still owed
                # -- re-fetching a description that is genuinely silent would never help.
                row["detail_pending"] = False
                enriched += 1
                misses = 0
        except Exception as e:
            logger.warning("LinkedIn detail fetch failed", extra={
                "event": "linkedin_detail_failed", "service": "LinkedIn",
                "job_id": row.get("id"), "error_type": type(e).__name__})
            misses += 1
        # CONSECUTIVE, not cumulative. Giving up on the first failure was measured costing real
        # coverage: on the 2026-08-07 live run a phone that was flapping (not dead) abandoned
        # each target after ~6 of its ~13 rows, and experience fell to 50% against the 92.6%
        # measured on a healthy link. A mobile link drops single requests routinely and then
        # carries on, so one miss is weather. Two in a row is the phone, and the counter resets
        # on any success so a flaky link never accumulates its way to a false stop.
        if misses >= _DETAIL_MISS_LIMIT:
            break
    # Rows that needed the JD and did not get it. They go out with an UNKNOWN experience, which
    # the scorer reads as match-all, so this is a quality number and not a pacing detail.
    #
    # Counted from what was actually enriched, not from `len(need) - budget`. The subtraction
    # only saw the budget cap and reported ZERO whenever the loop broke early -- and breaking
    # early is exactly what happens when the phone dies, which is when this number matters most.
    # Measured on the first live run: 19 rows went out unplaced and the log said 0.
    meta["detail_deferred"] = len(need) - enriched
    return rows
