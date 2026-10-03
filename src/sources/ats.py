"""
ATS source — the per-board fetch layer for the ATS adapter (adapters/ats.py).

Pulls jobs DIRECTLY from public ATS job-board JSON APIs (Greenhouse / Lever / Ashby /
SmartRecruiters / Workable / Breezy / Keka / Zoho / greytHR / Zappyhire / Oracle Recruiting
Cloud / iCIMS / Taleo / Trakstar Hire / HireBridge). Every posting has a stable ATS id, so dedup is free (job _id = md5(url)).

Board DISCOVERY is no longer done here (Common Crawl + OSS-repo enumeration retired):
boards are seeded externally by BigQuery into the Mongo catalog (`ats_boards`) and served
to the adapter from the local SQLite polling engine (src/registry). `_boards_col()`
remains as the durable-catalog accessor the registry bootstrap reads. Classification /
ghost-filtering / dedup / write live in the pipeline.
"""
import re
import ssl
import json
import codecs
import time
import random
import hashlib
import threading
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape

from src.config import logger
from src.database.db import Database
from src.pipeline.experience import extract_experience_from_jd, smartrecruiters_exp
from src.pipeline.freshness import precision_from_source_value
from src.sources.description_capabilities import title_only_reason
from src.sources.http_limits import ResponseTooLarge, ensure_bounded, read_curl_bounded

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
_CTX = ssl.create_default_context()
_MAX_BUFFERED_BYTES = 8 * 1024 * 1024
_MAX_STREAM_OBJECT_BYTES = 2 * 1024 * 1024


def _read_bounded(response, limit=_MAX_BUFFERED_BYTES):
    """Read at most one response budget; oversized bodies fail before JSON parsing."""
    declared = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
    try:
        if declared is not None and int(declared) > limit:
            raise ValueError("response_too_large")
    except (TypeError, ValueError):
        if str(declared or "").isdigit():
            raise
    body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("response_too_large")
    from src.dispatch.request_gate import note_decoded_bytes
    note_decoded_bytes(len(body))
    return body


@dataclass(frozen=True)
class AtsFetchResult:
    company: str
    jobs: list
    etag: str | None
    outcome: str = "changed"
    failure_kind: str | None = None
    retry_after_at: int | None = None
    metadata: dict | None = None

    def __iter__(self):
        # Preserve the established three-value source contract for tools/tests while exposing
        # typed state to the adapter.
        yield self.company
        yield self.jobs
        yield self.etag


# ------------------------- low-level HTTP -------------------------
def _get_text(url, timeout=20):
    try:
        from src.dispatch.request_gate import before_request
        before_request()
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return _read_bounded(r).decode("utf-8", "replace") if r.status == 200 else None
    except Exception:
        return None

def _get_json(url, timeout=20, retries=0, etag=None):
    """JSON fetch without ETag tracking. Returns parsed data or None.
    For ETag-aware fetching, use _get_text_with_etag directly."""
    for attempt in range(retries + 1):
        t = _get_text(url, timeout)
        if t is not None:
            try:
                return json.loads(t)
            except Exception:
                return None
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))  # transient error / rate-limit backoff
    return None

def _retry_after(value):
    if not value:
        return None
    try:
        return int(time.time()) + max(0, int(value))
    except (TypeError, ValueError):
        try:
            return int(parsedate_to_datetime(value).timestamp())
        except Exception:
            return None


def _get_text_with_etag(url, timeout=20, etag=None):
    """Return data, validator, explicit outcome, failure class, and Retry-After."""
    try:
        # The dispatcher has already admitted the first HTTP start for this work unit.
        # `before_request()` consumes that allowance and sends every pagination, metadata,
        # or retry request back through the same durable route broker.  Omitting this hook
        # lets ETag-aware vendors bypass the global/host pacing contract entirely.
        from src.dispatch.request_gate import before_request
        before_request()
        headers = {"User-Agent": UA}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            new_etag = r.headers.get("ETag")
            if r.status == 304:
                return None, etag, "not_modified", None, None
            if r.status == 200:
                body = _read_bounded(r).decode("utf-8", "replace")
                try:
                    data = json.loads(body)
                except Exception:
                    return None, etag, "failed", "schema", None
                return data, new_etag, "changed", None, None
            return None, etag, "failed", "transient", None
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, etag, "not_modified", None, None
        if e.code == 429:
            return None, etag, "failed", "rate_limited", _retry_after(e.headers.get("Retry-After"))
        if e.code in (404, 410):
            return None, etag, "failed", "absent", None
        if e.code in (401, 403, 407):
            return None, etag, "failed", "policy", None
        return None, etag, "failed", "transient", None
    except ValueError as error:
        return None, etag, "failed", (
            "response_too_large" if "response_too_large" in str(error) else "schema"), None
    except Exception:
        return None, etag, "failed", "transient", None


def _send_typed(url, *, data=None, headers=None, timeout=20):
    """One request through the dispatcher's gate. Returns (text, outcome, failure_kind,
    retry_after_at), with the failure classes of `_get_text_with_etag`. A body over the
    response limit or over the unit's decoded-byte budget is `capacity`: our own limit, not
    a broken vendor answer."""
    try:
        from src.dispatch.request_gate import DecodedBudgetExceeded, before_request
        before_request()
        sent = {"User-Agent": UA}
        sent.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=sent,
                                     method="GET" if data is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
                if r.status != 200:
                    return None, "failed", "transient", None
                return _read_bounded(r).decode("utf-8", "replace"), "changed", None, None
        except DecodedBudgetExceeded:
            return None, "failed", "capacity", None
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return None, "failed", "rate_limited", _retry_after(e.headers.get("Retry-After"))
        if e.code in (404, 410):
            return None, "failed", "absent", None
        if e.code in (401, 403, 407):
            return None, "failed", "policy", None
        return None, "failed", "transient", None
    except ValueError as error:
        return None, "failed", (
            "capacity" if "response_too_large" in str(error) else "schema"), None
    except Exception:
        return None, "failed", "transient", None


def _get_text_typed(url, *, headers=None, timeout=20):
    """GET a text body (XML, HTML, or JSON that needs its own decoding). Returns (text,
    outcome, failure_kind, retry_after_at); see `_send_typed`."""
    return _send_typed(url, headers=headers, timeout=timeout)


def _post_json_typed(url, payload, *, headers=None, timeout=20):
    """POST a JSON body. Returns (data, outcome, failure_kind, retry_after_at), with the same
    failure classes as `_get_text_with_etag`, for a vendor whose listing is a POST."""
    sent = {"Content-Type": "application/json"}
    sent.update(headers or {})
    text, outcome, kind, retry_at = _send_typed(
        url, data=json.dumps(payload).encode("utf-8"), headers=sent, timeout=timeout)
    if outcome != "changed":
        return None, outcome, kind, retry_at
    try:
        return json.loads(text), "changed", None, None
    except Exception:
        return None, "failed", "schema", None


def _stream_json_array_with_etag(url, array_key, *, timeout=20, etag=None,
                                 max_object_bytes=_MAX_STREAM_OBJECT_BYTES,
                                 item_handler=None):
    """Incrementally decode one top-level JSON array without buffering the response.

    Ashby's public endpoint is not pageable.  The decoder retains only the current object plus
    a small prefix; normalized output objects are compact and the multi-megabyte raw response is
    released chunk by chunk.

    Decoded-byte accounting follows what stays in memory, not what passes through: the peak
    working buffer (at most ``max_object_bytes``) plus the raw size of every retained row.
    Discarded foreign rows cost nothing, so a large global board fits a bounded reservation.
    If the retained rows reach the unit's limit, the rows kept so far are returned as a
    visible ``partial`` / ``response_too_large`` outcome instead of being thrown away.
    """
    from src.dispatch.request_gate import DecodedBudgetExceeded, note_decoded_bytes
    items, new_etag = [], etag
    try:
        from src.dispatch.request_gate import before_request
        before_request()
        headers = {"User-Agent": UA}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as response:
            new_etag = response.headers.get("ETag")
            if response.status == 304:
                return [], etag, "not_modified", None, None
            if response.status != 200:
                return [], etag, "failed", "transient", None
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            json_decoder = json.JSONDecoder()
            buffer, started, done = "", False, False
            buffer_charged = 0
            needle = f'"{array_key}"'
            while not done:
                chunk = response.read(64 * 1024)
                if not chunk:
                    buffer += decoder.decode(b"", final=True)
                    done = True
                else:
                    buffer += decoder.decode(chunk)
                buffer_bytes = len(buffer.encode("utf-8", "replace"))
                if buffer_bytes > max_object_bytes:
                    return items, new_etag, "partial", "posting_too_large", None
                if buffer_bytes > buffer_charged:
                    note_decoded_bytes(buffer_bytes - buffer_charged)
                    buffer_charged = buffer_bytes
                if not started:
                    pos = buffer.find(needle)
                    if pos < 0:
                        buffer = buffer[-(len(needle) + 8):]
                        continue
                    bracket = buffer.find("[", pos + len(needle))
                    if bracket < 0:
                        continue
                    buffer = buffer[bracket + 1:]
                    started = True
                while started:
                    buffer = buffer.lstrip()
                    if buffer.startswith(","):
                        buffer = buffer[1:].lstrip()
                    if buffer.startswith("]"):
                        return items, new_etag, "changed", None, None
                    if not buffer:
                        break
                    try:
                        item, end = json_decoder.raw_decode(buffer)
                    except json.JSONDecodeError:
                        break
                    if isinstance(item, dict):
                        selected = item_handler(item) if item_handler is not None else item
                        if selected is not None:
                            note_decoded_bytes(len(buffer[:end].encode("utf-8", "replace")))
                            items.append(selected)
                    buffer = buffer[end:]
            return items, new_etag, "partial" if items else "failed", "schema", None
    except DecodedBudgetExceeded:
        return items, new_etag, "partial", "response_too_large", None
    except urllib.error.HTTPError as error:
        if error.code == 304:
            return [], etag, "not_modified", None, None
        if error.code == 429:
            return [], etag, "failed", "rate_limited", _retry_after(
                error.headers.get("Retry-After"))
        if error.code in (404, 410):
            return [], etag, "failed", "absent", None
        return [], etag, "failed", "transient", None
    except Exception:
        return [], etag, "failed", "transient", None

def _post_json(url, payload, headers, timeout=15):
    try:
        from src.dispatch.request_gate import before_request
        before_request()
        data = json.dumps(payload).encode("utf-8")
        h = {"Content-Type": "application/json", "User-Agent": UA}
        h.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


_browser_local = threading.local()


def _browser_session(profile):
    """One curl_cffi session per worker thread and per profile. Sessions are not thread-safe."""
    sessions = getattr(_browser_local, "sessions", None)
    if sessions is None:
        sessions = _browser_local.sessions = {}
    if profile not in sessions:
        from curl_cffi import requests as creq
        sessions[profile] = creq.Session(impersonate=profile)
    return sessions[profile]


def _get_text_as_browser(url, *, profile, timeout=25):
    """GET with a browser TLS fingerprint. Returns (text, outcome, failure_kind, retry_after_at).

    For vendors that refuse a plain HTTP client by its TLS handshake, whatever headers it
    sends. It keeps the rules of the helpers above: the dispatcher's request gate, the bounded
    read and a typed failure. A missing curl_cffi is a `configuration` failure of our own, so
    it can never be read as a dead board.
    """
    try:
        from src.dispatch.request_gate import before_request
        before_request()
        session = _browser_session(profile)
        try:
            response, streamed = session.get(url, timeout=timeout, stream=True), True
        except TypeError:                       # a test double without `stream`
            response, streamed = session.get(url, timeout=timeout), False
        try:
            status = response.status_code
            if status == 200:
                if streamed and callable(getattr(response, "iter_content", None)):
                    body = read_curl_bounded(response)
                else:
                    ensure_bounded(response)
                    body = response.content
                return body.decode("utf-8", "replace"), "changed", None, None
            if status == 429:
                return None, "failed", "rate_limited", _retry_after(
                    response.headers.get("Retry-After"))
            if status in (404, 410):
                return None, "failed", "absent", None
            if status in (401, 403, 405, 407):  # 405 is iCIMS's "Human Verification" page
                return None, "failed", "policy", None
            return None, "failed", "transient", None
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
    except ImportError:
        return None, "failed", "configuration", None
    except ResponseTooLarge:
        return None, "failed", "response_too_large", None
    except Exception:
        return None, "failed", "transient", None


