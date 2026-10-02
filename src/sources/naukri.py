"""Naukri — our own client for the same JSON API the website itself calls.

Same seam as LinkedIn: `fetch_target(target, filter_new, ...) -> (rows, meta)`. The queue, the
proxy pool, the throttle, the verdicts, the tiering, the alerting and the metrics above this
module are unchanged.

**This replaces a headed browser.** Until 2026-08-08 Naukri was reachable only by launching a
visible Chromium through patchright, navigating a search page and intercepting the XHR --
because `jobapi/v3/search` answers `{"message":"recaptcha required","statusCode":406}` to a
plain HTTP client, from every IP, 6/6. That cost a browser, an xvfb display, and a whole second
server. It also produced nothing: the 588 Naukri targets in the proxied queue had never once
returned a row.

**What the 406 actually is.** Not reCAPTCHA. Probing the live endpoint 2026-08-08, one header
decides everything:

    jobspy's headers (appid + systemid + a hardcoded 2024 Nkparam)   -> 406
    ...plus TLS impersonation                                        -> 406
    ...plus cookies warmed from a real page load                     -> 406
    ...with NO appid at all                     -> 400 "provide the valid App Id"   <- reaches the app
    a browser's headers, MINUS nkparam                               -> 406
    a browser's headers, minus cookies, minus clientid, minus gid,
    minus referer, minus TLS impersonation, KEEPING nkparam          -> 200

The 400 is what settles it: the request reaches Naukri's application layer intact, so the 406 is
a deliberate policy gate on one header and not a fingerprint block. jobspy sends an `Nkparam`
constant that has simply gone stale.

**nkparam is computable.** From the page bundle (chunk 6845, webpack module 20725):

    i = (e, t) => { let r = n.F$ + n.cF + new Date().getTime() + n.cF + "121_" + e
                    return o(r, t) }
    o = async e  => { let n = new JSEncrypt; n.setPublicKey(a.e$3); return n.encrypt(e) }

with `F$ = "v0"` and `cF = "|"` (module 57772). So the token is nothing but

    base64( RSA_PKCS1v15( "v0|<epoch_millis>|121_<pageKey>" ) )

against a 512-bit public key shipped in the JS. That is ~50 microseconds of `cryptography`, and
it is why this module needs no browser, no solver and no third-party service.

Two things were measured about it, and both shape the code:

  * **The timestamp is barely checked.** A token dated 60 minutes in the past and one dated 30
    minutes in the future both returned 200.
  * **A ciphertext is short-lived.** One captured token served ~20 requests in a burst and then
    began failing about 4 minutes after it was minted -- so Naukri tracks the TOKEN, not the
    clock inside it. Since PKCS#1 v1.5 padding is randomised, every mint is a different
    ciphertext, so we mint per request and the expiry never applies. See `_headers`.

**What the payload gives us, and why there are no detail requests.** Unlike LinkedIn, the
search row already carries everything:

  | field | LinkedIn | Naukri |
  |---|---|---|
  | activity time | relative text, parsed | precise `createdDate` source-activity clock |
  | experience | a SECOND request per job | `experienceText` / `minimumExperience` inline |
  | description | a SECOND request per job | `jobDescription` inline |
  | rows per request | 10 | **100** |

So the entire second-stage machinery LinkedIn needed -- `needs_detail`, the enrichment budget,
`detail_status`, the 4-minute sweep, the delivery grace period -- is simply not reachable from
here. Naukri rows are complete when they are first written.

**Coverage is bought two ways, because neither is enough alone.** Measured 2026-08-08 over a
shared 3-hour window:

    the 146-term keyword matrix   249 tech jobs   146 requests
    the 4-department sweep        178 tech jobs     3 requests
    overlap 170, UNION 257

Naukri publishes its own department taxonomy (`functionAreaIdGid`), applied by the employer at
posting time, so a department sweep is coverage by CONSTRUCTION rather than by vocabulary -- and
it is ~50x cheaper per job. But it is not complete: reading the real `functionalArea` of 180
keyword-found tech jobs, only **75.0%** carried one of the four tech departments. The other 25%
sit in `Other` (the employer never classified it -- "Java Full Stack Developer", "AWS Data
Engineer", "ServiceNow Developer"), in `Consulting -> IT Consulting` (every SAP role), and in
`Engineering - Hardware & Networks`. The `Other` bucket is unreachable by any filter, which is
exactly what the keyword matrix is for.

Capture-recapture on the two samples puts the union at ~99% of the tech population they are
drawing from. Treat that as a floor rather than a point estimate -- the two paths are not fully
independent, since both under-sample a job that is badly titled AND badly classified.

**There is a per-IP volume limit, and 406 is how it is expressed.** This is the one measurement
that changes how the source must be operated. After roughly 800 requests in ~40 minutes, one IP
began answering `406 recaptcha required` to every request -- while two other IPs, minting tokens
from the same code in the same seconds, kept returning 200, and the throttled IP still succeeded
twice out of ~45 attempts. So:

  * the limit is per-IP and CUMULATIVE, not a burst rate. 40 back-to-back requests with no
    pacing at all were clean, and so were 60 at 1.2s on a fresh phone;
  * pacing does not prevent it. Only total volume per IP does, which makes the proxy pool and
    the size of the target matrix the real controls;
  * 406 therefore means BLOCKED, not BROKEN. See `_verdict_for_status` -- this module very
    nearly shipped with that backwards, which would have raised a false scraper-broken alert on
    the first busy day.

**One trap, the same one LinkedIn has.** A narrow filter does not come back empty. Naukri
substitutes broader results and flags it with `failover` in the response, so an empty result
never means "bad query". We read that flag and record it rather than inferring anything from a
row count.

**The keyword-less feed is NOT a fresh feed.** `sort=f` with no keyword and no filter returns a
browse feed whose pages jump 2.4h -> 0.24h -> 21.7h -> 0.7h and repeat 102 rows in 1200. With a
keyword or a department filter the same sort is strictly monotonic. So freshness ordering may
only be relied on for a FILTERED query -- which is why there is no unfiltered sweep here, and
why an early coverage measurement built on that feed was thrown away.
"""
import base64
import hashlib
import html as _htmllib
import math
import re
import time
from datetime import datetime, timezone

