"""Native Indeed GraphQL client with newest-first paging.

python-jobspy asks the same public endpoint for ``sort: RELEVANCE``.  That is useful for a
keyword search, but it makes a keyword-less discovery path unsuitable for coverage work: the
1,000-row endpoint ceiling can be filled by old relevant jobs before today's listings appear.
This client changes only that ordering to ``DATE`` and preserves the feed source contract.
"""
import hashlib
import html
import json
import re
from datetime import datetime, timezone

from src.config import Config
from src.pipeline.experience import extract_experience_from_jd
from src.pipeline.freshness import precision_from_source_value
from src.sources.jobspy import BLOCKED, BROKEN, EMPTY, OK, PROXY_ERROR


API_URL = "https://apis.indeed.com/graphql"
BASE_URL = "https://in.indeed.com"
PAGE_SIZE = 100
MAX_RESULTS = 1000
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


class TransportError(Exception):
    pass


def _cfg(name, default):
    return getattr(Config, name, default)


def _dt(ms):
    try:
        value = float(ms)
        if value > 1e12:
            value /= 1000.0
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def publication_precision(value):
    """Indeed normalizes most datePublished values to midnight ET or UTC."""
    published = value if isinstance(value, datetime) else _dt(value)
    if published is None:
        return "unknown"
    if published.minute == published.second == published.microsecond == 0 and published.hour in (0, 4, 5):
        return "day"
    return precision_from_source_value(value)


def _text(value):
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", str(value or "")))).strip()


def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


def _graphql_query(term, location, cursor, hours):
    # Reuse the field selection kept current by python-jobspy; own the search semantics here.
    from jobspy.indeed.constant import job_search_query

    filters = ""
    if hours > 0:
        filters = ('filters: { date: { field: "dateOnIndeed", start: "' +
                   str(int(hours)) + 'h" } }')
    query = job_search_query.replace("sort: RELEVANCE", "sort: DATE")
    return query.format(
        what=f"what: {json.dumps(term)}" if term else "",
        location=(f"location: {{where: {json.dumps(location)}, radius: 100, "
                  "radiusUnit: MILES}" if location else ""),
        cursor=f"cursor: {json.dumps(cursor)}" if cursor else "",
        filters=filters,
        dateOnIndeed=hours,
    )


def _session():
    try:
        from curl_cffi import requests as creq
        return creq.Session(impersonate="chrome124")
    except Exception:
        import requests
        return requests.Session()


def _default_http(session, timeout):
    from jobspy.indeed.constant import api_headers

    headers = dict(api_headers)
    # The site domain is ``in.indeed.com`` but GraphQL's country value is the uppercase code.
    # Lowercase returns BAD_USER_INPUT: "country in does not correspond to a valid Indeed site".
    headers["indeed-co"] = "IN"

    def post(payload):
        try:
            response = session.post(API_URL, headers=headers, json=payload, timeout=timeout)
        except Exception as exc:
            raise TransportError(f"{type(exc).__name__}: {str(exc)[:150]}") from exc
        return response.status_code, response.text
    return post


def _verdict_for_status(status):
    if status == 200:
        return None
    if status in (403, 406, 429) or 500 <= status < 600:
        return BLOCKED
    return BROKEN


def _job_type(raw):
    labels = " ".join(str(a.get("label") or "") for a in (raw.get("attributes") or []))
    low = labels.lower()
    if "intern" in low:
        return "Internship"
    if "part-time" in low or "part time" in low:
        return "Part-time"
    if "contract" in low:
        return "Contract"
    return None