def _strip_tags(value):
    """Visible text of an HTML fragment, entities decoded, whitespace collapsed."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def _uniq_url(primary, ident, build):
    """Return a URL that is UNIQUE TO THIS JOB, or "" if one can't be constructed.

    The job _id is md5(url) (pipeline/db.add_jobs), so a URL that is merely *board*-unique
    is a silent data-loss bug: every posting on the board hashes to the same _id, the
    within-batch dedup keeps exactly one, `$setOnInsert` no-ops the rest, and a whole
    company's board collapses to a single posting. That is what a bare careers-page
    fallback, or a template with a missing id interpolated as the literal "None"
    (".../jobdetails/None", "?job=None"), actually does.

    Returning "" is the SAFE failure instead: the adapter skips falsy URLs
    (adapters/ats.py `if not url ... continue`), so a job with no resolvable id costs
    exactly that one posting rather than the entire board.
    """
    p = str(primary or "").strip()
    if p:
        return p
    i = "" if ident is None else str(ident).strip()
    if not i or i.lower() == "none":
        return ""
    return build(i)


# ------------------------- per-ATS fetchers -------------------------
# Conditional fetchers return AtsFetchResult, which remains iterable as the established
# three-value tuple while also carrying an explicit outcome/failure class.
#
# Returning None from a legacy non-conditional fetcher means "no usable response". The adapter
# records a typed failure and backs off, but fetch health never changes catalog membership. An
# alive company with no current openings must still return an explicit empty success.
#
# The rule every fetcher below follows: the HTTP layer (`_get_json`/`_get_text`/`_post_json_body`)
# returns None only on transport/parse failure -- that is the ONLY thing that may become None
# here. A response that arrived and parsed means the board is alive, however few jobs it holds.
def _archive_rows(code, slug, company, rows, fields=None, *, kind="list"):
    """Hand every row of one response to the listing archive, BEFORE any filter.

    `rows` are the vendor's items and `fields(item)` returns the content the archive hashes
    (title, location, experience, description). Without `fields`, `rows` are (item, fields)
    pairs. Fail-open and a no-op when the archive is off.
    """
    from src import archive
    archive.record(ATS_SOURCE.get(code, code), rows, fields=fields, board=f"{code}:{slug}",
                   company=company, kind=kind)


def fetch_greenhouse(slug, etag=None):
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, dict) or "jobs" not in d:
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
    meta = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    name = (meta or {}).get("name") or _slug_to_name(slug)
    _archive_rows("gh", slug, name, d["jobs"], lambda j: {
        "title": j.get("title"), "location": (j.get("location") or {}).get("name")})
    jobs = []
    for j in d["jobs"]:
        jobs.append({"id": j.get("id"), "title": j.get("title", ""), "location": (j.get("location") or {}).get("name", "") or "",
                     "structured_places": j.get("offices") or [],
                     "url": j.get("absolute_url", ""), "job_type": None,
                     "published": _epoch_or_iso(j.get("first_published")),
                     "source_posted_value": j.get("first_published"),
                     "publication_precision": precision_from_source_value(j.get("first_published")),
                     "publication_provenance": "greenhouse.first_published",
                     "_detail_spec": {"provider": "greenhouse", "slug": slug,
                                      "id": j.get("id")}})
    return AtsFetchResult(name, jobs, new_etag)

def fetch_lever(slug, etag=None, retain=None, *, start_offset=0, page_size=None,
                max_pages=None):
    initial_page_size = 250
    min_page_size = 25
    base = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    rows, new_etag = [], etag
    offset, page_count, fallbacks, visited_rows = int(start_offset or 0), 0, 0, 0
    page_size = int(page_size or initial_page_size)
    page_limit = 400 if max_pages is None else max(1, int(max_pages))
    partial, partial_failure, terminal = False, None, False
    # Lever supports limit/skip.  Keeping each response at 250 prevents one large tenant from
    # monopolising the 32 MiB buffered-response budget; process one page before requesting the
    # next.  A page replay is treated as partial rather than looping forever.
    seen_page_ids = set()
    for _ in range(page_limit):
        current_size = page_size
        while True:
            d, validator, page_outcome, page_failure, retry_after_at = _get_text_with_etag(
                f"{base}&limit={current_size}&skip={offset}",
                etag=etag if offset == 0 else None)
            if page_outcome == "failed" and page_failure == "response_too_large" \
                    and current_size > min_page_size:
                current_size = max(min_page_size, current_size // 2)
                fallbacks += 1
                continue
            break
        if offset == 0:
            new_etag = validator
            if page_outcome != "changed":
                return AtsFetchResult(
                    _slug_to_name(slug), [], new_etag, page_outcome, page_failure,
                    retry_after_at,
                    {"page_count": page_count, "page_size_fallbacks": fallbacks})
        if page_outcome != "changed" or not isinstance(d, list):
            partial, partial_failure = bool(rows), page_failure or "schema"
            if not rows:
                return AtsFetchResult(
                    _slug_to_name(slug), [], new_etag, "failed", partial_failure,
                    retry_after_at,
                    {"page_count": page_count, "page_size_fallbacks": fallbacks})
            break
        page_count += 1
        visited_rows += len(d)
        _archive_rows("lv", slug, _slug_to_name(slug), d, lambda j: {
            "title": j.get("text"), "location": (j.get("categories") or {}).get("location"),
            "description": _lever_job(j)["role_evidence_raw"]})
        fresh = [j for j in d if not isinstance(j, dict) or not j.get("id")
                 or str(j.get("id")) not in seen_page_ids]
        if not fresh and d:
            partial, partial_failure = True, "schema"
            break
        for raw in fresh:
            job = _lever_job(raw)
            if retain is None or retain(job):
                rows.append(job)
        seen_page_ids.update(str(j.get("id")) for j in fresh
                             if isinstance(j, dict) and j.get("id"))
        offset += len(d)
        if len(d) < current_size:
            terminal = True
            break
        page_size = current_size
    if not terminal and not partial and max_pages is None:
        partial, partial_failure = True, "capacity"
    next_offset = None if terminal or partial else offset
    return AtsFetchResult(_slug_to_name(slug), rows, new_etag,
                          "partial" if partial else "changed", partial_failure,
                          metadata={"page_count": page_count,
                                    "page_size_fallbacks": fallbacks,
                                    "visited_rows": visited_rows,
                                    "next_offset": next_offset,
                                    "next_page_size": page_size,
                                    "terminal": terminal})


def _lever_job(j):
    # Lever stores the substantive duties in `lists` on most boards; using only
    # descriptionPlain left almost every listing without occupational evidence.
    list_sections = []
    for section in j.get("lists") or []:
        if not isinstance(section, dict):
            continue
        heading = str(section.get("text") or "").strip()
        content = section.get("content") or ""
        if heading or str(content).strip():
            list_sections.append(f"{heading}\n{content}".strip())
    desc = "\n".join(
        part for part in [j.get("descriptionPlain") or "", *list_sections]
        if str(part).strip()
    )
    return {"id": j.get("id"), "title": j.get("text", ""),
            "location": (j.get("categories") or {}).get("location", "") or "",
            "structured_places": j.get("allLocations") or [],
            "work_mode": str(j.get("workplaceType") or "").lower() or None,
            "url": j.get("hostedUrl", ""),
            "job_type": (j.get("categories") or {}).get("commitment"),
            "published": _epoch_or_iso(j.get("createdAt")),
            "source_posted_value": j.get("createdAt"),
            "publication_precision": precision_from_source_value(j.get("createdAt")), "publication_provenance": "lever.createdAt",
            "role_evidence_raw": desc, "role_evidence_source": "lever_description"}

def fetch_ashby(slug, etag=None, retain=None):
    """Ashby public job-board API. NOTE: the posted date is `publishedAt` -- there is no
    `publishedDate` key in the response. Reading the wrong name silently gave EVERY Ashby
    job published=None, which the delivery freshness gate ($gte skips nulls) then dropped,
    so the whole platform was ingested but never deliverable. `publishedDate` is kept as a
    fallback only in case the API ever adds it."""
    from src import archive
    archived = archive.batch(ATS_SOURCE["as"], board=f"as:{slug}", company=_slug_to_name(slug))

    def selected(item):
        if isinstance(item, dict):
            archived.add(item, title=item.get("title"), location=item.get("location"),
                         description=item.get("descriptionPlain"))
        if retain is None:
            return item
        preview = _ashby_job(item)
        return item if retain(preview) else None

    try:
        rows, new_etag, outcome, failure, retry_after_at = _stream_json_array_with_etag(
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false",
            "jobs", etag=etag, item_handler=selected)
    finally:
        archived.close()
    if outcome not in {"changed", "partial"}:
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    jobs = [_ashby_job(j) for j in rows]
    return AtsFetchResult(_slug_to_name(slug), jobs, new_etag, outcome, failure,
                          retry_after_at,
                          {"streamed_retained_rows": len(rows)})


def _ashby_job(j):
    desc = j.get("descriptionPlain") or ""
    return {"id": j.get("id"), "title": j.get("title", ""),
            "location": j.get("location", "") or "",
            "structured_places": j.get("secondaryLocations") or [],
            "work_mode": str(j.get("workplaceType") or "").lower() or None,
            "remote_scope": "global" if j.get("isRemote") is True else None,
            "url": j.get("jobUrl") or j.get("applicationUrl") or "",
            "job_type": j.get("employmentType"),
            "published": _epoch_or_iso(j.get("publishedAt") or j.get("publishedDate")),
            "source_posted_value": j.get("publishedAt") or j.get("publishedDate"),
            "publication_precision": precision_from_source_value(j.get("publishedAt") or j.get("publishedDate")),
            "publication_provenance": "ashby.publishedAt",
            "role_evidence_raw": desc,
            "role_evidence_source": "ashby_description"}

def fetch_smartrecruiters(slug, etag=None, *, start_offset=0, max_pages_override=None,
                          known_total=None):
    """SmartRecruiters public postings API. Two recall fixes live here.

    1. PAGINATION. The old call was a single `?limit=100` with no offset loop, so every
       board with >100 postings was silently truncated at 100. Measured across the 97
       India-flagged SmartRecruiters boards in the catalog: 62 were truncated, and 40,923
       of 48,308 available postings (85%) were never fetched at all. Worst single board
       returned 100 of 5,708. `offset` is confirmed to advance (disjoint ids per page).

    2. SERVER-SIDE INDIA SCOPE (`country=in`). Lets the API do the geo filter, so a big
       board pages through ~670 postings instead of ~5,700. Verified equivalent to the
       adapter's client-side is_india() on 3 boards — freshworks 53/53, version1 41/41,
       iqeq 36/36, zero difference in either direction.
       TRADE-OFF: a global-remote posting filed under another country is no longer seen,
       which is_india() would have accepted (it treats "Remote, Anywhere" as India-eligible).
       None appeared in the sample, and the alternative is re-accepting the 85% loss. Set
       ATS_SR_COUNTRY="" to fetch unscoped and filter client-side instead.
    """
    from src.config import Config
    country = (getattr(Config, "ATS_SR_COUNTRY", "in") or "").strip()
    scope = f"&country={country}" if country else ""
    max_pages = max(1, (max_pages_override if max_pages_override is not None else
                        getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30)))
    page_size = 100
    base = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"

    start_offset = max(0, int(start_offset or 0))
    # Page 0 keeps the ETag path (only the first page is conditional; the rest are plain).
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(
        f"{base}?limit={page_size}&offset={start_offset}{scope}",
        etag=etag if start_offset == 0 else None)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, dict) or "content" not in d:
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
    content = list(d.get("content") or [])
    total = d.get("totalFound")
    if total is None:
        total = known_total
    partial, partial_failure = False, None
    pages_read = 1
    for page in range(1, max_pages):
        # `totalFound` is normally present, but never REQUIRE it -- if it's ever absent the
        # short-page check alone must still terminate the loop (and must not stop it early).
        absolute_rows = start_offset + len(content)
        if total is not None and absolute_rows >= total:
            break                       # have everything the API says exists
        if len(content) < page * page_size:
            break                       # last page came back short -> that was the end
        nxt, _, page_outcome, page_failure, _ = _get_text_with_etag(
            f"{base}?limit={page_size}&offset={start_offset + page * page_size}{scope}")
        if page_outcome != "changed" or not isinstance(nxt, dict):
            partial, partial_failure = True, page_failure or "schema"
            break
        chunk = nxt.get("content")
        if chunk is None:
            partial, partial_failure = True, "schema"
            break
        if not chunk:
            break
        content.extend(chunk)
        pages_read += 1
    absolute_rows = start_offset + len(content)
    terminal = (not content or len(content) < pages_read * page_size or
                (total is not None and absolute_rows >= int(total)))
    page_limited = (not terminal and pages_read >= max_pages and
                    max_pages_override is None)
    if total and absolute_rows < total and page_limited:
        logger.warning("smartrecruiters board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_smartrecruiters",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": absolute_rows,
                              "available": total, "max_pages": max_pages})
        if len(content) >= max_pages * page_size:
            partial, partial_failure = True, "capacity"

    jobs, archived = [], []
    for j in content:
        loc = j.get("location") or {}
        loc_str = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        title = j.get("name", "")
        exp_level = (j.get("experienceLevel") or {}).get("label", "")
        post_id = j.get("id")
        archived.append((j, {"title": title, "location": loc_str, "experience": exp_level}))
        jobs.append({"id": post_id, "title": title, "location": loc_str,
                     "structured_places": [loc] if loc else [],
                     "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}" if j.get("id") else "",
                     "job_type": (j.get("typeOfEmployment") or {}).get("label"),
                     "published": _epoch_or_iso(j.get("releasedDate")),
                     "source_posted_value": j.get("releasedDate"),
                     "publication_precision": precision_from_source_value(j.get("releasedDate")),
                     "publication_provenance": "smartrecruiters.releasedDate",
                     "experience_level": exp_level,
                     "_detail_spec": {"provider": "smartrecruiters", "slug": slug,
                                      "id": post_id, "experience_level": exp_level}})
    _archive_rows("sr", slug, _slug_to_name(slug), archived)
    return AtsFetchResult(
        _slug_to_name(slug), jobs, new_etag,
        "partial" if partial else "changed", partial_failure,
        metadata={"page_count": pages_read, "visited_rows": len(content),
                  "reported_total": int(total or 0),
                  "next_offset": None if terminal else absolute_rows,
                  "terminal": terminal})

def fetch_workable(slug, etag=None):
    # Workable API does not support ETag — always full fetch.
    d = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    name = d.get("name") or _slug_to_name(slug)
    _archive_rows("wk", slug, name, d["jobs"], lambda j: {
        "title": j.get("title"),
        "location": ", ".join(str(x) for x in [j.get("city"), j.get("country")] if x)})
    jobs = []
    for j in d["jobs"]:
        jobs.append({"id": j.get("shortcode") or j.get("id"), "title": j.get("title", ""),
                     "location": ", ".join(x for x in [j.get("city"), j.get("country")] if x),
                     "url": j.get("url") or j.get("application_url") or "",
                     "job_type": j.get("employment_type"), "published": _epoch_or_iso(j.get("published_on")),
                     "source_posted_value": j.get("published_on"),
                     "publication_precision": "day",
                     "publication_provenance": "workable.published_on",
                     "_detail_spec": {"provider": "workable", "slug": slug,
                                      "id": j.get("shortcode") or j.get("id")}})
    return name, jobs, None


def fetch_ats_detail(spec):
    """Fetch one mandatory detail after discovery/free gates have selected the listing."""
    provider = str((spec or {}).get("provider") or "")
    slug, ident = (spec or {}).get("slug"), (spec or {}).get("id")
    if not slug or ident is None:
        return None, "permanent"
    if provider == "greenhouse":
        data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{ident}")
        if data is None:
            return None, "retry"
        text = data.get("content") or ""
        _archive_rows("gh", slug, _slug_to_name(slug), [(data, {
            "title": data.get("title"),
            "location": (data.get("location") or {}).get("name"),
            "description": text})], kind="detail")
        experience = extract_experience_from_jd(text)
        return {"experience": experience, "experience_raw": experience,
                "experience_source": "jd_numeric" if experience else None,
                "role_evidence_raw": text, "role_evidence_source": "greenhouse_description",
                "structured_places": data.get("offices") or []}, "complete"
    if provider == "smartrecruiters":
        data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{ident}")
        if data is None:
            return None, "retry"
        sections = ((data.get("jobAd") or {}).get("sections") or {})
        parts = []
        for name in ("jobDescription", "responsibilities", "qualifications"):
            value = (sections.get(name) or {}).get("text") or ""
            if value:
                parts.append(value)
        text = "\n".join(parts)
        _archive_rows("sr", slug, _slug_to_name(slug), [(data, {
            "title": data.get("name"),
            "location": ", ".join(x for x in [
                (data.get("location") or {}).get("city"),
                (data.get("location") or {}).get("region"),
                (data.get("location") or {}).get("country")] if x),
            "experience": (data.get("experienceLevel") or {}).get("label"),
            "description": text})], kind="detail")
        jd_experience = extract_experience_from_jd(text)
        experience = jd_experience or smartrecruiters_exp(
            (spec or {}).get("experience_level"), "")
        return {"experience": experience, "experience_raw": experience,
                "experience_source": ("jd_numeric" if jd_experience else
                                      "board_label" if experience else None),
                "role_evidence_raw": text,
                "role_evidence_source": "smartrecruiters_description"}, "complete"
    if provider == "workable":
        data = _get_json(f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{ident}")
        if data is None:
            return None, "retry"
        text = data.get("description") or data.get("full_description") or ""
        _archive_rows("wk", slug, _slug_to_name(slug), [(data, {
            "title": data.get("title"),
            "location": ", ".join(x for x in [data.get("city"), data.get("country")] if x),
            "description": text})], kind="detail")
        experience = extract_experience_from_jd(text)
        return {"experience": experience, "experience_raw": experience,
                "experience_source": "jd_numeric" if experience else None,
                "role_evidence_raw": text, "role_evidence_source": "workable_description"}, "complete"
    if provider == "breezy":
        text = _get_text(f"https://{slug}.breezy.hr/p/{ident}", timeout=20)
        if text is None:
            return None, "retry"
        _archive_rows("bz", slug, _slug_to_name(slug), [(
            {"id": ident, "url": f"https://{slug}.breezy.hr/p/{ident}", "html": text},
            {"description": text})], kind="detail")
        # The public page is stable but tenants use different wrappers. Keep the most specific
        # description container when present; the v3 evidence extractor safely handles the
        # bounded page as a fallback and will return unavailable instead of employer prose.
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(text, "html.parser")
            node = (soup.select_one(".description") or
                    soup.select_one("[class*='job-description']") or
                    soup.select_one("article") or soup.select_one("main"))
            text = str(node) if node else text
        except Exception:
            pass
        experience = extract_experience_from_jd(text)
        return {"experience": experience, "experience_raw": experience,
                "experience_source": "jd_numeric" if experience else None,
                "role_evidence_raw": text,
                "role_evidence_source": "breezy_public_job_page"}, "complete"
    if provider == "icims":
        return _icims_detail(spec)
    if provider == "taleo":
        return _taleo_detail(spec)
    if provider == "oracle":
        # A different resource from the listing. The site number is not needed here either.
        data = _get_json(f"https://{slug}{_ORACLE_DETAIL_API}?onlyData=true&expand=all"
                         f"&finder=ById;Id=%22{urllib.parse.quote(str(ident), safe='')}%22",
                         timeout=30)
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None, "retry"
        if not items or not isinstance(items[0], dict):
            return None, "permanent"   # a removed requisition answers 200 with no items
        row = items[0]
        # CorporateDescriptionStr / OrganizationDescriptionStr are left out on purpose: they are
        # the same "about the company" text on every requisition, not this job's duties.
        text = "\n".join(str(row[key]) for key in _ORACLE_DESCRIPTION_FIELDS if row.get(key))
        _archive_rows("oc", slug, slug, [(row, {
            "title": row.get("Title"), "location": row.get("PrimaryLocation"),
            "description": text})], kind="detail")
        experience = extract_experience_from_jd(text)
        update = {"experience": experience, "experience_raw": experience,
                  "experience_source": "jd_numeric" if experience else None,
                  "role_evidence_raw": text, "role_evidence_source": "oracle_description"}
        # Only overwrite a list value with a detail value that is really there.
        for key, value in (("structured_places", _oracle_places(row)),
                           ("work_mode", _ORACLE_WORK_MODE.get(
                               str(row.get("WorkplaceTypeCode") or ""))),
                           ("job_type", row.get("JobSchedule"))):
            if value:
                update[key] = value
        return update, "complete"
    return None, "permanent"

def _bz_part(v):
    if isinstance(v, dict):
        return str(v.get("name") or "")
    return str(v) if v else ""

def fetch_breezy(slug, etag=None):
    d, new_etag, outcome, failure, retry_after_at = _get_text_with_etag(f"https://{slug}.breezy.hr/json", etag=etag)
    if outcome != "changed":
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, outcome, failure,
                              retry_after_at)
    if not isinstance(d, list):
        return AtsFetchResult(_slug_to_name(slug), [], new_etag, "failed", "schema")
    jobs, archived = [], []
    for j in d:
        loc = j.get("location") or {}
        if isinstance(loc, dict):
            loc_str = ", ".join(p for p in [_bz_part(loc.get("city")), _bz_part(loc.get("state")),
                                            _bz_part(loc.get("country"))] if p)
        else:
            loc_str = str(loc)
        jt = j.get("type")
        archived.append((j, {"title": j.get("name"), "location": loc_str}))
        jobs.append({"id": j.get("_id") or j.get("id"), "title": j.get("name", ""), "location": loc_str,
                     "structured_places": [loc] if isinstance(loc, dict) else [],
                     "work_mode": "remote" if (j.get("is_remote") or
                                                  str(j.get("remote_details") or "").strip()) else None,
                     "remote_scope": "global" if "no location" in str(j.get("remote_details") or "").lower() else None,
                     "url": _uniq_url(j.get("url"), j.get("_id"),
                                      lambda i: f"https://{slug}.breezy.hr/p/{i}"),
                     "job_type": jt.get("name") if isinstance(jt, dict) else jt,
                     "published": _epoch_or_iso(j.get("published_date")),
                     "source_posted_value": j.get("published_date"),
                     "publication_precision": precision_from_source_value(j.get("published_date")),
                     "publication_provenance": "breezy.published_date",
                     "_detail_spec": {"provider": "breezy", "slug": slug,
                                      "id": j.get("_id") or j.get("id")}})
    _archive_rows("bz", slug, _slug_to_name(slug), archived)
    return AtsFetchResult(_slug_to_name(slug), jobs, new_etag)

_KEKA_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

def fetch_keka(slug, etag=None):
    """Keka (Indian HRMS, small/mid India cos). 2-step: careers page has a portal
    GUID -> the embedjobs API returns rich jobs (publishedOn ISO, jobLocations w/ country).
    Keka API does not support ETag — always full fetch."""
    html = _get_text(f"https://{slug}.keka.com/careers/", timeout=15)
    if not html:
        return None
    m = _KEKA_GUID.search(html)
    if not m:
        return None
    d = _get_json(f"https://{slug}.keka.com/careers/api/embedjobs/default/active/{m.group(0)}")
    if d is None:
        return None            # transport/parse failure -> genuinely unhealthy
    raw = d if isinstance(d, list) else ((d or {}).get("data") or (d or {}).get("jobs") or [])
    _archive_rows("ke", slug, _slug_to_name(slug), raw, lambda j: {
        "title": j.get("title"),
        "location": ", ".join(filter(None, [
            str(x.get("city") or "") for x in (j.get("jobLocations") or [])
            if isinstance(x, dict)])),
        "description": j.get("description")})
    jobs = []
    for j in raw:
        if not isinstance(j, dict):
            continue
        locs = [x for x in (j.get("jobLocations") or []) if isinstance(x, dict)]
        loc_str = ", ".join(filter(None, [locs[0].get("city"), locs[0].get("state"),
                                          locs[0].get("countryName")])) if locs else ""
        jobs.append({"id": j.get("id"), "title": j.get("title", ""), "location": loc_str,
                     "structured_places": locs,
                     "url": _uniq_url(None, j.get("id"),
                                      lambda i: f"https://{slug}.keka.com/careers/jobdetails/{i}"),
                     "job_type": j.get("jobType"), "published": _epoch_or_iso(j.get("publishedOn")),
                     "source_posted_value": j.get("publishedOn"),
                     "publication_precision": precision_from_source_value(j.get("publishedOn")), "publication_provenance": "keka.publishedOn",
                     "role_evidence_raw": j.get("description") or "",
                     "role_evidence_source": "keka_description"})
    return _slug_to_name(slug), jobs, None

def _post_json_body(url, payload, timeout=15):
    try:
        from src.dispatch.request_gate import before_request
        before_request()
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"User-Agent": UA, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return json.loads(_read_bounded(r).decode("utf-8", "replace")) if r.status == 200 else None
    except Exception:
        return None

_ZOHO_DMY = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")

def _zoho_date_order(rows):
    """Decide DD/MM vs MM/DD for THIS tenant from its own data.

    Zoho's `Date_Opened` is a bare "03/19/2024" with no locale marker, and the tenant
    locale genuinely varies (the one live sample checked was MM/DD, despite the old code
    commenting "India tends DD/MM"). Trying DD/MM blindly first is only safe when the day
    is >12 -- an invalid month makes it fall through. When BOTH parts are <=12 both formats
    parse and the wrong one wins silently, mis-dating by up to ~11 months ("01/07/2026" is
    7 Jan under DD/MM but 1 Jul under MM/DD). A job read as months old is dropped by the
    delivery freshness gate and never delivered -- the same failure mode as the Ashby
    `publishedAt` bug, just probabilistic instead of total.

    So: scan the WHOLE board for one unambiguous date (a part >12 can only be the day) and
    let it pin the order for every row. If the board is entirely ambiguous, return no order:
    inventing DD/MM or MM/DD can move a posting by months and silently make it deliverable.
    """
    for r in rows:
        if not isinstance(r, dict):
            continue
        m = _ZOHO_DMY.match(str(r.get("Date_Opened") or ""))
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12 and b <= 12:
            return ("%d/%m/%Y", "%m/%d/%Y")   # first part must be the day -> DD/MM tenant
        if b > 12 and a <= 12:
            return ("%m/%d/%Y", "%d/%m/%Y")   # second part must be the day -> MM/DD tenant
    return None

def _zoho_date(v, order=None):
    for fmt in order or ():
        try:
            return datetime.strptime(str(v), fmt).replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return None

def fetch_zoho(slug, etag=None):
    """Zoho Recruit (huge among Indian SMBs) — public career API, no auth.
    Zoho API does not support ETag — always full fetch.

    `$url` is present on every posting observed live, but when it is absent the old
    fallback was a bare careers page — identical for every job on the board, which
    collapsed the whole board to one posting (see _uniq_url). `id` is always present and
    yields a real per-job permalink."""
    d = _get_json(f"https://{slug}.zohorecruit.com/recruit/v2/public/Job_Openings"
                  f"?pagename=Careers&source=CareerSite&extra_fields=%5B%22Date_Opened%22%5D")
    if d is None:
        return None            # transport/parse failure -> genuinely unhealthy
    raw = ((d.get("data") if isinstance(d, dict) else None) or [])
    _archive_rows("zr", slug, _slug_to_name(slug), raw, lambda j: {
        "title": j.get("Posting_Title") or j.get("Job_Opening_Name"),
        "location": ", ".join(str(x) for x in [j.get("City"), j.get("State"), j.get("Country")]
                              if x),
        "experience": j.get("Work_Experience"),
        "description": j.get("Job_Description")})
    order = _zoho_date_order(raw)
    jobs = []
    for j in raw:
        if not isinstance(j, dict):
            continue
        loc = ", ".join(filter(None, [j.get("City"), j.get("State"), j.get("Country")]))
        jobs.append({"id": j.get("id"), "title": j.get("Posting_Title") or j.get("Job_Opening_Name", ""), "location": loc,
                     "structured_places": [{"city": j.get("City"), "state": j.get("State"),
                                            "country": j.get("Country")}],
                     "url": _uniq_url(j.get("$url"), j.get("id"),
                                      lambda i: f"https://{slug}.zohorecruit.com/jobs/Careers/{i}"),
                     "job_type": j.get("Job_Type"),
                     "published": _zoho_date(j.get("Date_Opened"), order),
                     "source_posted_value": j.get("Date_Opened"),
                     "publication_precision": "day", "publication_provenance": "zoho.Date_Opened",
                     "role_evidence_raw": j.get("Job_Description") or "",
                     "role_evidence_source": "zoho_job_description"})
    return _slug_to_name(slug), jobs, None

def fetch_greythr(slug, etag=None):
    """greytHR Recruit (Indian HRMS) — public POST career API. India-native, so no
    location names (they're IDs) -> label India; the API's created_at is a real date.
    greytHR API does not support ETag — always full fetch."""
    d = _post_json_body(f"https://{slug}.greythr.com/hire/api/career/published_jobs/", {})
    if d is None:
        return None            # transport/parse failure -> genuinely unhealthy
    raw = [j for j in ((d.get("data") if isinstance(d, dict) else None) or [])
           if isinstance(j, dict)]
    _archive_rows("gt", slug, _slug_to_name(slug), raw, lambda j: {
        "title": j.get("title"), "description": j.get("description")})
    jobs = [{"id": j.get("id") or j.get("slug"), "title": j.get("title", ""), "location": None,
             "url": _uniq_url(None, j.get("slug") or j.get("id"),
                              lambda i: f"https://{slug}.greythr.com/hire/jobs/{i}"),
             "job_type": j.get("job_type"),
             "published": _epoch_or_iso(j.get("published_on_career_page")),
             "source_posted_value": j.get("published_on_career_page"),
             "publication_precision": precision_from_source_value(j.get("published_on_career_page")),
             "publication_provenance": "greythr.published_on_career_page",
             "india_context": True,
             "role_evidence_raw": j.get("description") or "",
             "role_evidence_source": "greythr_description"} for j in raw]
    return _slug_to_name(slug), jobs, None

# Elasticsearch sorts documents missing the sort field to Long.MIN_VALUE; it means
# "no value", not "epoch -292 million years".
_ES_NULL_SORT = -(2 ** 63) + 1


def fetch_zappyhire(slug, etag=None, *, now=None):
    """Zappyhire (small Ernakulam ATS, India). Public jobsearch API.
    Zappyhire API does not support ETag — always full fetch.

    PAGINATED. The old call was a single literal `?page=1&page_size=50` with no loop, so
    any board with >50 postings was silently truncated. No live Zappyhire tenant was
    reachable when this was written (0 of ~100 candidate slugs resolved), so the response's
    total-count field name is UNVERIFIED — the loop therefore terminates on observable
    facts only: a short page, an empty page, no new ids, or the page cap. It never trusts a
    count field it cannot confirm exists."""
    from src.config import Config
    page_size = 50
    max_pages = max(1, getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30))
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    floor_ms = int((current.astimezone(timezone.utc) - timedelta(hours=30)).timestamp() * 1000)
    jobs, seen_ids, truncated, reached = [], set(), False, False
    complete, stop_reason, previous_ms = True, None, None
    frontier_ms, frontier_id = None, None
    for page in range(1, max_pages + 1):
        d = _get_json(f"https://{slug}.zappyhire-multitenant-be-prod.zappyhire.com"
                      f"/api/jobs/jobsearch/?page={page}&page_size={page_size}")
        if page == 1:
            if d is None:
                return None        # transport/parse failure on page 1 -> genuinely unhealthy
            reached = True         # the board answered; zero hits just means zero openings
        if d is None:
            complete, stop_reason = False, "page_failed"
            break
        results = (d or {}).get("results") if isinstance(d, dict) else None
        hits = results.get("hits") if isinstance(results, dict) else None
        if hits is None:
            complete, stop_reason = False, "schema_failed"
            break
        if not hits:
            stop_reason = "clean_eof"
            break
        _archive_rows("zp", slug, _slug_to_name(slug), hits, lambda h: {
            key: (h.get("_source") or {}).get(key) for key in ("title", "location", "description")})
        new_on_page = 0
        boundary_seen = null_tail = order_inversion = False
        for h in hits:
            if not isinstance(h, dict):
                continue
            src = h.get("_source") or {}
            jid = src.get("job")
            if jid is not None and jid in seen_ids:
                continue          # API ignored `page` and replayed page 1 -> stop below
            if jid is not None:
                seen_ids.add(jid)
            new_on_page += 1
            # Route through _epoch_or_iso rather than a blind /1000: it normalizes by
            # MAGNITUDE, so if this sort key ever arrives in seconds instead of millis the
            # date doesn't silently land in 1970 and get dropped by the freshness gate.
            # (Live data is currently millis; this keeps it consistent with every other
            # fetcher, all of which already go through the same helper.)
            # The backend is Elasticsearch, which emits Long.MIN_VALUE as the sort value for
            # a document that has NO value for the sort field -- 73 of 810 postings on one
            # live board. Rejecting it explicitly beats relying on the epoch conversion to
            # throw: same answer (published=None, never a faked date), stated on purpose.
            sort = h.get("sort") or []
            raw_sort = sort[0] if sort and isinstance(sort[0], (int, float)) else None
            real_ms = int(raw_sort) if raw_sort is not None and raw_sort > _ES_NULL_SORT else None
            if real_ms is None:
                null_tail = True
                continue
            # The live API uses milliseconds, but fixtures and defensive parsing also accept
            # seconds. Ordering, floor comparison and the persisted frontier must share one
            # millisecond unit; otherwise a valid seconds timestamp looks 1,000x too old.
            if abs(real_ms) < 100_000_000_000:
                real_ms *= 1000
            if previous_ms is not None and real_ms > previous_ms:
                order_inversion = True
            previous_ms = real_ms
            if null_tail:
                order_inversion = True
            if real_ms < floor_ms:
                boundary_seen = True
                continue
            if boundary_seen:
                order_inversion = True
            pub = _epoch_or_iso(real_ms)
            if frontier_ms is None or real_ms > frontier_ms:
                frontier_ms, frontier_id = real_ms, str(jid) if jid is not None else None
            jobs.append({"id": jid, "title": src.get("title", ""), "location": src.get("location") or "",
                         "url": _uniq_url(None, jid,
                                          lambda i: f"https://recruitcareers.zappyhire.com/{slug}?job={i}"),
                         "job_type": src.get("job_type"), "published": pub,
                         "source_posted_value": raw_sort,
                         "publication_precision": precision_from_source_value(raw_sort),
                         "publication_provenance": "zappyhire.sort_timestamp",
                         "role_evidence_source": "zappyhire_title_only",
                         "role_evidence_unavailable_reason": title_only_reason("zappyhire")})
        if order_inversion:
            complete, stop_reason = False, "order_inversion"
            break
        if null_tail:
            stop_reason = "null_tail"
            break
        if boundary_seen:
            stop_reason = "useful_window_floor"
            break
        if new_on_page == 0:
            complete, stop_reason = False, "repeated_page"
            break
        if len(hits) < page_size:
            stop_reason = "short_page"
            break
        if page == max_pages:
            truncated = True
            complete, stop_reason = False, "cap_before_floor"
    if truncated:
        logger.warning("zappyhire board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_zappyhire",
                              "event_category": "source", "status": "truncated",
                              "board_slug": slug[:80], "fetched": len(jobs),
                              "max_pages": max_pages})
    if not reached:
        return None
    outcome = ("partial" if not complete else "empty" if not jobs else "changed")
    return AtsFetchResult(
        _slug_to_name(slug), jobs, None, outcome=outcome,
        failure_kind="transient" if not complete else None,
        metadata={"zappy_frontier_ms": frontier_ms, "zappy_frontier_id": frontier_id,
                  "frontier_complete": complete, "stop_reason": stop_reason,
                  "scan_floor_ms": floor_ms},
    )

_ORACLE_API = "/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
_ORACLE_DETAIL_API = "/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
_ORACLE_PAGE_SIZE = 200     # the API's maximum: limit=500 still returns 200 rows (~350 KB)
_ORACLE_WORK_MODE = {"ORA_ON_SITE": "onsite", "ORA_HYBRID": "hybrid", "ORA_REMOTE": "remote"}
_ORACLE_DESCRIPTION_FIELDS = ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                              "ExternalQualificationsStr", "ShortDescriptionStr")


def _oracle_places(row):
    """Primary and secondary locations of one requisition, with Oracle's ISO country codes."""
    places = []
    if row.get("PrimaryLocation") or row.get("PrimaryLocationCountry"):
        places.append({"name": str(row.get("PrimaryLocation") or "").strip(),
                       "country_code": row.get("PrimaryLocationCountry")})
    for item in row.get("secondaryLocations") or []:
        if isinstance(item, dict) and (item.get("Name") or item.get("CountryCode")):
            places.append({"name": str(item.get("Name") or "").strip(),
                           "country_code": item.get("CountryCode")})
    return places


def fetch_oracle(slug, etag=None, *, start_offset=0, max_pages_override=None,
                 known_total=None):
    """Oracle Recruiting Cloud (ORC) public requisitions API. `slug` is the tenant HOST
    (`jpmc.fa.oraclecloud.com`), because ORC has no vendor host with a tenant path.

    Measured 2026-10-02 on three live tenants (Oracle, JPMorgan Chase, EXL):

    * ONE HOST IS ONE BOARD. The listing ignores `siteNumber`: no site, a retired site and a
      site that does not exist all return the same rows and the same total. A career site
      controls branding only, so it is not part of the board identity.
    * NO CONDITIONAL REQUESTS. The listing and the detail send no ETag and no Last-Modified, and
      answer If-None-Match / If-Modified-Since with a full 200. Always a full fetch.
    * `location=India` IS THE SERVER-SIDE SCOPE. It returned exactly the India rows on all three
      tenants (18, 324 and 2,234 rows; every row had country `IN`), and a full unscoped walk
      found no India row that the scope missed. A name the tenant does not know is ignored and
      returns the whole board, so the scope can cost requests but never jobs.
      Do NOT resolve `selectedLocationsFacet` from the facet list instead: that list holds only
      the most common locations, so it has no India entry on a tenant where India is small.
      Do NOT use `keyword=India`: it is a full-text search and returns foreign postings.
    * PAGED. 200 rows per request, `offset` pages are disjoint, and `TotalJobsCount` is sent
      on every page. One board had 2,234 India rows (12 pages), so the walk never stops at a
      fixed depth. The count can differ from the rows by one, and it is 0 on a page past the
      end, so a short or empty page also ends the walk.
    * THE LISTING HAS NO DESCRIPTION AND ONLY A DATE. `PostedDate` is a calendar date and the
      description fields are empty in every list row. The detail response has both, so each
      row carries a `_detail_spec` (see `fetch_ats_detail`).
    * `expand=requisitionList...` IS REQUIRED. Without it the response is a valid 200 with no
      `requisitionList` key. A board with no openings still sends the key, with an empty list.
    """
    from src.config import Config
    host = str(slug or "").strip().lower()
    location = (getattr(Config, "ATS_OC_LOCATION", "India") or "").strip()
    scope = f",location={urllib.parse.quote(location, safe='')}" if location else ""
    max_pages = max(1, (max_pages_override if max_pages_override is not None else
                        getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30)))
    start_offset = max(0, int(start_offset or 0))
    # Oracle's finder is `name;key=value,key=value` in ONE query parameter. The `;`, `,` and
    # `=` must stay literal: Oracle rejects the finder when they are percent-encoded.
    base = (f"https://{host}{_ORACLE_API}?onlyData=true"
            "&expand=requisitionList.secondaryLocations"
            f"&finder=findReqs;limit={_ORACLE_PAGE_SIZE},sortBy=POSTING_DATES_DESC{scope}")
    content, seen_ids, total = [], set(), known_total
    pages_read, terminal, partial, partial_failure = 0, False, False, None
    for page in range(max_pages):
        d, _, outcome, failure, retry_after_at = _get_text_with_etag(
            f"{base},offset={start_offset + page * _ORACLE_PAGE_SIZE}", timeout=30)
        head = None
        if outcome == "changed":
            items = d.get("items") if isinstance(d, dict) else None
            head = items[0] if items and isinstance(items[0], dict) else None
            if head is None or not isinstance(head.get("requisitionList"), list):
                outcome, failure = "failed", "schema"
        if outcome != "changed":
            if not pages_read:
                return AtsFetchResult("", [], None, outcome, failure, retry_after_at)
            partial, partial_failure = True, failure or "schema"
            break
        page_rows = [r for r in head["requisitionList"] if isinstance(r, dict)]
        pages_read += 1
        reported = head.get("TotalJobsCount")
        if isinstance(reported, (int, float)) and reported > 0:
            total = int(reported)
        # The archive company is the host: the fetcher does not know the catalog name.
        _archive_rows("oc", host, host, page_rows, lambda r: {
            "title": r.get("Title"), "location": r.get("PrimaryLocation"),
            "description": r.get("ShortDescriptionStr")})
        fresh = [r for r in page_rows if str(r.get("Id") or "") not in seen_ids]
        if page_rows and not fresh:
            partial, partial_failure = True, "schema"     # the API replayed a page
            break
        seen_ids.update(str(r.get("Id") or "") for r in fresh)
        content.extend(fresh)
        absolute_rows = start_offset + pages_read * _ORACLE_PAGE_SIZE
        if (len(page_rows) < _ORACLE_PAGE_SIZE or
                (total is not None and absolute_rows >= int(total))):
            terminal = True
            break
    if not terminal and not partial and max_pages_override is None:
        logger.warning("oracle board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_oracle",
                              "event_category": "source", "status": "truncated",
                              "board_slug": host[:80], "fetched": len(content),
                              "available": total, "max_pages": max_pages})
        partial, partial_failure = True, "capacity"

    jobs = []
    for r in content:
        rid = r.get("Id")
        jobs.append({"id": rid, "title": str(r.get("Title") or "").strip(),
                     "location": str(r.get("PrimaryLocation") or "").strip(),
                     "structured_places": _oracle_places(r),
                     "work_mode": _ORACLE_WORK_MODE.get(str(r.get("WorkplaceTypeCode") or "")),
                     # No site in the URL: Oracle redirects this form to the tenant's ACTIVE
                     # career site, so the link stays right when a tenant replaces its site.
                     "url": _uniq_url(None, rid, lambda i: (
                         f"https://{host}/hcmUI/CandidateExperience/en/job/{i}")),
                     "job_type": r.get("JobType"),
                     "published": _epoch_or_iso(r.get("PostedDate")),
                     "source_posted_value": r.get("PostedDate"),
                     "publication_precision": "day",
                     "publication_provenance": "oracle.PostedDate",
                     "_detail_spec": {"provider": "oracle", "slug": host, "id": rid}})
    # Company "" lets the adapter use the catalog's company_name: a host is not a company name.
    return AtsFetchResult(
        "", jobs, None, "partial" if partial else "changed", partial_failure,
        metadata={"page_count": pages_read, "visited_rows": len(content),
                  "reported_total": int(total or 0),
                  "next_offset": (None if terminal else
                                  start_offset + pages_read * _ORACLE_PAGE_SIZE),
                  "terminal": terminal})


