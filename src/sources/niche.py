"""
Niche India-source ingester — Unstop (public API), Cutshort (Next.js JSON),
Internshala (server-rendered HTML). Fresher/campus-focused sources that complement
the ATS (differentiation) and JobSpy (Indeed/LinkedIn volume) tiers. All HTTP-only
(no proxy, no browser). Every source is India-native, so no India re-filter needed.
Gated by NICHE_ENABLED / NICHE_DELIVER.

Nothing here walks a listing. Each function fetches exactly ONE target — a page, a skill slug
— and the adapter drains a bounded slice of the queue in `src/registry/listings.py` per tick.

Three invariants this module exists to hold:

  1. **Empty is not unreachable.** A listing that returns zero rows is a healthy answer that
     retires the target; a listing we could not REACH is a transient failure that must back
     off and try again. Collapsing the two would let one timeout permanently truncate a
     source, so every fetcher reports `ok` and `exhausted` separately.
  2. **Real date or None, never now().** The delivery freshness gate is
     `published_time >= now - MAX_DELIVER_AGE_HOURS`, and a faked date would push a months-old
     posting as new. Each source's own format is parsed here; anything unparseable stays None
     (stored for the corpus, never delivered).
  3. **Cheap before expensive.** The seen-cache is consulted between URL extraction and field
     extraction. On a real 50-card Internshala page that is 3.1 ms against 115.6 ms, so a page
     of already-known listings costs almost nothing — which is what makes visiting pages every
     couple of hours affordable in the first place.

See docs/niche-adapter.md for the per-source shape and why each choice was made.
"""
import re
import json
import time
import random
import hashlib
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin

from src.config import Config, logger
from src.pipeline.ghost import parse_relative_date
from src.pipeline.freshness import precision_from_source_value
from src.sources.http_limits import ensure_bounded, ResponseTooLarge
from src.sources.query_vocabulary import (
    CUTSHORT_ROLE_PROBES, INTERNSHALA_INTERNSHIP_PROBES, INTERNSHALA_JOB_PROBES,
    QUERY_VOCABULARY_VERSION, role_id_for_query,
)
from src.sources.coverage_catalogs import (
    COVERAGE_CATALOG_VERSION, CUTSHORT_BROAD_SLUGS,
    CUTSHORT_CANONICAL_REPLACEMENTS, INTERNSHALA_INTERNSHIP_CATEGORIES,
    INTERNSHALA_JOB_CATEGORIES,
)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
SRC_DOMAIN = {"unstop": "unstop.com", "internshala": "internshala.com", "cutshort": "cutshort.io"}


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


def _unstop_workfunction(j):
    """Keep the platform's occupation field, never its user-facing skill tags.

    `required_skills` is an adversarial source of false role evidence: a job can mention UI,
    Python, or sales as a supporting skill without being that occupation.  `workfunction` is a
    structured occupation supplied by the employer and remains useful non-evidence metadata.
    """
    wf = [(w or {}).get("name") or "" for w in (j.get("workfunction") or []) if isinstance(w, dict)]
    return " ".join(x for x in wf if x)[:400]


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
        ", ".join(str(x) for x in (jd.get("locations") or [])) or None)
    # `approved_date` is when the listing went LIVE. `updated_at` is a last-MODIFIED stamp that
    # any employer edit bumps: measured over 300 rows it ran >24h ahead of approved_date on 28%
    # of them (worst drift 144 days), which would launder a stale posting straight through the
    # 24h freshness gate. A modification is never proof of a new posting.
    published = j.get("approved_date") or j.get("posting_date")
    posted_field = "approved_date" if j.get("approved_date") else "posting_date"
    evidence_raw = (j.get("details") or jd.get("description") or "")
    return {"id": j.get("id") or j.get("opportunity_id"), "title": j.get("title", ""),
            "company": (j.get("organisation") or {}).get("name", ""),
            "location": loc,
            "url": j.get("seo_url") or j.get("public_url", ""),
            "exp": exp, "experience_raw": exp,
            "experience_source": ("derived_context" if exp == "Entry-level" else
                                  "structured_numeric" if exp else None),
            "published": published, "extra": _unstop_workfunction(j),
            "source_posted_value": published,
            "publication_precision": precision_from_source_value(published),
            "publication_provenance": f"unstop.{posted_field}",
            "source_refreshed_at": _pub(j.get("updated_at")),
            "role_evidence_raw": str(evidence_raw)[:8000],
            "role_evidence_source": "unstop_listing_details",
            "src": "unstop", "india_context": True,
            "work_mode": "remote" if jd.get("type") == "wfh" else None}