from src.config import Config, logger
# These are the tier's HTTP contract rather than anything LinkedIn-specific: TransportError is a
# TYPE so a dead phone is never mistaken for a broken parser, and the pacers count each request's
# own latency toward the gap and can borrow the pool's per-phone clock. Both encode measurements
# that were expensive to get; importing them keeps the two clients from drifting apart.
from src.sources.linkedin import TransportError, _externally_paced, _paced
from src.sources.jobspy import BLOCKED, BROKEN, EMPTY, OK, PROXY_ERROR

BASE = "https://www.naukri.com"
SEARCH_URL = f"{BASE}/jobapi/v3/search"
# Works with a token minted for the job's own id as the page key. Not used by the fetch path --
# the search row is already complete -- but it is the only place `functionalArea`, `industry`
# and `roleCategory` are exposed, which is what the coverage measurement above was built on.
DETAIL_URL = f"{BASE}/jobapi/v4/job/{{}}"

# The server rejects anything above this with a 400 naming the threshold. Ten times LinkedIn's.
PAGE_SIZE = 100

# 512-bit RSA public key from the page bundle (module 55841). There are TWO such keys in the
# bundle; the other one belongs to the naukri360 product surface and is rejected here -- both
# were tried against the live endpoint and only this one returns 200.
_NK_PUBLIC_KEY = (
    "MFwwDQYJKoZIhvcNAQEBBQADSwAwSAJBALrlQ+djR0RjJwBF1xuisHmdFv334MImK6LgzJhmLhN7"
    "B5yuEyaKoasgXQk3+OQglsOaBxEJ0j5PcTL3nbOvt80CAwEAAQ==")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Naukri's own department taxonomy (`functionalAreaGid` in the response, `functionAreaIdGid` in
# the query). These four are the tech ones. The employer picks it at posting time, so it is a
# far better signal than any title guess -- see the module docstring for what it misses.
DEPARTMENTS = {
    5: "Engineering - Software & QA",
    3: "Data Science & Analytics",
    8: "IT & Information Security",
    15: "UX, Design & Architecture",
}