_ICIMS_PROFILE = "chrome124"    # see fetch_icims: the vendor checks the TLS handshake
# A card ends where the next one or the pager starts. Not at `</li>`: the teaser inside a card
# can hold its own list, and cutting there loses the location that follows it.
_ICIMS_CARD = re.compile(
    r'<li class="iCIMS_JobCardItem[^"]*">(.*?)'
    r'(?=<li class="iCIMS_JobCardItem|<div[^>]*class="[^"]*iCIMS_Paging|\Z)', re.S)
_ICIMS_ANCHOR = re.compile(
    r'<a\s+href="([^"]+)"[^>]*class="iCIMS_Anchor"[^>]*>.*?<h3[^>]*>(.*?)</h3>', re.S)
# A card field is written in one of two shapes, and which one a tenant's theme uses for a
# field is not predictable. Both carry the label, so both are read into one {label: value}.
_ICIMS_HEADER_FIELD = re.compile(
    r'field-label">([^<]*)</span>\s*<span([^>]*)>(.*?)</span>', re.S)
_ICIMS_TAG_FIELD = re.compile(
    r'<dt class="iCIMS_JobHeaderField">(.*?)</dt>\s*<dd class="iCIMS_JobHeaderData">(.*?)</dd>',
    re.S)
_ICIMS_PAGES = re.compile(r"Page\s*(?:<[^>]+>\s*)*\d+\s*(?:<[^>]+>\s*)*of\s*(?:<[^>]+>\s*)*(\d+)")
_ICIMS_SITE_NAME = re.compile(r"<title>[^<]*?Job Listings at\s+([^<]*?)\s*</title>", re.I)
_ICIMS_JOB_ID = re.compile(r"/jobs/(\d+)/")
_ICIMS_STALE_LABEL = re.compile(
    r"\b(?:[3-9]|\d{2,})\s+days?\s+ago\b|\b(?:weeks?|months?|years?)\s+ago\b", re.I)