def _row(raw, location):
    key = str(raw.get("key") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not key or not title:
        return None
    description = _text((raw.get("description") or {}).get("html"))
    employer = raw.get("employer") or {}
    loc = raw.get("location") or {}
    formatted = loc.get("formatted") or {}
    place = (formatted.get("long") or formatted.get("short") or loc.get("city")
             or loc.get("admin1Code"))
    experience = extract_experience_from_jd(description) if description else None
    return {
        "id": key,
        "title": title,
        "url": f"{BASE_URL}/viewjob?jk={key}",
        "company": str(employer.get("name") or "").strip(),
        "location": str(place).strip() if place else None,
        "structured_places": [{"city": loc.get("city"), "state": loc.get("admin1Code"),
                               "country_code": loc.get("countryCode") or "IN"}],
        "published": _dt(raw.get("datePublished")),
        "source_refreshed_at": _dt(raw.get("dateOnIndeed")),
        "job_type": _job_type(raw),
        "experience": experience,
        "experience_raw": experience,
        "experience_source": "jd_numeric" if experience else None,
        "extra": description[:400],
        "role_evidence_raw": description[:8000],
        "role_evidence_source": "indeed_description",
        "src": "indeed",
        "source_tag": f"jobspy:indeed:{location}",
        "india_context": True,
        "source_posted_value": raw.get("datePublished"),
        "publication_precision": publication_precision(raw.get("datePublished")),
        "publication_provenance": "indeed.datePublished",
    }


def fetch_target(target, filter_new, proxy_url=None, results=None, hours=None, http=None,
                 detail_budget=None, now=None, pace_fn=None):
    """Fetch one Indeed target.  Extra shared-client arguments are accepted and ignored."""
    from src.sources.jobspy import _split_slug, results_for

    del proxy_url, detail_budget, pace_fn
    term, location = _split_slug(target.get("slug", ""))
    requested = int(results if results is not None else results_for("indeed"))
    if not term or target.get("query_kind") == "country_backbone":
        requested = MAX_RESULTS
    want = min(max(requested, 0), MAX_RESULTS)
    hours = int(hours if hours is not None else _cfg("JOBSPY_HOURS_OLD", 6))
    timeout = float(_cfg("INDEED_TIMEOUT_SECONDS", 20))
    session = None
    if http is None:
        session = _session()
        http = _default_http(session, timeout)

    meta = {"verdict": EMPTY, "rows_seen": 0, "new_rows": 0, "blocked_reason": "",
            "pages": 0, "detail_calls": 0, "sort": "DATE", "cap_reached": False,
            "depth_limit_reached": False, "platform_cap_reached": False}
    continuation = target.get("_scan_continuation")
    one_page = continuation is not None
    raw_jobs, seen = [], set()
    cursor = (continuation or {}).get("cursor")
    try:
        while len(raw_jobs) < want:
            meta["pages"] += 1
            status, body = http({"query": _graphql_query(term, location, cursor, hours)})
            bad = _verdict_for_status(status)
            if bad:
                excerpt = str(body or "").replace("\r", " ").replace("\n", " ")[:180]
                reason = f"HTTP {status} on search" + (f": {excerpt}" if excerpt else "")
                meta.update(verdict=bad, blocked_reason=reason)
                return [], meta
            try:
                payload = body if isinstance(body, dict) else json.loads(body or "{}")
                if payload.get("errors"):
                    raise ValueError(str(payload["errors"])[:180])
                search = payload["data"]["jobSearch"]
                results_page = search.get("results") or []
                next_cursor = (search.get("pageInfo") or {}).get("nextCursor")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                meta.update(verdict=BROKEN,
                            blocked_reason=f"invalid GraphQL response: {str(exc)[:150]}")
                return [], meta
            if not results_page:
                break
            # Every result of the page goes to the listing archive, before the age cutoff,
            # the depth limit and the seen-cache.
            from src import archive
            archive.record("indeed.com", (
                wrapper.get("job") for wrapper in results_page if isinstance(wrapper, dict)),
                fields=lambda job: {
                    "title": job.get("title"),
                    "company": (job.get("employer") or {}).get("name"),
                    "location": (((job.get("location") or {}).get("formatted") or {})
                                 .get("long") or (job.get("location") or {}).get("city")),
                    "description": (job.get("description") or {}).get("html")},
                board=f"{term}|{location}")
            added = 0
            for wrapper in results_page:
                raw = wrapper.get("job") or {}
                key = str(raw.get("key") or "")
                if key and key not in seen:
                    seen.add(key)
                    raw_jobs.append(raw)
                    added += 1
            cursor = next_cursor
            if not cursor or not added:
                break
            if one_page:
                break
        meta["depth_limit_reached"] = bool(cursor and len(raw_jobs) >= want)
        meta["platform_cap_reached"] = bool(cursor and want >= MAX_RESULTS
                                             and len(raw_jobs) >= MAX_RESULTS)
        # Kept as the shared cross-source name; it means the platform ceiling, not the
        # operator's deliberately small sample depth.
        meta["cap_reached"] = meta["platform_cap_reached"]
    except Exception as exc:
        verdict = PROXY_ERROR if isinstance(exc, TransportError) else BROKEN
        meta.update(verdict=verdict, blocked_reason=f"{type(exc).__name__}: {str(exc)[:150]}")
        return [], meta
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    built_all = [row for row in (_row(raw, location) for raw in raw_jobs[:want]) if row]
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cutoff = current.astimezone(timezone.utc).timestamp() - max(0, hours) * 3600
    built = [row for row in built_all
             if row.get("published") is not None
             and row["published"].timestamp() >= cutoff]
    meta["rows_seen"] = len(built_all)
    meta["rows_fresh_original"] = len(built)
    if one_page:
        consumed = int((continuation or {}).get("offset") or 0) + len(raw_jobs)
        can_continue = bool(cursor and consumed < want and consumed < MAX_RESULTS)
        meta["next_continuation"] = ({
            "page": int((continuation or {}).get("page") or 1) + 1,
            "cursor": cursor, "offset": consumed, "old_page_streak": 0,
        } if can_continue else None)
        meta["terminal_reason"] = (None if can_continue else
                                   "cursor_exhausted" if not cursor else "depth_limit")
    if not built:
        return [], meta
    meta["verdict"] = OK
    fresh = filter_new([_job_id(row["url"]) for row in built])
    rows = []
    for row in built:
        row["url_hash"] = _job_id(row["url"])
        if row["url_hash"] in fresh:
            rows.append(row)
    meta["new_rows"] = len(rows)
    return rows, meta