# Every department ID exposed by Naukri's own facet response in the 2026-09-05 live probe.
# Production gives each department its own durable scan root; keyword searches are now
# delivery-disabled residual controls rather than the coverage backbone.
ALL_DEPARTMENTS = {
    1: "BFSI", 2: "Customer Success, Service & Operations", 3: "Data Science & Analytics",
    4: "Engineering - Hardware & Networks", 5: "Engineering - Software & QA",
    6: "Finance & Accounting", 7: "Human Resources", 8: "IT & Information Security",
    9: "Marketing & Communication", 10: "Product Management",
    11: "Production, Manufacturing & Engineering", 12: "Project & Program Management",
    13: "Quality Assurance", 14: "Sales & Business Development",
    15: "UX, Design & Architecture", 16: "Administration & Facilities",
    18: "Construction & Site Engineering", 19: "Consulting", 20: "Content & Editorial",
    23: "Environment, Health & Safety", 24: "Food, Beverage & Hospitality",
    25: "Healthcare & Life Sciences", 26: "Legal & Regulatory", 27: "Media Production",
    28: "Merchandising, Retail & eCommerce", 29: "Procurement & Supply Chain",
    30: "Research & Development", 32: "Security Services", 36: "Teaching & Training",
    37: "Other",
}

# A queue slug whose term begins with this asks for a DEPARTMENT sweep rather than a keyword
# search. It rides the existing (term x location) target model instead of adding a second one.
DEPARTMENT_PREFIX = "dept:"

# Statuses that mean Naukri refused this request rather than answered it. 406 is handled with
# them in _verdict_for_status, but is kept out of this set because its body claims to be about
# reCAPTCHA and the reasoning for treating it as a refusal is worth reading before changing.
_REFUSAL_STATUSES = {403, 429, 503}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
def _cfg(name, default):
    return getattr(Config, name, default)


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- the token

_PUBKEY = None


def _pubkey():
    global _PUBKEY
    if _PUBKEY is None:
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        _PUBKEY = load_der_public_key(base64.b64decode(_NK_PUBLIC_KEY))
    return _PUBKEY


def mint_nkparam(page_key="srp", now_ms=None):
    """The one header that turns a 406 into a 200.

    Minted PER REQUEST, deliberately. A token is cheap (one 512-bit RSA operation) and a
    captured one was measured dying about 4 minutes after it was minted -- Naukri tracks the
    ciphertext, not the timestamp inside it. Caching a token to save microseconds would buy
    nothing and would reintroduce exactly the staleness that makes jobspy's hardcoded constant
    useless.

    PKCS#1 v1.5 padding is randomised, so two mints of the same plaintext differ; that is what
    makes per-request minting work at all.
    """
    from cryptography.hazmat.primitives.asymmetric import padding
    ts = int(now_ms if now_ms is not None else time.time() * 1000)
    plain = f"v0|{ts}|121_{page_key}".encode()
    return base64.b64encode(_pubkey().encrypt(plain, padding.PKCS1v15())).decode()


# ---------------------------------------------------------------- http

def _session(proxy_url=None):
    """A plain session. No TLS impersonation, because it was measured to make no difference.

    LinkedIn fingerprints the handshake; Naukri does not gate on it -- the identical request
    returned 200 with and without `impersonate`. curl_cffi is still preferred when present so
    both clients share one HTTP stack and one set of transport failure modes.
    """
    try:
        from curl_cffi import requests as creq
        s = creq.Session()
    except Exception:
        import requests
        s = requests.Session()
    if proxy_url:
        s.proxies = {"http": proxy_url, "https": proxy_url}
    return s