_LD_JSON = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S)
# iCIMS writes a location as hyphen-separated codes, sometimes behind a super-region:
# "US-OH-Dayton", "APJ-IN-TG-Hyderabad", "IN-Remote", "MY-Kuala Lumpur-Kuala Lumpur".
_ICIMS_REGIONS = frozenset({"apj", "apac", "emea", "amer", "amers", "latam", "na", "anz", "eu"})
# What iCIMS writes into an address part it has no value for. These are not places.
_ICIMS_PLACEHOLDERS = frozenset({"UNAVAILABLE", "N/A", "NA", "NONE", "-", "TBD"})
_ICIMS_AFFIXES = ("uscareers-", "careers-", "career-", "jobs-", "job-",
                  "-careers", "-career", "-jobs")


def _icims_fields(card):
    """{label in lower case: (visible text, title attribute)} for every field of one card."""
    fields = {}
    for label, attrs, value in _ICIMS_HEADER_FIELD.findall(card):
        title = re.search(r'title="([^"]*)"', attrs)
        fields[_strip_tags(label).lower()] = (_strip_tags(value),
                                              unescape(title.group(1)) if title else "")
    for label, value in _ICIMS_TAG_FIELD.findall(card):
        fields.setdefault(_strip_tags(label).lower(), (_strip_tags(value), ""))
    return fields