def _unstop_page(session, opp, page, per_page=None):
    """ONE Unstop listing page -> (items, meta). `items` are raw API dicts.

    The API is not ordered by recency (page 5 held rows four days older than page 17) and
    exposes no sort parameter, so no page is more valuable than another and every one of them
    has to be swept at the freshness target — see `floor_tier` in listing_tiers.py.
    """
    # A multi-window live gate on 2026-09-22 found 100-row paging non-inferior for fresh
    # jobs, better for fresh internships, and about 3x cheaper in requests.  Keep this
    # setting explicit so any future provider change can be rolled back to 30 deliberately.
    per_page = int(per_page if per_page is not None else
                   _cfg("NICHE_UNSTOP_PAGE_SIZE", 100))
    if per_page not in {30, 100}:
        raise ValueError("NICHE_UNSTOP_PAGE_SIZE must be 30 or 100")
    r = _get(session, _UNSTOP_URL.format(opp=opp, per_page=per_page, page=page))
    if r is None:
        return [], {"ok": False, "exhausted": False, "full_slate": False}
    try:
        d = (r.json() or {}).get("data") or {}
    except Exception:
        return [], {"ok": False, "exhausted": False, "full_slate": False}
    rows = [j for j in (d.get("data") or []) if isinstance(j, dict)]
    last_page = d.get("last_page")
    # `last_page` is authoritative for where the listing ends, so a page beyond it is
    # exhausted even if this particular request happened to return rows.
    beyond = bool(last_page) and page >= int(last_page)
    return rows, {"ok": True, "exhausted": not rows, "full_slate": bool(rows) and not beyond}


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
    "sql", "qa-automation", "testing",
    # Role-shaped slugs linked from Cutshort's own /jobs hub. The skill slugs above are
    # technology-shaped, so they miss anyone who indexed a job by role instead. Unlike
    # Internshala, Cutshort answers an unknown slug with an EMPTY listing rather than a
    # fallback, so a bad slug here costs one wasted request, not a flood of non-tech.
    "backend-developer", "frontend-developer", "android-developer", "ios-developer",
    "datascience", "internet-of-things-iot", "ux-design", "product-manager"]

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_LD_DATE_RE = re.compile(r'"datePosted"\s*:\s*"([^"]+)"')
_OBJECT_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")