def _default_http(session, timeout):
    """-> get(url, params) -> (status, text). Raises TransportError if it never reached Naukri.

    Headers are built PER CALL rather than set on the session, because `nkparam` must be fresh
    for every request. `appid`/`systemid` are required (omitting them returns a 400 naming
    them); `clientid`, `gid`, `referer` and cookies were each dropped one at a time and none
    changed the answer.
    """
    def get(url, params=None, page_key="srp"):
        headers = {"accept": "application/json", "appid": "109", "systemid": "Naukri",
                   "nkparam": mint_nkparam(page_key), "user-agent": UA}
        try:
            r = session.get(url, params=params, headers=headers, timeout=timeout)
        except Exception as e:
            raise TransportError(f"{type(e).__name__}: {str(e)[:150]}") from e
        return r.status_code, r.text
    return get


def _verdict_for_status(status):
    """A refusal is a status code here too, and 406 is the one that matters.

    **406 is Naukri THROTTLING AN IP, not our token being wrong.** This was very nearly written
    the other way round. `406 recaptcha required` is the same body you get with no token at all,
    so the obvious reading is "the token was rejected -> our code is broken -> alert loudly".
    Measured 2026-08-08, that reading is false:

      * after ~800 requests from the laptop in ~40 minutes, that IP began answering 406 to
        every request -- while proxy 1 and proxy 2, minting tokens from the SAME code in the
        same seconds, both answered 200;
      * during the throttled stretch the laptop still returned 200 twice out of a run of ~45.
        A structurally invalid token cannot succeed intermittently.

    So 406 means BLOCKED: back this target off and let the pool move to another phone. Mapping
    it to BROKEN would have raised a false scraper-broken alert on the first busy day and, worse,
    trained us to ignore that alert.

    **The case this gives up on** is Naukri rotating the RSA key or changing the plaintext
    format, which would also present as 406. That is real, but it is distinguishable higher up
    and not here: a rotated key fails on EVERY proxy at once and never recovers, while throttling
    hits one IP at a time and clears. A single request cannot tell those apart, so the client
    does not guess -- it records `nkparam` in the reason so the pattern is greppable, and the
    sustained-block health path is what should notice a source that never comes back.
    """
    if status == 200:
        return None
    if status == 406 or status in _REFUSAL_STATUSES or 500 <= status < 600:
        return BLOCKED
    return BROKEN        # 400 on the params, 404 on the endpoint: the shape moved


def _is_transport(err):
    """Did the request fail to reach Naukri? The type is authoritative; see linkedin.py."""
    from src.sources.linkedin import _is_transport as _shared
    return _shared(err)


# ---------------------------------------------------------------- parsing

def _clean(html):
    """Naukri's `jobDescription` is HTML. Strip it to text without pulling in a parser."""
    if not html:
        return ""
    text = _TAG_RE.sub(" ", html)
    text = _htmllib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _placeholders(row):
    return {p.get("type"): p.get("label")
            for p in (row.get("placeholders") or []) if isinstance(p, dict)}


def _published(row, now=None):
    """Parse raw ``createdDate`` epoch millis -> ``(datetime_utc, raw_label)``.

    Naukri uses this as its current source-activity clock.  It is deliberately not called an
    original publication time: recruiters can refresh an existing native listing.  The
    ``footerPlaceholderLabel`` is retained only as human-readable provenance, never parsed.
    """
    cd = row.get("createdDate")
    label = row.get("footerPlaceholderLabel") or ""
    if cd is None:
        return None, label
    try:
        ms = float(cd)
    except (TypeError, ValueError):
        return None, label
    # Guard against a seconds-vs-millis mix-up rather than trusting the field's units blindly.
    if ms > 1e12:
        ms = ms / 1000.0
    try:
        return datetime.fromtimestamp(ms, tz=timezone.utc), label
    except (OverflowError, OSError, ValueError):
        return None, label


def _publication_clocks(row):
    """Return the one approved Naukri clock as ``(source_activity, None)``.

    Some native IDs happen to start with six digits that look like ``DDMMYY``.  That prefix is
    opaque identity, not publication evidence.  Using it as a date rejected genuinely renewed
    hiring and contradicted the central Naukri freshness policy.  ``createdDate`` is therefore
    the sole 24-hour activity clock; the stable full ``jobId`` and global 45-day ledger decide
    whether that activity belongs to the same continuous hiring cycle.

    The compatibility tuple remains because callers share the two-clock shape with other
    sources.  Naukri intentionally has no inferred original/refresh pair.
    """
    created, _label = _published(row)
    return created, None