def _icims_field(fields, *suffixes):
    """The first field whose label ends with one of `suffixes` ("Job Post Information* :
    Posted Date" ends with "posted date")."""
    for label, value in fields.items():
        if label.endswith(suffixes):
            return value
    return ("", "")


def _icims_location(fields):
    """The location text of a card, whatever the tenant's theme calls it.

    Measured on 12 tenants: the label is "Location" or "Job Locations" on most. One tenant
    splits it into "Location : City" and "Location : State/Province (Full Name)", and two have
    no location label at all ("Metro Area", "Address"). So an exact label is tried first, then
    every label that starts with "location"; a card with neither has no location text.
    """
    exact = _icims_field(fields, "location", "locations")[0]
    if exact:
        return exact
    return ", ".join(value for label, (value, _title) in fields.items()
                     if label.startswith("location") and value)


def _icims_places(raw):
    """One structured place per location of a card, with the country read by POSITION.

    The country code is the first segment, or the second behind a super-region. Position is
    what tells `APJ-IN-Remote` (India) from `US-IN-Indianapolis` (Indiana), so the country is
    decided here, where the format is known, and never by looking for `IN` in the text.
    A value that is not in the code format is passed on as plain text.

    A two-part code is ambiguous: `IN-Bangalore` is India on one tenant and `IN-Fort Wayne` is
    Indiana on another. It is read as a country here, which can only cost one detail request:
    the job page's own `addressCountry` replaces this reading before a job is stored.
    """
    places = []
    for part in str(raw or "").split("|"):
        part = part.strip()
        segments = [s.strip() for s in part.split("-") if s.strip()]
        if len(segments) > 1 and segments[0].lower() in _ICIMS_REGIONS:
            segments = segments[1:]
        if len(segments) > 1 and re.fullmatch(r"[A-Za-z]{2}", segments[0]):
            places.append({"name": "-".join(segments[2:]) or segments[-1],
                           "country_code": segments[0].upper()})
        elif part:
            places.append({"name": part})
    return places


def _icims_company(slug):
    """`careers-quest` -> `Quest`: the name to use when the page states none."""
    name = str(slug or "").strip().lower()
    for affix in _ICIMS_AFFIXES:
        if affix.startswith("-") and name.endswith(affix):
            name = name[:-len(affix)] or name
            break
        if not affix.startswith("-") and name.startswith(affix):
            name = name[len(affix):] or name
            break
    return _slug_to_name(name)