def _cutshort_objectid_time(value, *, now=None):
    """Decode Cutshort's native Mongo ObjectId creation second.

    This is the conservative delivery clock.  ``jobFactSummary.postedDate`` is a separate
    refresh/promotion clock and must not make an old entity fresh again.
    """
    text = str(value or "").strip()
    if not _OBJECT_ID_RE.fullmatch(text):
        return None
    try:
        result = datetime.fromtimestamp(int(text[:8], 16), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    if result < datetime(2010, 1, 1, tzinfo=timezone.utc) or result > current + timedelta(minutes=5):
        return None
    return result


def _cutshort_posted_date(job):
    facts = job.get("jobFactSummary") or {}
    value = facts.get("postedDate") if isinstance(facts, dict) else None
    return _pub(value), value


def _cutshort_cache_slot(*, now=None, seconds=3600):
    """Stable CDN key inside one cadence window; changes exactly at the next boundary."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return int(current.timestamp()) // max(60, int(seconds))


def _cutshort_jobs(text):
    m = _NEXT_DATA_RE.search(text or "")
    if not m:
        return None
    try:
        return _deep_find_jobs(json.loads(m.group(1)))
    except Exception:
        return None


def _cutshort_detail_date(session, url):
    """Read `datePosted` off a job's own page -> (date, status).

    The date appears in both the JSON-LD JobPosting block and the page's __NEXT_DATA__; one
    regex covers both. A missing date stays missing rather than becoming a guess.

    `status` separates two outcomes that look identical from the HTTP layer:

      "ok"    - a real date was found.
      "gone"  - the job has been delisted. Cutshort does NOT 404 these. It redirects
                /job/<id> to a /jobs/<category> LISTING page and answers 200 with ~1.2 MB of
                perfectly valid HTML that simply has no JobPosting block, because it is not a
                job page. Treating that as a retryable failure is what let five dead rows
                occupy the whole per-tick detail budget forever.
      "retry" - transport failure, or a job page that genuinely had no date. Worth another go.

    The redirect is detected by PATH: a job page is /job/<id> (singular), a listing is
    /jobs/<category> (plural). Content sniffing was the alternative and it is weaker — the
    listing page contains __NEXT_DATA__ and ld+json too, just not for a job.
    """
    r = _get(session, url, timeout=20, retries=0)
    if r is None:
        return None, "retry"
    final = str(getattr(r, "url", "") or "")
    if final and "/job/" not in final:
        return None, "gone"
    m = _LD_DATE_RE.search(r.text or "")
    if m:
        d = _pub(m.group(1))
        if d:
            return d, "ok"
    return None, "retry"


def _cutshort_page(session, skill, page=1, *, now=None):
    """Read one real page from Cutshort's official JSON category contract.

    The old SSR route ignored ``page=N`` and carried neither a trustworthy original clock nor
    duties.  This endpoint returns native IDs, both clocks, duties, and disjoint pages.  A 400 is
    never a healthy empty page for a production target: active targets were already validated by
    the last-known-good catalog.  A 400 therefore means either that the catalog changed or the
    endpoint contract moved.  Catalog reconciliation owns retirement; the fetch path only reports
    the typed failure.
    """
    slug = str(skill or "startup-jobs").strip("/")
    if not slug.endswith("-jobs"):
        slug += "-jobs"
    slot = _cutshort_cache_slot(now=now)
    url = (f"https://cutshort.io/backend-api/webpage/jobs/{slug}"
           f"?page={max(1, int(page))}&_cw={slot}")
    try:
        r = session.get(url, timeout=25)
        ensure_bounded(r)
    except ResponseTooLarge:
        return [], {"ok": False, "exhausted": False, "full_slate": False,
                    "outcome": "response_too_large", "cache_slot": slot}
    except Exception:
        r = None
    status = int(getattr(r, "status_code", 0) or 0) if r is not None else 0
    if status == 400:
        return [], {"ok": False, "exhausted": False, "full_slate": False,
                    "outcome": "terminal_400", "cache_slot": slot}
    if r is None or status != 200:
        return [], {"ok": False, "exhausted": False, "full_slate": False,
                    "outcome": "failed", "cache_slot": slot}
    try:
        payload = r.json() if callable(getattr(r, "json", None)) else json.loads(r.text)
    except Exception:
        try:
            payload = json.loads(r.text)
        except Exception:
            return [], {"ok": False, "exhausted": False, "full_slate": False,
                        "outcome": "schema", "cache_slot": slot}
    found = _deep_find_jobs(payload)
    if found is None:
        return [], {"ok": False, "exhausted": False, "full_slate": False,
                    "outcome": "schema", "cache_slot": slot}
    items = [j for j in found if isinstance(j, dict)]
    original_times = [_cutshort_objectid_time(j.get("_id") or j.get("id"), now=now)
                      for j in items]
    original_times = [value for value in original_times if value is not None]
    current = now or datetime.now(timezone.utc)
    current = (current.replace(tzinfo=timezone.utc) if current.tzinfo is None
               else current.astimezone(timezone.utc))
    useful_edge_open = bool(original_times and max(original_times) >= current - timedelta(hours=24))
    return items, {"ok": True, "exhausted": not items,
                   "full_slate": len(items) >= 50 and useful_edge_open,
                   "outcome": "changed" if items else "empty", "cache_slot": slot}


def _cutshort_catalog_rows(value):
    """Extract canonical country/category slugs without binding to one wrapper name."""
    out = []
    if isinstance(value, dict):
        raw = (value.get("slug") or value.get("urlSlug") or value.get("seoSlug") or
               value.get("mainlink"))
        if raw:
            slug = str(raw).strip().split("?", 1)[0].split("#", 1)[0]
            slug = slug.rstrip("/").split("/")[-1]
            if slug.endswith("-jobs"):
                out.append(slug)
        for item in value.values():
            out.extend(_cutshort_catalog_rows(item))
    elif isinstance(value, list):
        for item in value:
            out.extend(_cutshort_catalog_rows(item))
    return out


def fetch_cutshort_catalog(session=None, *, page_size=250, minimum=3000):
    """Read the complete official Cutshort category index or fail without a partial result."""
    owned = session is None
    session = session or _session()
    collected, expected_pages = set(), None
    try:
        for page in range(1, 100):
            url = ("https://cutshort.io/backend-api/webpage/jobs"
                   f"?page={page}&pageSize={int(page_size)}")
            try:
                from src.dispatch.request_gate import before_request
                before_request()
                response = session.get(url, timeout=25)
                ensure_bounded(response)
                if int(getattr(response, "status_code", 0) or 0) != 200:
                    raise RuntimeError(f"catalog HTTP {getattr(response, 'status_code', 0)}")
                payload = (response.json() if callable(getattr(response, "json", None))
                           else json.loads(response.text))
            except Exception as exc:
                raise RuntimeError(f"incomplete Cutshort catalog at page {page}: {exc}") from exc
            slugs = _cutshort_catalog_rows(payload)
            if page == 1:
                for node in _walk_dicts(payload):
                    for field in ("pageCount", "totalPages", "numPages"):
                        if node.get(field) is not None:
                            expected_pages = int(node[field])
                            break
                    if expected_pages:
                        break
            collected.update(slugs)
            if expected_pages is not None and page >= expected_pages:
                break
            if expected_pages is None and len(slugs) < int(page_size):
                break
        if expected_pages is not None and page < expected_pages:
            raise RuntimeError(f"truncated Cutshort catalog ({page}/{expected_pages} pages)")
        if len(collected) < max(len(CUTSHORT_BROAD_SLUGS), int(minimum)):
            raise RuntimeError(f"truncated Cutshort catalog ({len(collected)} slugs)")
        missing_broad = sorted(set(CUTSHORT_BROAD_SLUGS) - collected)
        if missing_broad:
            raise RuntimeError("Cutshort catalog lost required broad roots: " +
                               ", ".join(missing_broad))
        fingerprint = hashlib.sha256("\n".join(sorted(collected)).encode()).hexdigest()
        return sorted(collected), fingerprint
    finally:
        if owned:
            session.close()


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk_dicts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_dicts(item)


def _cutshort_row(j):
    cd = j.get("companyDetails") or {}
    native_id = j.get("_id") or j.get("id") or j.get("jobId")
    created = _cutshort_objectid_time(native_id)
    refreshed, refreshed_raw = _cutshort_posted_date(j)
    duties = j.get("sanitizedComment") or ""
    return {"id": native_id, "title": j.get("headline", ""),
            "company": cd.get("name") or cd.get("companyName") or "",
            "location": ", ".join(str(l) for l in (j.get("locations") or [])),
            "url": j.get("publicUrl", ""), "exp": _cutshort_exp(j.get("expRange")),
            "experience_raw": _cutshort_exp(j.get("expRange")),
            "experience_source": ("structured_numeric"
                                  if _cutshort_exp(j.get("expRange")) else None),
            "published": created, "source_created_at": created,
            "source_refreshed_at": refreshed,
            "source_posted_value": str(native_id) if native_id is not None else None,
            "job_type": None,
            "role_evidence_raw": duties, "role_evidence_source": "cutshort_listing_json",
            "extra": "", "src": "cutshort",
            "india_context": True}


def resolve_cutshort_dates(session, limit, pace=True):
    """Second step for Cutshort: read `datePosted` off each job's own page.

    The listing payload carries no date at all, so a listing-only Cutshort job is permanently
    undeliverable — the freshness gate is `published_time >= cutoff`, which never matches null.
    The date exists only on the job's page, so it costs one GET each.

    This used to be a blind rotating window over the WHOLE corpus, re-dating jobs it had
    already dated, because nothing remembered which ones were done. The seen-cache now feeds
    it: only listings recorded as unresolved are queued, so the budget is spent exclusively on
    jobs whose date we do not yet have. Returns (rows, resolved_hashes).

    A failed GET leaves the row unresolved on purpose — it is retried on a later tick rather
    than being silently written off as undated forever.
    """
    from src.registry import listings
    max_attempts = int(_cfg("LISTING_MAX_RESOLVE_ATTEMPTS", 3))
    pending = listings.get_unresolved("cutshort", limit)
    rows, resolved, gone, retry = [], [], [], []
    for p in pending:
        d, status = _cutshort_detail_date(session, p["url"])
        if status == "ok":
            try:
                row = json.loads(p.get("payload") or "{}")
            except Exception:
                row = {}
            if row.get("url"):
                row["published"] = d
                rows.append(row)
                resolved.append(p["url_hash"])
            else:
                gone.append(p["url_hash"])     # payload unusable -> nothing to emit, ever
        elif status == "gone":
            gone.append(p["url_hash"])
        elif int(p.get("attempts") or 0) + 1 >= max_attempts:
            gone.append(p["url_hash"])         # out of tries; stop spending budget on it
        else:
            retry.append(p["url_hash"])
        if pace:
            time.sleep(0.2 + random.random() * 0.4)

    # Bookkeeping about the FETCH is applied now: whether a job is delisted, or has burned its
    # last attempt, is settled regardless of what the pipeline does next, and losing that on a
    # failed ingest would mean retrying dead rows forever.
    # Marking a row RESOLVED is different -- it means "we emitted this job" -- so it stays with
    # the adapter's commit(), after the pipeline has actually accepted the batch.
    if gone:
        listings.retire_unresolved(gone, reason="delisted_or_max_attempts")
    if retry:
        listings.note_resolve_failure(retry)
    if pending:
        logger.info("Cutshort detail dates resolved", extra={
            "event": "niche_cutshort_dated", "service": "Niche", "source": "cutshort",
            "dated": len(resolved), "attempted": len(pending),
            "retired": len(gone), "will_retry": len(retry),
            "queue_remaining": listings.seen_stats("cutshort")["unresolved"]})
    return rows, resolved


# ---------------- Internshala ----------------

# Internshala /jobs/ tech-category slugs. Every one verified against a nonsense-slug control
# (see "Adding an Internshala slug" in docs/niche-adapter.md) — the site answers an unknown
# slug with a generic all-jobs listing instead of a 404, so an unverified slug looks like it
# works while quietly pulling in the whole non-tech corpus.
#
# "it-jobs" USED to be in this list and was exactly that trap. It is not a real category:
# 9 of its first 12 results matched the nonsense control, and its top result is "Sales
# Associate". We had been walking the entire Internshala jobs corpus believing it was scoped
# to IT. It alone reached 100 pages — a third of the whole listing queue — and the deep pages
# converted at 1.8% (2,212 new listings -> 40 jobs written). The real IT category is
# "information-technology-jobs".
INTERNSHALA_CATS = [
    "software-development-jobs", "computer-science-jobs", "programming-jobs",
    "data-science-jobs", "web-development-jobs", "information-technology-jobs",
    "full-stack-development-jobs", "web-developer-jobs", "java-jobs", "python-jobs",
    "android-app-development-jobs", "mobile-app-development-jobs",
    "machine-learning-jobs", "artificial-intelligence-jobs", "data-analyst-jobs",
    "devops-jobs", "cloud-computing-jobs", "cyber-security-jobs",
    "network-engineer-jobs", "ui-ux-designer-jobs",
]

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

# The card's posted-date phrase. This regex only decides whether there is a date to hand to
# `parse_relative_date`, which is the actual parser and which returns None on anything it
# cannot read -- so a wide net here costs nothing and a narrow one costs jobs.
#
# **"Just now" was missing, and it was the worst possible omission.** Measured 2026-08-27
# against two live listing pages: 96 of 100 cards parsed, and every single miss was a card
# reading "Just now". Internshala's internship listing is recency-ordered, so the feed meets a
# new posting at the top of page 1 within minutes of it appearing -- while it still says
# exactly that. The row was therefore written with `published_time = None`, the delivery query
# filters `published_time: {"$gte": cutoff}` and Mongo `$gte` skips nulls, so the job was
# invisible to delivery for its whole life. And it never recovered: by the time the card reads
# "1 day ago" its URL is in the seen-cache and is never parsed again.
#
# In the 10-day corpus that is **710 of 808 Internshala rows with no date and 0 delivered** --
# the freshest jobs from the most fresher-focused source in the tier.
_IS_DATE_RE = re.compile(
    r"(just\s*now|just\s+posted|moments?\s+ago|today|yesterday|"
    r"(?:an?|few|a\s+few)\s+(?:seconds?|minutes?|mins?|hours?|days?|weeks?|months?)\s+ago|"
    r"\d+\s*(?:second|minute|min|hour|hr|day|week|month)s?\s+ago)", re.I)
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
    duties = _txt(c.select_one(".about_job"))
    return {"id": (c.get("internshipid") or c.get("data-internship-id") or
                    c.get("data-id")), "title": title,
            "company": _txt(c.select_one(".company-name")),
            "location": _txt(c.select_one(".row-1-item.locations")) or "",
            "url": url,
            "exp": "Entry-level" if internship else _internshala_exp(c),
            "experience_raw": "Entry-level" if internship else _internshala_exp(c),
            "experience_source": ("derived_context" if internship else
                                  "structured_numeric" if _internshala_exp(c) else None),
            "job_type": "Internship" if internship else None,
            "published": m.group(0) if m else None,
            "extra": "", "src": "internshala", "india_context": True,
            "role_evidence_raw": duties[:8000],
            "role_evidence_source": "internshala_about_job",
            "source_posted_value": m.group(0) if m else None}


def _internshala_url(card):
    """Just the job URL from a card — the CHEAP half of parsing.

    This is the whole reason the seen-cache pays for itself on an HTML source. Measured on a
    real 50-card page: the full field extraction below costs 115.6 ms, this costs 3.1 ms. At
    a few hundred listing pages that is the difference between ~86 seconds of CPU per sweep
    and ~2 seconds, and it is why the URL is checked against the cache BEFORE anything else
    is read off the card.
    """
    a = card.select_one("a.job-title-href") or card.select_one("a.view_detail_button")
    url = (a.get("href") if a else "") or ""
    if url.startswith("/"):
        url = "https://internshala.com" + url
    return url


class _InternshalaLinkScanner(HTMLParser):
    """Extract one canonical link per card without constructing a page DOM."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.urls = []
        self.card_count = 0
        self.malformed = False
        self._depth = 0
        self._title_url = None
        self._view_url = None

    @staticmethod
    def _attrs(attrs):
        return {str(key).lower(): value for key, value in attrs}

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        values = self._attrs(attrs)
        classes = set((values.get("class") or "").split())
        if "individual_internship" in classes:
            if tag != "div" or self._depth:
                self.malformed = True
                return
            self.card_count += 1
            self._depth = 1
            self._title_url = None
            self._view_url = None
            return
        if not self._depth:
            return
        if tag == "div":
            self._depth += 1
        if tag == "a":
            href = values.get("href") or ""
            if "job-title-href" in classes and not self._title_url:
                self._title_url = href
            elif "view_detail_button" in classes and not self._view_url:
                self._view_url = href

    def handle_endtag(self, tag):
        if self._depth and tag.lower() == "div":
            self._depth -= 1
            if self._depth == 0:
                raw = self._title_url or self._view_url
                self.urls.append(urljoin("https://internshala.com", raw) if raw else None)

    def close(self):
        super().close()
        if self._depth:
            self.malformed = True


def _internshala_scan_urls(html):
    try:
        scanner = _InternshalaLinkScanner()
        scanner.feed(html)
        scanner.close()
    except Exception:
        return None
    if (scanner.malformed or scanner.card_count != len(scanner.urls)
            or any(not url for url in scanner.urls)):
        return None
    return list(scanner.urls)


def _internshala_dom_cards(html):
    from bs4 import BeautifulSoup
    return BeautifulSoup(html, "html.parser").select(".individual_internship")


class _InternshalaPage:
    """A raw page whose established BeautifulSoup parse is deferred until a card is needed."""

    def __init__(self, html, urls):
        self.html = html
        self.urls = list(urls)
        self._cards = None
        self._by_url = None

    def _load(self):
        if self._cards is None:
            self._cards = _internshala_dom_cards(self.html)
            by_url = defaultdict(deque)
            for card in self._cards:
                by_url[_internshala_url(card)].append(card)
            self._by_url = by_url

    def card(self, index, url):
        self._load()
        if (index < len(self._cards) and len(self._cards) == len(self.urls)
                and _internshala_url(self._cards[index]) == url):
            return self._cards[index]
        matches = self._by_url.get(url)
        if matches:
            return matches.popleft()
        raise ValueError("Internshala card disappeared during full parse")


class _InternshalaCardRef:
    def __init__(self, page, index, url):
        self.page = page
        self.index = index
        self.url = url
        self._card = None

    def element(self):
        if self._card is None:
            self._card = self.page.card(self.index, self.url)
        return self._card


def _internshala_page(session, tree, slug, page):
    """ONE page -> lazy card references, with the established DOM parser as fail-safe."""
    stem = f"https://internshala.com/{tree}/"
    if slug:
        stem += f"{slug}/"
    url = stem if page == 1 else f"{stem}page-{page}/"
    r = _get(session, url)
    if r is None:
        return [], {"ok": False, "exhausted": False, "full_slate": False}
    urls = _internshala_scan_urls(r.text)
    if urls is not None:
        document = _InternshalaPage(r.text, urls)
        cards = [_InternshalaCardRef(document, index, url)
                 for index, url in enumerate(urls)]
        return cards, {"ok": True, "exhausted": not cards, "full_slate": len(cards) >= 40}
    # Any ambiguity in the lightweight structural scan returns to the proven parser. Keeping
    # this path intact makes malformed markup a performance miss, never a data-loss event.
    try:
        cards = _internshala_dom_cards(r.text)
    except Exception:
        return [], {"ok": False, "exhausted": False, "full_slate": False}
    # A short slate is the last page of this slug; a full one means there is another.
    return cards, {"ok": True, "exhausted": not cards, "full_slate": len(cards) >= 40}


# ---------------- targets ----------------
#
# A "target" is one unit of fetchable work: an Unstop listing page, a Cutshort skill slug, or
# an Internshala page within a tree. The adapter drains a few of these per tick instead of
# walking every listing to exhaustion on a 2h alarm, which is what turns a ~400-request burst
# into a flat trickle. The queue and pacing live in src/registry/listings.py; this module only
# knows how to fetch ONE target and how the set of them is seeded.

# Is the listing ordered newest-first? This is the single property that decides how cheaply a
# source can be covered, so it is recorded per (source, kind) rather than assumed.
#
#   ordered   -> new jobs arrive on page 1; deep pages may decay to the 24h floor.
#   unordered -> a new job can appear on ANY page, so every page must keep sweeping at the
#                freshness target. No scheduling cleverness avoids that; it is what an
#                unsorted index costs.
#
# Verified live: Internshala /internships/ page 1 had a median age of 1 day against 6 days at
# page 5 and 14 at page 10, while /jobs/ held ~14-day medians at every depth including page
# 120, and Unstop interleaved four-day-old rows across pages 5 and 17.
RECENCY_ORDERED = {("internshala", "internships"): True}

# Pages of an ordered listing that still count as "the front" and keep the fast floor.
_ORDERED_FRONT_PAGES = 2


def is_recency_ordered(source, kind):
    return bool(RECENCY_ORDERED.get((source, kind), False))


def floor_tier_for(source, kind, page):
    """The slowest queue a target may decay to. See listing_tiers.next_tier."""
    if not is_recency_ordered(source, kind):
        return "fast"
    return "fast" if int(page or 1) <= _ORDERED_FRONT_PAGES else "floor"


def max_pages_for(source, kind):
    """Rail on how deep page-discovery may grow a listing (not a coverage knob)."""
    if source == "unstop":
        return int(_cfg("NICHE_UNSTOP_MAX_PAGES", 40))
    if source == "cutshort":
        return int(_cfg("NICHE_CUTSHORT_MAX_PAGES", 80))
    if kind == "internships":
        return int(_cfg("NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES", 20))
    return int(_cfg("NICHE_INTERNSHALA_MAX_PAGES", 100))


def seed_specs(*, cutshort_catalog=None):
    """Versioned source-native roots plus bounded delivery-disabled controls."""
    specs = []
    official_cutshort = ({str(value).strip().strip("/").split("/")[-1]
                          for value in cutshort_catalog}
                         if cutshort_catalog else None)
    def spec(source, kind, slug, *, tier="fast", state="established",
             query_kind=None, delivery_enabled=True):
        return {"source": source, "kind": kind, "slug": slug, "page": 1,
                "floor_tier": floor_tier_for(source, kind, 1), "poll_tier": tier,
                "vocabulary_version": COVERAGE_CATALOG_VERSION, "state": state,
                "query_kind": (query_kind or
                               ("country_backbone" if source == "unstop" else "slug")),
                "delivery_enabled": bool(delivery_enabled),
                "canonical_role_id": role_id_for_query(slug) if slug else None}

    for opp in ("jobs", "internships"):
        specs.append(spec("unstop", opp, "", state="backbone"))

    for slug in CUTSHORT_BROAD_SLUGS:
        if official_cutshort is not None and slug not in official_cutshort:
            continue
        specs.append(spec("cutshort", "skill", slug,
                          tier="hot" if slug == "startup-jobs" else "fast",
                          state="backbone", query_kind="broad_backbone"))
    corrected = [CUTSHORT_CANONICAL_REPLACEMENTS.get(value, value)
                 for value in list(CUTSHORT_SKILLS) + list(CUTSHORT_ROLE_PROBES)]
    broad_keys = {value[:-5] if value.endswith("-jobs") else value
                  for value in CUTSHORT_BROAD_SLUGS}
    for slug in dict.fromkeys(corrected):
        if slug in broad_keys or f"{slug}-jobs" in CUTSHORT_BROAD_SLUGS:
            continue
        if official_cutshort is not None and f"{slug}-jobs" not in official_cutshort:
            continue
        specs.append(spec("cutshort", "skill", slug, tier="floor", state="shadow",
                          query_kind="residual_control", delivery_enabled=False))

    job_categories = dict.fromkeys(
        list(INTERNSHALA_JOB_CATEGORIES) + list(INTERNSHALA_CATS) +
        list(INTERNSHALA_JOB_PROBES)
    )
    internship_categories = dict.fromkeys(
        list(INTERNSHALA_INTERNSHIP_CATEGORIES) + list(INTERNSHALA_INTERNSHIP_CATS) +
        list(INTERNSHALA_INTERNSHIP_PROBES)
    )
    for cat in job_categories:
        specs.append(spec("internshala", "jobs", cat, state="backbone",
                          query_kind="taxonomy_backbone"))
    for cat in internship_categories:
        specs.append(spec("internshala", "internships", cat, tier="hot",
                          state="backbone", query_kind="taxonomy_backbone"))
    for kind in ("jobs", "internships"):
        specs.append(spec("internshala", kind, "", tier="floor", state="shadow",
                          query_kind="country_control", delivery_enabled=False))
    return specs


def fetch_target(session, target, filter_new):
    """Fetch ONE target and return (rows, deferred, meta).

    `filter_new(url_hashes) -> set of hashes NOT processed before` is injected rather than
    imported so this module stays free of the registry (and trivially testable). It is called
    BETWEEN the cheap URL extraction and the expensive field extraction — that ordering is the
    entire optimization, worth ~97% of the parse cost on an HTML page.

      rows     : fully-parsed, ready for the pipeline.
      deferred : (url_hash, url, payload_json) for two-step sources — recorded as seen-but-
                 unresolved and NOT ingested until their date is read off the detail page.
      meta     : ok / exhausted / full_slate / rows_seen / new_rows, for the tier policy.
    """
    source, kind = target["source"], target["kind"]
    slug, page = target.get("slug") or "", int(target.get("page") or 1)

    if source == "unstop":
        items, meta = _unstop_page(session, kind, page)
        urls = [(j.get("seo_url") or j.get("public_url") or "") for j in items]
    elif source == "cutshort":
        items, meta = _cutshort_page(session, slug, page)
        urls = [(j.get("publicUrl") or "") for j in items]
    elif source == "internshala":
        items, meta = _internshala_page(session, kind, slug, page)
        urls = [(c.url if isinstance(c, _InternshalaCardRef) else _internshala_url(c))
                for c in items]
    else:
        raise ValueError(f"unknown listing source: {source!r}")

    meta = dict(meta, rows_seen=len(items), new_rows=0)
    if not meta["ok"] or not items:
        return [], [], meta

    def parse(it):
        if source == "unstop":
            return _unstop_row(it, kind)
        if source == "cutshort":
            return _cutshort_row(it)
        if isinstance(it, _InternshalaCardRef):
            it = it.element()
        return _internshala_card(it, internship=(kind == "internships"))

    # Every item of the page goes to the listing archive, before the seen-cache. Parsed rows
    # are kept so the loop below does not parse an item twice.
    parsed = {}
    from src import archive
    if archive.enabled():
        def parsed_or_none(it):
            try:
                row = parsed[id(it)] = parse(it)
                return row
            except Exception:
                return None             # not cached: the loop below parses it and raises as before

        def card(it):
            # An unparseable card is kept as its markup: nothing fetched is dropped.
            element = it.element() if isinstance(it, _InternshalaCardRef) else it
            return parsed_or_none(it) or {"html": str(element)[:20000]}

        def archive_rows():
            for url, it in zip(urls, items):
                if isinstance(it, dict):        # Unstop, Cutshort: the vendor's JSON item
                    row = parsed_or_none(it) or {}
                    yield it, {"title": row.get("title"), "company": row.get("company"),
                               "location": row.get("location"), "experience": row.get("exp"),
                               "description": row.get("role_evidence_raw")}
                else:
                    # Internshala: an HTML card. Reading its fields is the costly half (see
                    # _internshala_url), so the card is keyed by its link and parsed only when
                    # the archive has not stored it yet.
                    fallback = url if isinstance(it, _InternshalaCardRef) else url or _txt(it)[:2000]
                    yield (lambda it=it: card(it)), {"fallback": fallback}
        archive.record(SRC_DOMAIN.get(source, source), archive_rows(),
                       board=f"{source}:{slug or kind}")

    pairs = [(u, it) for u, it in zip(urls, items) if u]
    fresh = filter_new([_job_id(u) for u, _ in pairs])
    meta["new_rows"] = len(fresh)
    if not fresh:
        return [], [], meta

    rows, deferred, emitted = [], [], set()
    for u, it in pairs:
        h = _job_id(u)
        # `fresh` is a SET, so a URL repeated within one page would otherwise pass the check
        # twice and be emitted twice. The pipeline would collapse the pair anyway, but only
        # after paying for both.
        if h not in fresh or h in emitted:
            continue
        emitted.add(h)
        row = parsed[id(it)] if id(it) in parsed else parse(it)
        if not row or not row.get("url") or not row.get("title"):
            continue        # unparseable card: left UNSEEN so a markup fix can recover it
        row["url_hash"] = h
        row.update({"_retrieval_target_id": target.get("id"),
                    "_retrieval_query": slug or kind,
                    "_retrieval_query_kind": target.get("query_kind"),
                    "_retrieval_vocabulary_version": target.get("vocabulary_version"),
                    "_retrieval_role_id": target.get("canonical_role_id")})
        rows.append(row)
    return rows, deferred, meta