def _activity_version(row):
    """Stable representation of the source activity revision for the local seen cache."""
    value = row.get("createdDate")
    if value is None:
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value).strip()
    return str(int(number)) if number.is_integer() else str(number)


def _observation_hash(row):
    """Cache one native listing *activity version*, not its mutable display URL.

    Stable ID alone is the Mongo ledger identity.  This shorter-lived SQLite cache includes the
    activity version so a recruiter refresh reaches that ledger exactly once.  A missing native
    ID still gets a deterministic cache key, but remains visible to the pipeline as
    ``identity_unresolved`` and is never delivery eligible.
    """
    native_id = str(row.get("id") or "").strip()
    activity = str(row.get("source_activity_version") or "").strip()
    fallback = str(row.get("url") or "").strip()
    return _job_id(f"naukri\0{native_id or fallback}\0{activity}")


def _experience(row):
    """Naukri states the requirement as a structured range. Prefer it over any prose.

    `experienceText` is "6-11 Yrs"; the numeric pair is authoritative when the text is absent.
    Returned as raw text for `normalize_experience` to band, exactly like every other source.
    """
    text = (row.get("experienceText") or "").strip()
    if text:
        return text
    lo, hi = row.get("minimumExperience"), row.get("maximumExperience")
    if lo is None and hi is None:
        return _placeholders(row).get("experience")
    if lo is not None and hi is not None:
        return f"{lo}-{hi} Yrs"
    return f"{lo or hi} Yrs"


def _row(raw, location, now=None):
    """One search row -> the row dict the adapter expects, or None if it is unusable."""
    jid = str(raw.get("jobId") or "").strip()
    jd_url = (raw.get("jdURL") or "").strip()
    title = (raw.get("title") or "").strip()
    if not jd_url or not title:
        return None
    url = (BASE + jd_url) if jd_url.startswith("/") else jd_url
    url = url.split("?")[0]
    published, source_refreshed_at = _publication_clocks(raw)
    _created, posted_text = _published(raw, now=now)
    ph = _placeholders(raw)
    return {
        "id": jid,
        "title": title,
        "url": url,
        "company": (raw.get("companyName") or "").strip(),
        # Naukri states the city itself, including "Hybrid - Kochi, Thiruvananthapuram".
        "location": ph.get("location") or "",
        "published": published,
        "source_posted_value": raw.get("createdDate"),
        "publication_precision": "exact" if published is not None else "unknown",
        "publication_provenance": "naukri.createdDate",
        "posted_text": posted_text,
        "source_refreshed_at": source_refreshed_at,
        "source_activity_version": _activity_version(raw),
        "job_type": "Full-time",     # Internship is decided, word-bounded, by the pipeline
        "experience": _experience(raw),
        "experience_raw": _experience(raw),
        # Naukri publishes `experienceText` / `minimumExperience` as structured fields, so this
        # is the board's own number, not something read out of prose.
        "experience_source": ("structured_numeric" if _experience(raw) else None),
        "extra": _clean(raw.get("jobDescription"))[:400],
        "role_evidence_raw": _clean(raw.get("jobDescription"))[:8000],
        "role_evidence_source": "naukri_inline_description",
        "skills": (raw.get("tagsAndSkills") or "").strip(),
        "salary": ph.get("salary"),
        # Nothing is ever owed here: the search row is already complete. Set explicitly so the
        # adapter's `detail_pending` mapping reads the same for every site.
        "detail_pending": False,
        "src": "naukri",
        "source_tag": f"naukri:{location}",
    }


# ---------------------------------------------------------------- query

def is_department_target(term):
    return (term or "").startswith(DEPARTMENT_PREFIX)


def _department_gids(term):
    """`dept:5` -> [5]; `dept:tech` -> tech; `dept:all` -> every published department."""
    body = (term or "")[len(DEPARTMENT_PREFIX):].strip()
    if body == "all":
        return list(ALL_DEPARTMENTS)
    if body in ("", "tech"):
        return list(DEPARTMENTS)
    out = []
    for part in body.split(","):
        try:
            out.append(int(part))
        except ValueError:
            continue
    return out or list(DEPARTMENTS)