def _icims_url(href, *, in_iframe):
    """The job page URL with or without `in_iframe=1`. The page a person opens has no such
    parameter; the JSON-LD block is only in the page that has it."""
    parts = urllib.parse.urlsplit(unescape(str(href or "").strip()))
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if k != "in_iframe"]
    if in_iframe:
        query.append(("in_iframe", "1"))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def fetch_icims(slug, etag=None, *, start_offset=0, max_pages_override=None,
                known_total=None):
    """iCIMS career site. `slug` is the subdomain label (`careers-quest`). The offset of this
    paged fetcher is the PAGE NUMBER, because that is what iCIMS pages by (`pr=N`).

    Measured 2026-10-03 on live tenants:

    * A BROWSER TLS HANDSHAKE IS REQUIRED. `urllib` gets `405 Human Verification` with any
      User-Agent. curl_cffi as chrome120, 124, 131, 136, safari17 or firefox133 gets 200; as
      chrome110 or edge101 it gets 405.
    * NO CONDITIONAL REQUESTS. No ETag or Last-Modified, and `Cache-Control: no-store`.
    * `searchLocation=India` IS A COUNTRY FILTER. It returned exactly the India rows of a
      tenant that has them, and nothing on a tenant whose only "IN" is `US-IN-Indianapolis`.
      Do NOT use `searchKeyword=India`: it is a text search and returns the Indianapolis rows.
    * THE CARD IS THEME-CONFIGURED. The label of a field is mostly stable, its place in the
      markup is not, and some tenants have no location label at all. Fields are read by label,
      in both shapes the themes use. Under the country scope a row with no readable location
      is still an India row by the vendor's own filter (`india_context`), so a theme can never
      drop a whole board. The job page's address then replaces that context.
    * THE CARD HAS NO RELIABLE DATE. Some tenants show a posted date, in a format that
      depends on the tenant. The job page has an ISO `datePosted` in its JSON-LD block, next
      to the description. So every India row carries a `_detail_spec` with
      `date_from_detail`, and a label such as "3 weeks ago" becomes a `stale_hint` that saves
      the request for a row that is clearly old. See `_icims_posted` for the tenants whose
      `datePosted` is not a date at all.
    * PAGE SIZE IS PER TENANT (20 or 50) and the pager states the page count.
    """
    from src.config import Config
    location = (getattr(Config, "ATS_IC_LOCATION", "India") or "").strip()
    scope = f"&searchLocation={urllib.parse.quote(location, safe='')}" if location else ""
    max_pages = max(1, (max_pages_override if max_pages_override is not None else
                        getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30)))
    start_page = max(0, int(start_offset or 0))
    base = f"https://{slug}.icims.com/jobs/search?ss=1&in_iframe=1{scope}"
    company = _icims_company(slug)
    cards, seen_ids, page_count = [], set(), None
    pages_read, terminal, partial, partial_failure = 0, False, False, None
    for page in range(start_page, start_page + max_pages):
        text, outcome, failure, retry_after_at = _get_text_as_browser(
            f"{base}&pr={page}", profile=_ICIMS_PROFILE)
        rows = []
        if outcome == "changed":
            for card in _ICIMS_CARD.findall(text):
                anchor = _ICIMS_ANCHOR.search(card)
                job_id = _ICIMS_JOB_ID.search(anchor.group(1)) if anchor else None
                rows.append({"id": job_id.group(1) if job_id else None,
                             "href": anchor.group(1) if anchor else "",
                             "title": _strip_tags(anchor.group(2)) if anchor else "",
                             "fields": _icims_fields(card), "html": card})
            # Two answers that are a 200 and still not a readable listing: a page with no
            # iCIMS markup at all, and cards from which no job id can be read. Neither may be
            # recorded as an empty board.
            if "iCIMS_" not in text or (rows and not any(row["id"] for row in rows)):
                outcome, failure = "failed", "schema"
        if outcome != "changed":
            if not pages_read:
                return AtsFetchResult(company, [], None, outcome, failure, retry_after_at)
            partial, partial_failure = True, failure or "schema"
            break
        pages_read += 1
        name = _ICIMS_SITE_NAME.search(text)
        if name:
            company = _strip_tags(name.group(1)) or company
        stated = _ICIMS_PAGES.search(text)
        if stated:
            page_count = int(stated.group(1))
        _archive_rows("ic", slug, company, [
            ({"id": row["id"], "url": _icims_url(row["href"], in_iframe=False),
              "html": row["html"]},
             {"title": row["title"],
              "location": _icims_location(row["fields"]),
              "description": _strip_tags(row["html"])}) for row in rows])
        fresh = [row for row in rows if row["id"] not in seen_ids]
        if rows and not fresh:
            partial, partial_failure = True, "schema"     # the site replayed a page
            break
        seen_ids.update(row["id"] for row in fresh)
        cards.extend(fresh)
        # The pager ends the walk. A page with cards and no pager is followed by one more
        # request, which comes back empty; that costs a request and never a row.
        if not rows or (stated and page + 1 >= page_count):
            terminal = True
            break
    if not terminal and not partial and max_pages_override is None:
        logger.warning("icims board hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_icims",
                              "event_category": "source", "status": "truncated",
                              "board_slug": str(slug)[:80], "fetched": len(cards),
                              "pages": page_count, "max_pages": max_pages})
        partial, partial_failure = True, "capacity"

    jobs = []
    for row in cards:
        raw_location = _icims_location(row["fields"])
        label, stamp = _icims_field(row["fields"], "posted date")
        href = row["href"]
        jobs.append({"id": row["id"], "title": row["title"], "location": raw_location,
                     "structured_places": _icims_places(raw_location),
                     # The row came back under the vendor's country filter.
                     "india_context": bool(scope),
                     "url": _icims_url(href, in_iframe=False) if row["id"] else "",
                     "job_type": _icims_field(row["fields"], "position type")[0] or None,
                     # The clock is the job page's `datePosted`; see the docstring.
                     "published": None, "source_posted_value": stamp or None,
                     "publication_precision": "day",
                     "publication_provenance": "icims.jsonld.datePosted",
                     "_detail_spec": {"provider": "icims", "slug": slug, "id": row["id"],
                                      "url": _icims_url(href, in_iframe=True),
                                      "date_from_detail": True,
                                      "stale_hint": bool(_ICIMS_STALE_LABEL.search(label))}})
    return AtsFetchResult(
        company, jobs, None, "partial" if partial else "changed", partial_failure,
        metadata={"page_count": pages_read, "visited_rows": len(cards), "reported_total": 0,
                  "next_offset": None if terminal else start_page + pages_read,
                  "terminal": terminal})


def _icims_posting(page):
    """The `JobPosting` JSON-LD object of a job page, or None."""
    for block in _LD_JSON.findall(page or ""):
        try:
            data = json.loads(block.strip())
        except Exception:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return data
    return None


def _icims_posted(posting, *, now=None):
    """`datePosted` of a job page, or None when iCIMS generated the value.

    A tenant that hides its posted date still gets a `datePosted` in the JSON-LD block: the
    time of the request minus exactly two years. Measured 2026-10-03: two requests four
    seconds apart returned values four seconds apart. A real value is a calendar date
    (`...T04:00:00.000Z`). A generated value is not a posting date and must not become one.

    `validThrough` does not tell the two apart: a real one is the next anniversary of the
    posting date, which is one, two or more years after it.
    """
    posted = _epoch_or_iso(posting.get("datePosted"))
    if posted is None:
        return None
    now = now or datetime.now(timezone.utc)
    try:
        two_years_on = posted.replace(year=posted.year + 2)
    except ValueError:                   # 29 February
        two_years_on = posted + timedelta(days=730)
    if abs(now - two_years_on) < timedelta(minutes=10):
        return None
    return posted


def _icims_detail(spec):
    """(update, status) for one iCIMS job page. See `fetch_ats_detail`."""
    slug, url = spec.get("slug"), spec.get("url")
    if not url:
        return None, "permanent"
    page, outcome, failure, _retry_after_at = _get_text_as_browser(url, profile=_ICIMS_PROFILE)
    if outcome != "changed":
        return None, "permanent" if failure == "absent" else "retry"
    posting = _icims_posting(page)
    if posting is None:
        return None, "permanent"        # the page answered and it is not a job posting
    text = str(posting.get("description") or "")
    places = []
    locations = posting.get("jobLocation")
    for item in locations if isinstance(locations, list) else [locations]:
        address = item.get("address") if isinstance(item, dict) else None
        if not isinstance(address, dict):
            continue
        parts = {key: str(address.get(key) or "").strip()
                 for key in ("addressLocality", "addressRegion", "addressCountry")}
        parts = {key: "" if value.upper() in _ICIMS_PLACEHOLDERS else value
                 for key, value in parts.items()}
        if any(parts.values()):
            places.append({"name": parts["addressLocality"], "region": parts["addressRegion"],
                           "country_code": parts["addressCountry"]})
    _archive_rows("ic", slug, slug, [(posting, {
        "title": posting.get("title"),
        "location": ", ".join(p["name"] for p in places if p["name"]),
        "description": text})], kind="detail")
    experience = extract_experience_from_jd(text)
    published = _icims_posted(posting)
    update = {"experience": experience, "experience_raw": experience,
              "experience_source": "jd_numeric" if experience else None,
              "role_evidence_raw": text, "role_evidence_source": "icims_description",
              "published": published,
              "source_posted_value": posting.get("datePosted") if published else None}
    if places:
        # The job page's own address is the location truth. It replaces both the reading of
        # the card and the "vendor filter said India" context of the list stage.
        update["structured_places"] = places
        if any(place["country_code"] for place in places):
            update["india_context"] = False
    if (posting.get("jobLocationType") == "TELECOMMUTE" or
            any(p["name"].lower() == "remote" for p in places)):
        update["work_mode"] = "remote"
    return update, "complete"


_TALEO_PORTAL = re.compile(r'portal["\'=: ]+(\d{6,})')
_TALEO_TITLE = re.compile(r"<title>\s*(.*?)\s*</title>", re.S | re.I)
_TALEO_DATE = re.compile(r"^([A-Z][a-z]{2} \d{1,2}, \d{4})\b")
_TALEO_FIELDS = re.compile(
    r"api\.fillList\('requisitionDescriptionInterface', 'descRequisition', \[(.*?)\]\);", re.S)
_TALEO_FIELD = re.compile(r"'((?:[^'\\]|\\.)*)'")
# Taleo renders the date column in the timezone the CLIENT names in this header, and answers
# `500 An Error Occurred in TEE` without it. UTC makes the rendered date the UTC calendar date.
_TALEO_HEADERS = {"tz": "GMT+00:00"}
_TALEO_PAGE_TRIES = 4             # requests for one page before it fails as `transient`
_TALEO_GENERIC_TITLES = frozenset({"job search", "career section", "careers", "search jobs",
                                   "job board", "jobs"})
_taleo_sites = {}                 # slug -> {"portal": str, "company": str, "facet": {name: id}}
_taleo_lock = threading.Lock()


def _taleo_body(page, facet_id=None):
    """The search body. The filter lists must all be present: Taleo rejects a body that names
    a sort or a filter without them."""
    return {"multilineEnabled": False,
            "sortingSelection": {"sortBySelectionParam": "3", "ascendingSortingOrder": "false"},
            "fieldData": {"fields": {"KEYWORD": "", "LOCATION": ""}, "valid": True},
            "filterSelectionParam": {"searchFilterSelections": [
                {"id": "POSTING_DATE", "selectedValues": []},
                {"id": "LOCATION", "selectedValues": [str(facet_id)] if facet_id else []},
                {"id": "JOB_FIELD", "selectedValues": []}]},
            "pageNo": int(page)}


def _taleo_date(value):
    """`Oct 2, 2026` (also the head of `Oct 2, 2026, 4:49:33 PM`) -> a UTC date, or None."""
    match = _TALEO_DATE.match(str(value or "").strip())
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%b %d, %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _taleo_places(raw):
    """Structured places from Taleo location codes.

    The code is `Country-Region-City`, and the country is written three ways by different
    zones: `IN-MH-Pune`, `IND-MM-Mumbai` and `United States-Florida-Miami`. A value that is not
    a code (`Aurora`, `Multiple Locations`) is passed on as plain text.
    """
    places = []
    for value in raw:
        value = str(value or "").strip()
        segments = [part.strip() for part in value.split("-") if part.strip()]
        if len(segments) >= 2:
            country = "IN" if segments[0].upper() == "IND" else segments[0]
            places.append({"name": "-".join(segments[2:]) or segments[-1], "country": country})
        elif value:
            places.append({"name": value})
    return places


def _taleo_site(slug):
    """({"portal", "company", "facet"}, failure_kind) for one career section, cached per
    process. The jobs API needs a `portal` code that is only in the section's HTML page."""
    with _taleo_lock:
        if slug in _taleo_sites:
            return _taleo_sites[slug], None
    zone, _, section = str(slug or "").partition("/")
    if not zone or not section:
        return None, "configuration"            # a Taleo board is `zone/section`
    page = _get_text(f"https://{zone}.taleo.net/careersection/{section}/jobsearch.ftl?lang=en",
                     timeout=25)
    if page is None:
        return None, "transient"
    portal = _TALEO_PORTAL.search(page)
    if not portal:
        # The zone answered and this section is not a public job search (an empty shell of
        # about 1.5 KB, or a login page). The catalog row is wrong, not the network.
        return None, "configuration"
    title = _TALEO_TITLE.search(page)
    name = _strip_tags(title.group(1)) if title else ""
    site = {"portal": portal.group(1), "facet": {},
            "company": "" if name.lower() in _TALEO_GENERIC_TITLES else name}
    with _taleo_lock:
        _taleo_sites[slug] = site
    return site, None


