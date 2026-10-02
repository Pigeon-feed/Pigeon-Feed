"""Browserless Wellfound discovery over the public server-rendered Apollo contract."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from src.pipeline.freshness import precision_from_source_value
from src.sources.coverage_catalogs import COVERAGE_CATALOG_VERSION
from src.sources.http_limits import ensure_bounded

BASE = "https://wellfound.com"
ROLE_CATALOG_URL = f"{BASE}/browse/tech-jobs"
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_JOB_REF_RE = re.compile(r"JobListingSearchResult")
_ROLE_SLUG_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?")
_RESERVED_ROLE_COMPONENTS = {"browse", "jobs", "l", "location", "login", "signup"}


class WellfoundError(RuntimeError):
    def __init__(self, kind, message, *, diagnostics=None):
        super().__init__(message)
        self.kind = kind
        self.diagnostics = dict(diagnostics or {})


def _session(proxy_url=None):
    """A TLS-impersonating session; through ``proxy_url`` (a phone) when WELLFOUND_ROUTE=phone."""
    from curl_cffi import requests as creq
    session = creq.Session(impersonate="chrome124")
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}
    return session


def _get(session, url, timeout=25, *, include_meta=False):
    try:
        response = session.get(url, timeout=timeout)
        ensure_bounded(response)
    except Exception as exc:
        raise WellfoundError("transport_failed", f"{type(exc).__name__}: {exc}",
                             diagnostics={"status": 0}) from exc
    status = int(getattr(response, "status_code", 0) or 0)
    text = response.text or ""
    final = urlsplit(str(getattr(response, "url", None) or url))
    headers = getattr(response, "headers", {}) or {}
    diagnostics = {
        "status": status,
        "final_host": str(final.hostname or "")[:120],
        "final_path": str(final.path or "/")[:240],
        "content_type": str(headers.get("content-type") or "")[:120],
        "body_bytes": len(text.encode("utf-8", "replace")),
        "has_next_data": bool(_NEXT_DATA_RE.search(text)),
        "response_fingerprint": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
    }
    if status in {403, 429}:
        raise WellfoundError("rate_limited" if status == 429 else "blocked", f"HTTP {status}",
                             diagnostics=diagnostics)
    if status >= 500:
        raise WellfoundError("transport_failed", f"HTTP {status}", diagnostics=diagnostics)
    if status != 200:
        raise WellfoundError("schema_failed", f"HTTP {status}", diagnostics=diagnostics)
    return (text, diagnostics) if include_meta else text


def parse_role_catalog(text, *, final_host="wellfound.com"):
    """Parse current and legacy official role links without treating URLs as matching truth."""
    generic, legacy = set(), set()
    for anchor in BeautifulSoup(text or "", "html.parser").find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        parsed = urlsplit(href)
        if parsed.netloc and (parsed.hostname or "").casefold() != str(final_host).casefold():
            continue
        parts = [part.casefold() for part in parsed.path.split("/") if part]
        slug = None
        target = None
        if len(parts) == 2 and parts[0] == "role":
            slug, target = parts[1], generic
        elif len(parts) == 4 and parts[:2] == ["role", "l"]:
            slug, target = parts[2], legacy
        if (not slug or slug in _RESERVED_ROLE_COMPONENTS
                or not _ROLE_SLUG_RE.fullmatch(slug)):
            continue
        target.add(slug)
    roles = sorted(generic | legacy)
    return roles, {"generic_path_count": len(generic), "legacy_path_count": len(legacy),
                   "accepted_unique_count": len(roles)}


def _next_data(text):
    match = _NEXT_DATA_RE.search(text or "")
    if not match:
        raise WellfoundError("schema_failed", "missing __NEXT_DATA__")
    try:
        payload = json.loads(match.group(1))
        state = payload["props"]["pageProps"]["apolloState"]
        return state.get("data", state)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise WellfoundError("schema_failed", "invalid Apollo document") from exc


def _resolve(value, state, seen=None):
    seen = set() if seen is None else seen
    if isinstance(value, dict) and isinstance(value.get("__ref"), str):
        key = value["__ref"]
        if key in seen:
            return None
        seen.add(key)
        return _resolve(state.get(key), state, seen)
    if isinstance(value, dict):
        return {key: _resolve(item, state, set(seen)) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, state, set(seen)) for item in value]
    return value


def _talent_root(state):
    query = state.get("ROOT_QUERY") or state.get("Query")
    if isinstance(query, dict):
        for key, value in query.items():
            if key == "talent" or key.startswith("talent("):
                return _resolve(value, state)
    for key, value in state.items():
        if str(key).startswith("Query") and isinstance(value, dict):
            for field, item in value.items():
                if field == "talent" or field.startswith("talent("):
                    return _resolve(item, state)
    raise WellfoundError("schema_failed", "missing Query.talent")


def _walk(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def _epoch(value):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            if number >= 1e12:
                number /= 1000.0
            return datetime.fromtimestamp(number, tz=timezone.utc)
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (result.replace(tzinfo=timezone.utc) if result.tzinfo is None
                else result.astimezone(timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _strings(value):
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                label = item.get("name") or item.get("displayName") or item.get("label")
                if label:
                    out.append(str(label).strip())
        return out
    return []


def _remote(node):
    raw = node.get("remoteConfig") or {}
    accepted = (_strings(node.get("acceptedRemoteLocations")) +
                _strings(raw.get("acceptedRemoteLocations") if isinstance(raw, dict) else None))
    text = " ".join(accepted).lower()
    if "worldwide" in text or "anywhere" in text or "global" in text:
        scope = "global"
    elif "india" in text:
        scope = "india"
    elif accepted:
        scope = "restricted"
    else:
        scope = "unknown"
    return ("remote" if node.get("remote") is True else None), scope, accepted


def _experience(node):
    low = (node.get("minExperience") if node.get("minExperience") is not None
           else node.get("minimumExperience"))
    high = (node.get("maxExperience") if node.get("maxExperience") is not None
            else node.get("maximumExperience"))
    if low is None and high is None:
        return None
    if low is not None and high is not None:
        return f"{low}-{high} years"
    return f"{low}+ years" if low is not None else f"Up to {high} years"


def _job_row(node, company):
    job_id = node.get("id") or node.get("jobListingId")
    title = str(node.get("title") or "").strip()
    if not job_id or not title:
        return None
    slug = str(node.get("slug") or node.get("seoSlug") or "").strip("/")
    url = f"{BASE}/jobs/{job_id}-{slug}" if slug else f"{BASE}/jobs/{job_id}"
    locations = _strings(node.get("locationNames") or node.get("locations"))
    work_mode, remote_scope, accepted = _remote(node)
    description = str(node.get("description") or node.get("descriptionHtml") or "")
    return {
        "id": str(job_id), "title": title, "company": str(company or "").strip(),
        "url": url, "location": ", ".join(locations) or None,
        "structured_places": [{"name": value} for value in locations],
        "work_mode": work_mode, "remote_scope": remote_scope,
        "accepted_remote_locations": accepted,
        "published": _epoch(node.get("liveStartAt")),
        "source_posted_value": node.get("liveStartAt"),
        "publication_precision": precision_from_source_value(node.get("liveStartAt")),
        "job_type": node.get("jobType") or None,
        "experience": _experience(node),
        "experience_raw": _experience(node),
        "experience_source": "structured_numeric" if _experience(node) else None,
        "role_evidence_raw": description[:8000],
        "role_evidence_source": "wellfound_description" if description else None,
        "src": "wellfound", "source_tag": "wellfound:apollo",
    }


def parse_page(text, originals=None):
    """Return (rows, page_count) from only the resolved Query.talent result graph.

    `originals`, when given, receives (node, company) for EVERY job node on the page, before
    the id/title and duplicate filters -- the listing archive keeps those too."""
    state = _next_data(text)
    talent = _talent_root(state)
    page_count = None
    for node in _walk(talent):
        for field in ("pageCount", "totalPages", "numPages"):
            if node.get(field) is not None:
                try:
                    page_count = max(int(node[field]), int(page_count or 0))
                except (TypeError, ValueError):
                    pass

    rows, seen = [], set()
    for startup in _walk(talent):
        typename = str(startup.get("__typename") or "")
        listings = startup.get("highlightedJobListings")
        if typename != "StartupResult" and listings is None:
            continue
        embedded = startup.get("startup")
        company = startup.get("name") or startup.get("companyName")
        if not company and isinstance(embedded, dict):
            company = embedded.get("name")
        for candidate in _walk(listings or []):
            if not isinstance(candidate, dict):
                continue
            if (candidate.get("__typename") != "JobListingSearchResult" and
                    not _JOB_REF_RE.search(str(candidate.get("__typename") or ""))):
                continue
            if originals is not None:
                originals.append((candidate, company))
            row = _job_row(candidate, company)
            if row and row["id"] not in seen:
                seen.add(row["id"])
                rows.append(row)
    return rows, page_count


def fetch_role_catalog(session=None):
    owned = session is None
    session = session or _session()
    try:
        text, diagnostics = _get(session, ROLE_CATALOG_URL, include_meta=True)
        roles, parsed = parse_role_catalog(text, final_host="wellfound.com")
        diagnostics.update(parsed)
        if len(roles) < 400:
            raise WellfoundError("schema_failed", f"truncated role catalog: {len(roles)}",
                                 diagnostics=diagnostics)
        return roles, hashlib.sha256("\n".join(roles).encode()).hexdigest(), diagnostics
    finally:
        if owned:
            session.close()


def seed_specs(roles=()):
    def spec(kind, slug, *, tier, state, query_kind):
        return {"source": "wellfound", "kind": kind, "slug": slug, "page": 1,
                "floor_tier": tier, "poll_tier": tier,
                "vocabulary_version": COVERAGE_CATALOG_VERSION,
                "state": state, "query_kind": query_kind,
                "delivery_enabled": True, "canonical_role_id": None}
    out = [spec("broad", "india", tier="hot", state="backbone",
                query_kind="country_backbone")]
    out.extend(spec("role", role, tier="floor", state="residual",
                    query_kind="official_role_residual") for role in sorted(set(roles)))
    return out


def fetch_target(session, target, filter_new):
    continuation = target.get("_scan_continuation") or {}
    page = int(continuation.get("page") or target.get("page") or 1)
    if target.get("kind") == "broad":
        url = f"{BASE}/location/india?page={page}"
    else:
        url = f"{BASE}/role/l/{target.get('slug')}/india?page={page}"
    originals = []
    rows, page_count = parse_page(_get(session, url), originals)
    from src import archive
    companies = {id(node): company for node, company in originals}
    archive.record("wellfound.com", (node for node, _company in originals), fields=lambda node: {
        "title": node.get("title"), "company": companies[id(node)],
        "location": ", ".join(_strings(node.get("locationNames") or node.get("locations"))),
        "experience": _experience(node),
        "description": node.get("description") or node.get("descriptionHtml")},
        board=f"{target.get('kind')}:{target.get('slug') or ''}")
    if page_count is None and not continuation.get("reported_page_count") and not target.get(
            "_known_page_count"):
        raise WellfoundError("schema_failed", "missing page count")
    hashes = [hashlib.sha256(row["id"].encode()).hexdigest() for row in rows]
    fresh = filter_new(hashes)
    emitted = []
    for row, digest in zip(rows, hashes):
        row["url_hash"] = digest
        if digest in fresh:
            emitted.append(row)
    reported_page_count = int(continuation.get("reported_page_count") or page_count or 0)
    known_page_count = int(target.get("_known_page_count") or 0)
    effective_page_count = max(reported_page_count, known_page_count)
    next_continuation = None
    if effective_page_count and page < effective_page_count:
        next_continuation = {"page": page + 1, "cursor": None, "offset": 0,
                             "old_page_streak": 0,
                             "reported_page_count": reported_page_count}
    return emitted, {"ok": True, "rows_seen": len(rows), "new_rows": len(emitted),
                     "page_count": page_count,
                     "reported_page_count": reported_page_count,
                     "effective_page_count": effective_page_count,
                     "page": page, "next_continuation": next_continuation,
                     "terminal_reason": "page_count_exhausted" if next_continuation is None else None}