def _params(term, location, page):
    """Build one query. Returns a list of PAIRS, because a department filter repeats its key.

    Comma-joining the departments returns a 400; repeating `functionAreaIdGid` is what the site
    itself does and it ORs them (23,706 + 3,711 + 6,025 + 1,992 came back as one 35,434 feed).
    """
    pairs = [("noOfResults", PAGE_SIZE), ("urlType", "search_by_keyword"),
             ("searchType", "adv"), ("pageNo", page),
             # Newest first. Reliable for a FILTERED query -- see the module docstring for why
             # it may not be trusted without a keyword or a department.
             ("sort", "f"), ("src", "jobsearchDesk")]
    if is_department_target(term):
        pairs += [("functionAreaIdGid", g) for g in _department_gids(term)]
    else:
        pairs += [("keyword", term), ("k", term),
                  ("seoKey", term.lower().replace(" ", "-") + "-jobs")]
    if location and location.lower() not in ("india", ""):
        # Naukri wants a slug: "Bengaluru, India" -> "bengaluru".
        city = location.split(",")[0].strip().lower().replace(" ", "-")
        if city:
            pairs.append(("location", city))
    return pairs


def _age_hours(row, now_ms):
    published, _refreshed = _publication_clocks(row)
    if published is None:
        return None
    return (now_ms / 1000.0 - published.timestamp()) / 3600.0


# ---------------------------------------------------------------- fetch