def _taleo_facet_id(data, name):
    """The id of the LOCATION facet value called `name`, or None. Country level first."""
    for facet in (data.get("facetResults") or []) if isinstance(data, dict) else []:
        if not isinstance(facet, dict) or facet.get("id") != "LOCATION":
            continue
        values = [v for v in facet.get("facetValueResults") or [] if isinstance(v, dict)
                  and str(v.get("text") or "").strip().lower() == name.lower() and v.get("id")]
        values.sort(key=lambda v: v.get("level") or 99)
        return str(values[0]["id"]) if values else None
    return None


def fetch_taleo(slug, etag=None, *, start_offset=0, max_pages_override=None,
                known_total=None):
    """Oracle Taleo Enterprise career section. `slug` is `zone/section` (`hyatt/1`,
    `worleyparsons/ext`): a zone publishes several career sections and the section name is the
    customer's own, so it cannot be derived from the zone. The offset of this paged fetcher is
    the number of pages already read.

    Measured 2026-10-03 on six live zones:

    * PLAIN HTTP WORKS, AND THE `tz` HEADER IS REQUIRED. Without it the search answers
      `500 An Error Occurred in TEE`. The date column is rendered in that timezone: the same
      row reads `Oct 2, 2026` with `GMT+00:00` and `Oct 3, 2026` with `GMT+05:30`.
    * NO CONDITIONAL REQUESTS. `Cache-Control: no-store`, no ETag; a conditional POST gets 200.
    * THE ROW IS A BARE ARRAY OF THE COLUMNS THE CUSTOMER CONFIGURED. Taleo names two of them
      (`linkedColumn` is the title, `locationsColumns` the locations). The date is found by
      its shape, never by its position. Two of six zones show no date and one shows no
      location: such a row carries `date_from_detail`, and the job page has the date.
    * INDIA IS A FACET VALUE WITH A PER-ZONE ID. Every response lists the location facet, 20
      values per level. The id of "India" is read from it. A zone where India is not among the
      20 largest countries has no such value: it is then read unscoped and filtered by the
      location contract, so the facet can cost requests but never jobs. The answer (an id, or
      "no such value") is kept for the life of the process, so every page of one walk uses the
      same scope.
    * `totalCount` IS NOT THE ROW COUNT. A page of 25 holds 0 to 25 rows (142 rows for a
      total of 155: pages of 25, 25, 24, 25, 25, 18 and 0). A page past the last one replays
      the last one. So the walk ends on the page arithmetic alone, never on the rows of a
      page, and an answer that states no total or no page size is a broken read.
    * A ZONE KEEPS THE ROW LIST OF A PAGE FOR ABOUT FIVE MINUTES, AND THE KEY IGNORES THE PAGE
      SIZE. The search honours a `pageSize` in the body. After any client asks page two with
      `pageSize: 100`, some of the zone's servers answer a plain request of page two with that
      list (rows 101-200, not rows 26-50). Rows 26-50 are then in no page of a walk at the
      default size. Such an answer states `pageSize: 25` and holds more rows than that. So
      this fetcher never sends `pageSize`, a page with more rows than the size it states is
      asked again, and a page that stays that way fails as `transient`: the scan queue asks
      again after the kept list has expired. A list kept at a SMALLER size cannot be told
      from a normal short page; no client was seen to send one.
    """
    from src.config import Config
    site, failure = _taleo_site(slug)
    if site is None:
        return AtsFetchResult("", [], None, "failed", failure)
    zone, _, section = str(slug).partition("/")
    url = (f"https://{zone}.taleo.net/careersection/rest/jobboard/searchjobs"
           f"?lang=en&portal={site['portal']}")
    scope = (getattr(Config, "ATS_TL_LOCATION", "India") or "").strip()
    max_pages = max(1, (max_pages_override if max_pages_override is not None else
                        getattr(Config, "ATS_MAX_PAGES_PER_BOARD", 30)))
    done = max(0, int(start_offset or 0))

    def page_of(number, facet_id):
        """({"rows", "total", "size", "raw"}, outcome, failure_kind, retry_after_at)."""
        for _attempt in range(_TALEO_PAGE_TRIES):
            data, outcome, kind, retry_at = _post_json_typed(
                url, _taleo_body(number, facet_id), headers=_TALEO_HEADERS, timeout=30)
            if outcome != "changed":
                return None, outcome, kind, retry_at
            paging = data.get("pagingData") if isinstance(data, dict) else None
            if not (isinstance(paging, dict) and isinstance(data.get("requisitionList"), list)
                    and all(type(paging.get(key)) is int and paging[key] >= minimum
                            for key, minimum in (("pageSize", 1), ("totalCount", 0)))):
                return None, "failed", "schema", None
            rows = [(r, _taleo_row(r, zone, section, bool(facet_id)))
                    for r in data["requisitionList"] if isinstance(r, dict)]
            # Before any decision about the answer: every row a zone sent is archived, also
            # the rows of the facet lookup and of an answer that is not used as a page.
            _archive_rows("tl", slug, site["company"] or zone, [
                (r, {"title": job["title"], "location": job["location"]}) for r, job in rows])
            if len(data["requisitionList"]) <= paging["pageSize"]:
                return ({"rows": [job for _r, job in rows], "total": paging["totalCount"],
                         "size": paging["pageSize"], "raw": data}, "changed", None, None)
            # More rows than the stated size: the list another client's page size left
            # behind. Another of the zone's servers may hold the page that was asked.
        return None, "failed", "transient", None

    facet_id, first = None, None
    if scope:
        known = site["facet"].get(scope.lower())
        if known is None:
            # One unscoped request names the facet values. If the zone has no value for the
            # scope, this response is also page one of the unscoped walk.
            page, outcome, kind, retry_at = page_of(1, None)
            if outcome != "changed":
                return AtsFetchResult(site["company"], [], None, outcome, kind, retry_at)
            known = _taleo_facet_id(page["raw"], scope) or ""
            with _taleo_lock:
                site["facet"][scope.lower()] = known
            if not known and done == 0:
                first = page
        facet_id = known or None

    content, seen_ids, total = [], set(), known_total
    pages_read, terminal, partial, partial_failure = 0, False, False, None
    for number in range(done + 1, done + 1 + max_pages):
        if first is not None and number == 1:
            page, outcome, kind, retry_at = first, "changed", None, None
        else:
            page, outcome, kind, retry_at = page_of(number, facet_id)
        if outcome != "changed":
            if not pages_read:
                return AtsFetchResult(site["company"], [], None, outcome, kind, retry_at)
            partial, partial_failure = True, kind or "schema"
            break
        pages_read += 1
        total = page["total"]
        fresh = [job for job in page["rows"] if str(job["id"] or "") not in seen_ids]
        seen_ids.update(str(job["id"] or "") for job in fresh)
        content.extend(fresh)
        # `totalCount` is not the number of rows (see above), so only the page arithmetic
        # ends the walk. An empty page does not: the page after it can hold rows.
        if number * page["size"] >= total:
            terminal = True
            break
    if not terminal and not partial and max_pages_override is None:
        logger.warning("taleo section hit the page cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_taleo",
                              "event_category": "source", "status": "truncated",
                              "board_slug": str(slug)[:80], "fetched": len(content),
                              "available": total, "max_pages": max_pages})
        partial, partial_failure = True, "capacity"
    return AtsFetchResult(
        site["company"], content, None, "partial" if partial else "changed", partial_failure,
        metadata={"page_count": pages_read, "visited_rows": len(content),
                  "reported_total": int(total or 0),
                  "next_offset": None if terminal else done + pages_read,
                  "terminal": terminal})


def _taleo_row(row, zone, section, scoped):
    """One requisition -> a job dict. Columns are read by the names Taleo gives, the date by
    its shape, and nothing by position."""
    columns = row.get("column") if isinstance(row.get("column"), list) else []
    linked = row.get("linkedColumn")
    linked = linked if isinstance(linked, int) and 0 <= linked < len(columns) else 0
    title = _strip_tags(str(columns[linked] or "")) if columns else ""
    location_columns = [i for i in (row.get("locationsColumns") or [])
                        if isinstance(i, int) and 0 <= i < len(columns)]
    locations = []
    for index in location_columns:
        value = columns[index]
        try:    # a JSON-encoded list inside the column: '["IN-MH-Pune"]'
            value = json.loads(value) if isinstance(value, str) and value.startswith("[") else value
        except Exception:
            pass
        locations.extend(_strip_tags(str(v)) for v in (value if isinstance(value, list)
                                                       else [value]) if v)
    published, stated = None, None
    for index, value in enumerate(columns):
        if index == linked or index in location_columns:
            continue
        published = _taleo_date(value)
        if published:
            stated = str(value).strip()
            break
    job_id = row.get("jobId")
    number = row.get("contestNo") or job_id
    return {"id": job_id, "title": title, "location": "; ".join(locations),
            "structured_places": _taleo_places(locations),
            # The row came back under the zone's own India facet.
            "india_context": bool(scoped),
            "url": _uniq_url(None, number, lambda i: (
                f"https://{zone}.taleo.net/careersection/{section}/jobdetail.ftl"
                f"?job={urllib.parse.quote(str(i), safe='')}&lang=en")),
            "job_type": None, "published": published, "source_posted_value": stated,
            "publication_precision": "day",
            "publication_provenance": "taleo.list_posting_date",
            "_detail_spec": {"provider": "taleo", "slug": f"{zone}/{section}", "id": number,
                             "date_from_detail": published is None}}


def _taleo_detail(spec):
    """(update, status) for one Taleo job page.

    The page fills its fields from one positional list whose layout is the customer's. Two
    kinds of value are recognised by their own shape: rich text (the description parts, which
    Taleo marks with `!*!`) and dates. A posting date and an unposting date can both be
    there; the posting date is the earlier one.
    """
    zone, _, section = str(spec.get("slug") or "").partition("/")
    page = _get_text(f"https://{zone}.taleo.net/careersection/{section}/jobdetail.ftl"
                     f"?job={urllib.parse.quote(str(spec.get('id')), safe='')}&lang=en",
                     timeout=30)
    if page is None:
        return None, "retry"
    block = _TALEO_FIELDS.search(page)
    if not block:
        return None, "permanent"        # the page answered and it describes no requisition
    raw = _TALEO_FIELD.findall(block.group(1))
    values = [urllib.parse.unquote(value) for value in raw]
    parts = []
    for value in values:
        if value.startswith("!*!") and _strip_tags(value[3:]) and value[3:] not in parts:
            parts.append(value[3:])
    text = "\n".join(parts)
    _archive_rows("tl", spec.get("slug"), zone, [(
        {"id": spec.get("id"), "fields": values}, {"description": text})], kind="detail")
    experience = extract_experience_from_jd(text)
    update = {"experience": experience, "experience_raw": experience,
              "experience_source": "jd_numeric" if experience else None,
              "role_evidence_raw": text, "role_evidence_source": "taleo_description"}
    if spec.get("date_from_detail"):
        # A date in the future is an unposting or a start date, never the posting date.
        latest = datetime.now(timezone.utc) + timedelta(days=1)
        dated = sorted((_taleo_date(value), value) for value in values
                       if _taleo_date(value) and _taleo_date(value) <= latest)
        update.update(published=dated[0][0] if dated else None,
                      source_posted_value=dated[0][1] if dated else None,
                      publication_provenance="taleo.job_page_posting_date")
    return update, "complete"


_TRAKSTAR_NS = "{https://recruiterbox.com/rss/job/}"
_TRAKSTAR_JOB_CODE = re.compile(r"/jobs/([A-Za-z0-9]+)")
_TRAKSTAR_PUB_DATE = re.compile(r"(\d{1,2} [A-Z][a-z]{2} \d{4})")


def fetch_trakstar(slug, etag=None):
    """Trakstar Hire, formerly RecruiterBox. `slug` is the tenant label of
    `{slug}.hire.trakstar.com` (`whatfix101`, `exotel`).

    Measured 2026-10-03. The listing is the tenant's RSS feed, `/jobfeeds/{slug}`, which the
    careers page links as "Jobs RSS Feed":

    * IT IS THE WHOLE BOARD IN ONE REQUEST. Adidev's feed has 133 items and its page states
      "133 Openings"; the careers page itself shows 100 even with `?limit=500`.
    * IT HAS THE POSTING DATE. `pubDate` equals the job page's JSON-LD `datePosted` on every
      job compared. It is always midnight `+0530`, also for a New York company, so the date
      as written is an India calendar date; it is read as written (day precision).
    * IT HAS THE PLACE AND THE DESCRIPTION. `job:locationCity`, `job:locationState` and
      `job:locationCountry` (a country NAME, empty on 1 to 10 rows per tenant, where the city
      text decides), and the full description HTML. No detail request is needed.
    * NO CONDITIONAL REQUESTS. A `Last-Modified` header is sent, and `If-Modified-Since` with
      that value gets a full `200`.
    * A TENANT THAT DOES NOT EXIST answers `404` (`absent`). Accounts that stopped using
      Trakstar still answer, with the openings they left open (2013 to 2016 dates): their
      rows are archived and the freshness gate drops them.

    PR #36 read the careers page (`?limit=100&p=N`) and found no date; the feed was not used.
    """
    text, outcome, kind, retry_at = _get_text_typed(
        f"https://{slug}.hire.trakstar.com/jobfeeds/{slug}", timeout=30)
    if outcome != "changed":
        return AtsFetchResult("", [], None, outcome, kind, retry_at)
    try:
        root = ElementTree.fromstring(text.encode("utf-8"))
    except ElementTree.ParseError:
        return AtsFetchResult("", [], None, "failed", "schema")
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        return AtsFetchResult("", [], None, "failed", "schema")
    company = re.sub(r"^\s*Jobs at\s+", "", channel.findtext("title") or "").strip()
    items = [{child.tag.replace(_TRAKSTAR_NS, "job:"): (child.text or "").strip()
              for child in item} for item in channel.findall("item")]
    _archive_rows("tk", slug, company or slug, items, lambda i: {
        "title": i.get("title"), "location": _trakstar_location(i),
        "description": i.get("description")})
    return AtsFetchResult(company, [_trakstar_job(item, slug) for item in items], None)


def _trakstar_location(item):
    return ", ".join(value for value in (item.get("job:locationCity"),
                                         item.get("job:locationState"),
                                         item.get("job:locationCountry")) if value)


def _trakstar_date(value):
    """`Thu, 01 Oct 2026 00:00:00 +0530` -> 2026-10-01 as a UTC day, or None."""
    match = _TRAKSTAR_PUB_DATE.search(str(value or ""))
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d %b %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _trakstar_job(item, slug):
    code = _TRAKSTAR_JOB_CODE.search(item.get("link") or item.get("guid") or "")
    job_id = code.group(1) if code else None
    city = item.get("job:locationCity") or ""
    place = {key: value for key, value in (("city", city),
                                           ("state", item.get("job:locationState")),
                                           ("country", item.get("job:locationCountry")))
             if value}
    published = _trakstar_date(item.get("pubDate"))
    return {"id": job_id, "title": item.get("title") or "",
            "location": _trakstar_location(item),
            "structured_places": [place] if place else [],
            "work_mode": "remote" if city.strip().lower() == "remote" else None,
            "url": _uniq_url(None, job_id,
                             lambda i: f"https://{slug}.hire.trakstar.com/jobs/{i}/"),
            "job_type": item.get("job:positionType") or None,
            "published": published,
            "source_posted_value": item.get("pubDate") if published else None,
            "publication_precision": "day",
            "publication_provenance": "trakstar.rss_pubDate",
            "role_evidence_raw": item.get("description") or "",
            "role_evidence_source": "trakstar_description"}


_HIREBRIDGE_API = "https://hbapi.hirebridge.com/careercenter/v2/GetJobListings"
_HIREBRIDGE_MAX_ROWS = 5000
_HIREBRIDGE_DATE = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")
_HIREBRIDGE_WRAPPED = re.compile(r"<string[^>]*>(.*)</string>", re.S)


def fetch_hirebridge(slug, etag=None):
    """HireBridge career centre. `slug` is the numeric company id (`cid`).

    Measured 2026-10-03. The listing is the JSON API behind the newer career centre,
    `hbapi.hirebridge.com/careercenter/v2/GetJobListings` (found in the Wayback index; the
    HTML list page `v3/jobs/list.aspx` that PR #36 read has no date):

    * IT HAS THE POSTING DATE. `publicdate` (m/d/yyyy), the day the job went public. It is
      never earlier than `createdate`; `modifydate` moves with edits and is not used.
    * IT HAS THE PLACE AND THE DESCRIPTION: `jobloccountry` (a code, written `us` or `US`),
      a `location` object with `isremote`, and the description HTML. No detail request.
    * PLAIN HTTP WORKS. The browser-TLS rule of the HTML pages (`chrome124` is refused there)
      does not apply to this host.
    * THE ANSWER IS JSON ENCODED TWICE: a JSON string that holds the JSON list. With a
      browser `Accept` header the same string comes inside an XML `<string>` element.
    * ONE REQUEST READS THE BOARD. Pages (`startrow`/`endrow`) cover the same rows, but their
      order differs from one full request, so the board is read whole. The answer is about
      17 KB per job; a board too large for the unit's byte budget fails as `capacity`.
    * AN UNKNOWN `cid` ANSWERS `"[]"`, exactly like a company with no openings. Discovery
      must therefore prove a board with at least one row.
    * NO CONDITIONAL REQUESTS (`Cache-Control: no-cache`; a conditional request gets 200).
    """
    cid = str(slug or "").strip()
    if not cid.isdigit():
        return AtsFetchResult("", [], None, "failed", "configuration")
    text, outcome, kind, retry_at = _get_text_typed(
        f"{_HIREBRIDGE_API}?cid={cid}&language=en&startrow=1&endrow={_HIREBRIDGE_MAX_ROWS}",
        timeout=40)
    if outcome != "changed":
        return AtsFetchResult("", [], None, outcome, kind, retry_at)
    rows = _hirebridge_rows(text)
    if rows is None:
        return AtsFetchResult("", [], None, "failed", "schema")
    rows = [row for row in rows if isinstance(row, dict)]
    company = str((rows[0] if rows else {}).get("companyname") or "").strip()
    _archive_rows("hb", cid, company or cid, rows, lambda r: {
        "title": r.get("jobtitle"), "location": r.get("joblocname"),
        "description": r.get("description")})
    jobs = [_hirebridge_job(row, cid) for row in rows]
    if len(rows) >= _HIREBRIDGE_MAX_ROWS:
        logger.warning("hirebridge board hit the row cap — postings beyond it were not fetched",
                       extra={"service": "AtsSource", "operation": "fetch_hirebridge",
                              "event_category": "source", "status": "truncated",
                              "board_slug": cid, "fetched": len(rows),
                              "max_rows": _HIREBRIDGE_MAX_ROWS})
        return AtsFetchResult(company, jobs, None, "partial", "capacity")
    return AtsFetchResult(company, jobs, None)


def _hirebridge_rows(text):
    """The JSON list of one answer, or None. See `fetch_hirebridge` for the two encodings."""
    wrapped = _HIREBRIDGE_WRAPPED.search(text or "")
    if wrapped:
        text = unescape(wrapped.group(1))
    try:
        data = json.loads(text)
        if isinstance(data, str):
            data = json.loads(data)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _hirebridge_date(value):
    match = _HIREBRIDGE_DATE.match(str(value or ""))
    if not match:
        return None
    month, day, year = (int(part) for part in match.groups())
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def _hirebridge_place(location, fallback_name=""):
    if not isinstance(location, dict):
        return None
    place = {"name": str(location.get("name") or fallback_name or "").strip(),
             "city": str(location.get("city") or "").strip(),
             "state": str(location.get("statename") or location.get("state") or "").strip(),
             "country": str(location.get("country") or "").strip().upper()}
    place = {key: value for key, value in place.items() if value}
    return place or None


def _hirebridge_job(row, cid):
    job_id = row.get("joblistid")
    location = row.get("location") if isinstance(row.get("location"), dict) else {}
    places = [_hirebridge_place(dict(location, country=location.get("country") or
                                     row.get("jobloccountry")), row.get("joblocname"))]
    extra = row.get("additionalLocations")
    places += [_hirebridge_place(item) for item in (extra if isinstance(extra, list) else [])]
    published = _hirebridge_date(row.get("publicdate"))
    description = "\n".join(str(row.get(key) or "") for key in ("description", "skills")
                            if str(row.get(key) or "").strip())
    return {"id": job_id, "title": str(row.get("jobtitle") or "").strip(),
            "location": str(row.get("joblocname") or row.get("locations") or "").strip(),
            "structured_places": [place for place in places if place],
            "work_mode": "remote" if location.get("isremote") is True else None,
            "url": _uniq_url(row.get("url"), job_id, lambda i: (
                f"https://recruit.hirebridge.com/v3/careercenter/v2/details.aspx"
                f"?jid={urllib.parse.quote(i, safe='')}&cid={cid}")),
            "job_type": row.get("jobtypename") or None,
            "published": published,
            "source_posted_value": row.get("publicdate") if published else None,
            "publication_precision": "day",
            "publication_provenance": "hirebridge.publicdate",
            "role_evidence_raw": description,
            "role_evidence_source": "hirebridge_description"}


FETCHERS = {"gh": fetch_greenhouse, "lv": fetch_lever, "as": fetch_ashby, "sr": fetch_smartrecruiters,
            "wk": fetch_workable, "bz": fetch_breezy, "ke": fetch_keka, "zr": fetch_zoho, "gt": fetch_greythr,
            "zp": fetch_zappyhire, "oc": fetch_oracle, "ic": fetch_icims, "tl": fetch_taleo,
            "tk": fetch_trakstar, "hb": fetch_hirebridge}
ATS_NAME = {"gh": "greenhouse", "lv": "lever", "as": "ashby", "sr": "smartrecruiters", "wk": "workable",
            "bz": "breezy", "ke": "keka", "zr": "zoho", "gt": "greythr", "zp": "zappyhire",
            "oc": "oracle", "ic": "icims", "tl": "taleo", "tk": "trakstar",
            "hb": "hirebridge"}
ATS_SOURCE = {"gh": "greenhouse.io", "lv": "lever.co", "as": "ashbyhq.com", "sr": "smartrecruiters.com",
              "wk": "workable.com", "bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com",
              "gt": "greythr.com", "zp": "zappyhire.com", "oc": "oraclecloud.com",
              "ic": "icims.com", "tl": "taleo.net", "tk": "trakstar.com",
              "hb": "hirebridge.com"}
# Platforms whose listing is read one durable page per dispatcher unit (registry/board_scans.py).
# Each fetcher takes `start_offset`, `max_pages_override` and `known_total`, and reports
# `next_offset` and `reported_total` in its metadata. The offset is whatever the vendor pages
# by: a row offset for SmartRecruiters and Oracle, a page number for iCIMS and Taleo.
OFFSET_PAGED = frozenset({"sr", "oc", "ic", "tl"})


# ------------------------- helpers -------------------------
def _slug_to_name(slug):
    return re.sub(r"[-_]+", " ", slug).strip().title()

def _epoch_or_iso(v):
    """Parse a real posted date from an epoch OR an ISO string. Returns None if unparseable
    (caller decides fallback) — NEVER silently stamp now() here, or the freshness gate +
    ghost-age signal break. Epoch may arrive as SECONDS (10-digit) or MILLIS (13-digit); a
    blind /1000 stamped a seconds value at ~1970, which the 24h freshness gate then silently
    dropped — so normalize by magnitude instead."""
    if not v:
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            n = float(v)
            if n >= 1e12:            # epoch millis -> seconds; a genuine seconds value stays as-is
                n /= 1000.0
            return datetime.fromtimestamp(n, tz=timezone.utc)
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        # A NAIVE timestamp ("2026-07-20T10:00:00", or a bare "2026-07-20") has no offset,
        # and .astimezone() would resolve it against the MACHINE's local zone -- so the same
        # payload parsed to different instants on the IST dev box and the UTC prod box (5h30
        # apart; a date-only value even landed on the previous day). Assume UTC explicitly:
        # ATS APIs publish UTC, and it makes parsing independent of where the code runs.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ------------------------- registry (ats_boards collection) -------------------------
def _boards_col():
    return Database().db["ats_boards"]

# Board discovery + probing moved out of the app: BigQuery seeds the Mongo catalog and
# the SQLite polling engine (src/registry) scrapes + tiers. This module is fetch-only now.