def fetch_target(target, filter_new, proxy_url=None, results=None, hours=None, http=None,
                 detail_budget=None, now=None, pace_fn=None):
    """Fetch ONE (term x location) from Naukri -> (rows, meta).

    Same contract as the jobspy and LinkedIn paths, so nothing above this function changes.
    `detail_budget` is accepted and ignored: this source has no second stage.
    """
    from src.sources.jobspy import _split_slug, results_for

    term, location = _split_slug(target.get("slug", ""))
    want = int(results if results is not None else results_for("naukri"))
    hours = int(hours if hours is not None else _cfg("JOBSPY_HOURS_OLD", 6))
    pace = float(_cfg("NAUKRI_PACE_SECONDS", 1.2))
    timeout = float(_cfg("NAUKRI_TIMEOUT_SECONDS", 30))

    session = None
    if http is None:
        session = _session(proxy_url)
        http = _default_http(session, timeout)
    if session is not None:
        paced = _paced(http, pace) if pace_fn is None else _externally_paced(http, pace_fn)
    else:
        paced = http
    try:
        return _fetch(filter_new, paced, want, hours, term, location, now,
                      continuation=target.get("_scan_continuation"))
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def _fetch(filter_new, http, want, hours, term, location, now, continuation=None):
    import json as _json

    meta = {"verdict": EMPTY, "rows_seen": 0, "new_rows": 0, "blocked_reason": "",
            "pages": 0, "detail_calls": 0}
    now_ms = (now.timestamp() * 1000) if now is not None else time.time() * 1000
    collected, seen_ids = [], set()
    # The combined department feed is mostly date-sorted but includes promoted/republished
    # rows out of order.  One old card must not terminate the whole walk.  Keyword and tech
    # department searches were measured strictly monotonic and retain the cheaper early stop.
    broad_departments = term == "dept:all"
    max_pages = max(1, math.ceil(want / PAGE_SIZE) + (2 if broad_departments else 0))
    one_page = continuation is not None
    consecutive_old_pages = int((continuation or {}).get("old_page_streak") or 0)
    page = int((continuation or {}).get("page") or 1)
    last_batch_size = 0
    terminal_reason = None
    try:
        while len(collected) < want and page <= max_pages:
            meta["pages"] += 1
            status, body = http(SEARCH_URL, _params(term, location, page))
            bad = _verdict_for_status(status)
            if bad:
                reason = f"HTTP {status} on search"
                if status == 406:
                    # Spelled out because the body says "recaptcha required", which is
                    # misleading in two directions at once: there is no reCAPTCHA involved, and
                    # it reads like a token error when it is almost always an IP that has been
                    # asked too much. If this ever appears on EVERY proxy at once and stays,
                    # that is the other case -- see _verdict_for_status.
                    reason += (" (nkparam/IP refused -- normally this phone is throttled; "
                               "only suspect the key if every proxy fails at once)")
                meta.update(verdict=bad, blocked_reason=reason)
                return [], meta
            try:
                payload = _json.loads(body or "{}")
            except ValueError:
                meta.update(verdict=BROKEN,
                            blocked_reason=f"200 with {len(body or '')} bytes of non-JSON")
                return [], meta
            if payload.get("failover"):
                # Naukri answered a DIFFERENT question than the one we asked. The rows are real
                # jobs and every one is re-classified from its own title, so they are safe to
                # keep -- but any marginal-yield number computed from this target is meaningless.
                meta["failover"] = True
            batch = payload.get("jobDetails")
            if batch is None:
                meta.update(verdict=BROKEN,
                            blocked_reason="200 with no jobDetails key (shape changed?)")
                return [], meta
            if not batch:
                terminal_reason = "empty_page"
                break                      # a genuinely empty answer
            # Every row of the page goes to the listing archive, before the age cutoff and
            # the seen-cache.
            from src import archive
            archive.record("naukri.com", batch, fields=lambda raw: {
                "title": raw.get("title"), "company": raw.get("companyName"),
                "location": _placeholders(raw).get("location"),
                "experience": _experience(raw),
                "description": raw.get("jobDescription")}, board=f"{term}|{location}")
            last_batch_size = len(batch)
            stop = False
            fresh_on_page = 0
            for raw in batch:
                jid = str(raw.get("jobId") or "")
                if jid and jid in seen_ids:
                    continue
                if jid:
                    seen_ids.add(jid)
                age = _age_hours(raw, now_ms)
                # The freshness cutoff is ours, computed from an exact timestamp, because
                # Naukri's own `days` parameter does not filter -- passing days=1 returned the
                # identical 45,348-job total as passing nothing.
                if hours > 0 and age is not None and age > hours:
                    stop = True            # sorted newest-first, so everything after is older
                    continue
                collected.append(raw)
                fresh_on_page += 1
            if broad_departments:
                consecutive_old_pages = consecutive_old_pages + 1 if fresh_on_page == 0 else 0
                if consecutive_old_pages >= 2:
                    terminal_reason = "two_old_pages"
                    break
            elif stop or fresh_on_page == 0:
                terminal_reason = "freshness_boundary"
                break
            if len(batch) < PAGE_SIZE:
                terminal_reason = "short_page"
                break                      # short page: the feed is exhausted
            page += 1
            if one_page:
                break
    except Exception as e:
        verdict = PROXY_ERROR if _is_transport(e) else BROKEN
        meta.update(verdict=verdict, blocked_reason=f"{type(e).__name__}: {str(e)[:150]}")
        return [], meta

    collected = collected[:want]
    meta["rows_seen"] = len(collected)
    if one_page:
        can_continue = (terminal_reason is None and last_batch_size >= PAGE_SIZE and
                        page <= max_pages)
        meta["next_continuation"] = ({
            "page": page, "cursor": None,
            "offset": int((continuation or {}).get("offset") or 0) + last_batch_size,
            "old_page_streak": consecutive_old_pages,
        } if can_continue else None)
        meta["terminal_reason"] = (None if can_continue else
                                   terminal_reason or "depth_limit")
    if not collected:
        return [], meta
    meta["verdict"] = OK

    built = []
    for raw in collected:
        row = _row(raw, location, now=now)
        if row:
            built.append(row)
    # Cheap first: let a changed Naukri activity version reach the global cycle ledger once.
    # URL-only caching hid valid refreshes before the approved 45-day decision could run.
    fresh_hashes = filter_new([_observation_hash(r) for r in built])
    rows = []
    for r in built:
        h = _observation_hash(r)
        if h not in fresh_hashes:
            continue
        r["url_hash"] = h
        rows.append(r)
    meta["new_rows"] = len(rows)
    return rows, meta
