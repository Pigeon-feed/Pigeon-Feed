"""
Oracle source — the per-board fetch layer for the Oracle adapter (adapters/oracle.py).

Oracle Recruiting Cloud (ORC, formerly "Oracle Fusion Recruiting") careers via the public
`hcmRestApi/resources/latest/recruitingCEJobRequisitions` JSON API. No auth, no POST, no
browser: a plain GET with an Oracle `finder` expression.

WHY THIS IS NOT AN ENTRY IN sources/ats.py
Every fetcher there is addressed by ONE string (`{code}:{slug}`), because every one of those
platforms interpolates a single tenant slug into a fixed host. ORC does not: a board is a
(HOST, SITE NUMBER) pair -- `eeho.fa.us2.oraclecloud.com` + `CX_1` -- where the host encodes
the customer's pod and region and the site number selects one of several career sites a single
customer may publish. That is the same shape as Workday's (host, tenant, site), so ORC gets
the same treatment: its own registry kind, its own table, and a board row that can name both
halves honestly instead of smuggling a compound key through a `slug` column.

MEASURED, 2026-08-29, against a live tenant:
  * 200 rows per request; `offset` pages cleanly (page 2's ids are disjoint from page 1's).
  * `TotalJobsCount` is returned on every page, so the loop terminates on the API's own count.
  * `PostedDate` is a real ISO date on every row -- no second request needed for the date.
  * `sortBy=POSTING_DATES_DESC` works, so a bounded walk sees the newest postings first.
  * `selectedLocationsFacet=<India geography id>` is a SERVER-SIDE geo filter: it took one
    tenant from 2,237 postings to 167. This is the SmartRecruiters `country=in` win again.

THE FACET ID IS PER-TENANT. This was originally shipped as one hardcoded constant, on the
evidence of a single tenant (Oracle's own) plus the fact that Oracle's public careers UI uses
the same value. That was WRONG, and wrong in the worst possible way: measured 2026-09-03
across 8 live tenants, Oracle's id returns `TotalJobsCount: 0` on the other 7. Every one of
them is reachable and healthy -- they simply do not share Oracle's geography keys:

    Oracle 300000000106947 | JPMC 300000000289360 | EXL  300000000467203
    Marriott 300000000295773 | NMIMS 300000000317048

A hardcoded id therefore does not fail loudly. It returns an empty board, which the adapter
records as `ok=True, india_count=0` -- so the board keeps its clean health record, ticks
through probation, and is parked on the 7-day dormant cadence. The whole platform would have
gone quiet except for the one tenant it was developed against.

So the id is RESOLVED PER TENANT from the tenant's own `locationsFacet`, once per process,
and a tenant whose facet cannot be resolved falls back to an UNSCOPED fetch filtered by
`is_india` client-side -- more requests, same jobs, never a silent zero.

DO NOT USE `keyword=India` AS THE GEO FILTER. It is a full-text search over the whole
requisition, and on the tenant above it returned postings located in Singapore and in
Nashville, Tennessee. The location facet is the filter; the keyword is not.
"""
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from src.config import logger
from src.database.db import Database
from src.pipeline.experience import extract_experience_from_jd

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")

_API = "/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
_DETAIL_API = "/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
PAGE_SIZE = 200          # the API's own maximum; verified to return a full 200


class BoardUnreachable(RuntimeError):
    """Not one page of a board could be fetched.

    Same contract as the Workday source: returning an empty list instead would be
    indistinguishable from a live tenant with zero India postings, which the adapter would
    record as `ok=True, india_count=0` -- leaving failures at 0 and letting the probation
    cadence quietly park a board that is actually broken.
    """


def _oc_col():
    return Database().db["oracle_boards"]


def _get_json(url, timeout=30):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return None
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _finder(site, limit, offset, location_id=None, sort="POSTING_DATES_DESC"):
    """Build the Oracle `finder` expression.

    Oracle's finder syntax is `findReqs;key=value,key=value` -- SEMICOLON after the finder
    name, COMMAS between parameters, and the whole thing goes in one query parameter. It is
    not percent-encoded as a unit (Oracle rejects that), so it is assembled literally.
    """
    parts = [f"siteNumber={site}", f"limit={int(limit)}", f"offset={int(offset)}"]
    if sort:
        parts.append(f"sortBy={sort}")
    if location_id:
        parts.append(f"selectedLocationsFacet={location_id}")
    return "findReqs;" + ",".join(parts)


def _page(host, site, limit, offset, location_id=None):
    """One page. Returns (rows, total) or None on transport/parse failure.

    `expand=requisitionList` is REQUIRED. Without it the response still returns 200 with a
    perfectly valid-looking `items` array -- it just has no `requisitionList` key in it, so a
    reader that assumes the rows are there raises KeyError and the whole board is recorded as
    a failed fetch. Ask for the child collection explicitly.
    """
    q = urllib.parse.urlencode({
        "onlyData": "true",
        "expand": "requisitionList.secondaryLocations",
        "finder": _finder(site, limit, offset, location_id),
    }, safe=";,=")
    d = _get_json(f"https://{host}{_API}?{q}")
    if not isinstance(d, dict):
        return None
    items = d.get("items")
    if not isinstance(items, list) or not items:
        return None
    head = items[0]
    if not isinstance(head, dict):
        return None
    rows = head.get("requisitionList")
    if rows is None:
        return None
    total = head.get("TotalJobsCount")
    return ([r for r in rows if isinstance(r, dict)],
            int(total) if isinstance(total, (int, float)) else None)


# (host, site) -> facet id, or None when the tenant has no such node. Resolved ONCE per
# process: the facet tree is stable for a tenant, and the alternative -- one extra request per
# board per tick -- is pure waste on a source whose whole advantage is that one request gets
# everything. A discovery tool, when one exists, can pre-resolve this and store it on the board.
_loc_cache = {}
_loc_lock = threading.Lock()


def resolve_location_id(host, site, name="India", timeout=30):
    """This TENANT's `selectedLocationsFacet` id for a country, or None.

    Oracle's geography keys are per-tenant, so there is no constant to hardcode (see the
    module docstring for the eight-tenant measurement that proves it). Every tenant does
    publish its own tree, though, so one request with `facetsList=LOCATIONS` answers it.

    Returns None when the tenant publishes no node by that name -- which is a legitimate
    answer (a tenant with no India presence), NOT an error. The caller then fetches unscoped
    and lets `is_india` filter, so a missing facet costs requests, never jobs.
    """
    key = (host, site, name.lower())
    with _loc_lock:
        if key in _loc_cache:
            return _loc_cache[key]

    q = urllib.parse.urlencode({
        "onlyData": "true",
        "expand": "requisitionList",
        "finder": f"findReqs;siteNumber={site},limit=1,offset=0,facetsList=LOCATIONS",
    }, safe=";,=")
    d = _get_json(f"https://{host}{_API}?{q}", timeout=timeout)
    found = None
    if isinstance(d, dict):
        items = d.get("items") or []
        head = items[0] if items and isinstance(items[0], dict) else {}
        found = _find_facet(head.get("locationsFacet") or [], name.lower())

    with _loc_lock:
        # A transport failure is NOT cached: the next tick should retry rather than pin this
        # tenant to an unscoped fetch for the life of the process. Only a real answer sticks.
        if d is not None:
            _loc_cache[key] = found
    return found


def _find_facet(nodes, want, depth=0):
    """Depth-first search for a facet node whose Name matches exactly (case-insensitive).

    Exact match, never substring: the tree carries "India" alongside "Indiana, United States"
    and "BENGALURU, KARNATAKA, India", and a substring test would happily return a city.
    """
    if depth > 6 or not isinstance(nodes, list):
        return None
    for n in nodes:
        if not isinstance(n, dict):
            continue
        if str(n.get("Name") or "").strip().lower() == want and n.get("Id") is not None:
            return str(n["Id"])
        for child_key in ("Locations", "children"):
            hit = _find_facet(n.get(child_key), want, depth + 1)
            if hit:
                return hit
    return None


def _location_of(row):
    """Best location string for a requisition.

    `PrimaryLocation` is what the India gate should read. `secondaryLocations` matters because
    a global req is routinely filed under a US primary with Bengaluru as a secondary -- reading
    only the primary silently drops those. Both are joined so `is_india` sees either.
    """
    parts = [str(row.get("PrimaryLocation") or "").strip()]
    for sl in (row.get("secondaryLocations") or []):
        if isinstance(sl, dict) and sl.get("Name"):
            parts.append(str(sl["Name"]).strip())
    return "; ".join(p for p in parts if p)


def fetch(host, site, pages=3, location_id=None):
    """Page a board's postings. Returns (rows, total).

    Raises BoardUnreachable when NOT ONE page came back -- a health verdict the caller cannot
    reconstruct from an empty list. A later page failing is fine: keep what arrived.
    """
    out, seen, offset, total, reached = [], set(), 0, None, False
    for _ in range(max(1, pages)):
        res = _page(host, site, PAGE_SIZE, offset, location_id)
        if res is None:
            break
        rows, t = res
        reached = True          # a page arrived and parsed -> the board is alive
        if total is None and t:
            total = t
        if not rows:
            break
        new = 0
        for r in rows:
            rid = str(r.get("Id") or "")
            if not rid or rid in seen:
                continue        # an API that ignores `offset` would replay page 1 forever
            seen.add(rid)
            new += 1
            out.append({
                "id": rid,
                "title": str(r.get("Title") or "").strip(),
                "location": _location_of(r),
                # Built from (host, site, id) so it is DETERMINISTIC -- job _id is md5(url),
                # so a URL that varies between runs would re-insert the same posting forever.
                # Oracle 302s this to the site's friendly name (`.../sites/jobsearch/job/<id>`),
                # which is per-tenant and therefore not something to depend on; the redirect
                # resolves fine for a candidate clicking through.
                "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
                # A real ISO date on every row measured; `_pub` still tolerates None rather
                # than ever standing in a now().
                "posted": r.get("PostedDate"),
                "job_type": r.get("JobType") or r.get("WorkerType"),
                # The list row carries a short teaser; the full qualifications text needs the
                # detail call. Both are run through the same JD experience parser.
                "short": r.get("ShortDescriptionStr") or "",
            })
        if new == 0:
            break
        offset += PAGE_SIZE
        if total and offset >= total:      # falsy total = unknown, NOT "zero results left"
            break
    if not reached:
        raise BoardUnreachable(f"{host}/{site}: no page could be fetched")
    return out, (total or 0)


def fetch_jd(host, site, req_id, timeout=20):
    """Experience for ONE requisition, from its detail payload. Returns a string or None."""
    # A DIFFERENT resource from the listing, and the id must be QUOTED inside the finder --
    # `recruitingCEJobRequisitions` with a `findReqDetailById` finder answers 400, which is
    # easy to mistake for "this tenant has no detail API".
    q = urllib.parse.urlencode({
        "onlyData": "true",
        "expand": "all",
        "finder": f'ById;Id="{req_id}",siteNumber={site}',
    }, safe=';,="')
    d = _get_json(f"https://{host}{_DETAIL_API}?{q}", timeout=timeout)
    if not isinstance(d, dict):
        return None
    items = d.get("items") or []
    if not items or not isinstance(items[0], dict):
        return None
    row = items[0]
    # Deliberately NOT CorporateDescriptionStr / OrganizationDescriptionStr: those are the
    # boilerplate "about the company" blocks, identical on every req, and they are exactly the
    # kind of prose that makes the experience regex fire on a company fact ("Oracle has 40
    # years...") instead of a requirement.
    jd = " ".join(str(row.get(k) or "") for k in
                  ("ExternalQualificationsStr", "ExternalResponsibilitiesStr",
                   "ExternalDescriptionStr", "ShortDescriptionStr"))
    return extract_experience_from_jd(jd) if jd.strip() else None


def fetch_jds(host, site, jobs, jitter=(0.3, 1.0)):
    """Enrich `jobs` in place with an 'experience' key.

    SERIAL on the caller's thread, exactly as the Workday source does it and for the same two
    reasons: every one of these GETs hits the SAME Oracle pod, which throttles, and the caller
    has already filtered to India + tech so the list is short. Cross-board concurrency is the
    outer pool's job.

    The short teaser from the listing is tried FIRST and for free -- when it already states a
    number, the detail GET is not spent at all.
    """
    for k, j in enumerate(jobs):
        exp = extract_experience_from_jd(j.get("short") or "") or None
        if not exp:
            exp = fetch_jd(host, site, j.get("id"))
            if k + 1 < len(jobs):
                time.sleep(random.uniform(*jitter))
        if exp:
            j["experience"] = exp


_SITES_API = "/hcmRestApi/resources/latest/recruitingCESites"


def list_sites(host, timeout=25):
    """Every career site this tenant publishes, newest-usable first. [] when unreadable.

    ORC will enumerate its own sites, so a discovery tool never has to GUESS site numbers the
    way the Workday prober guesses site names. Each record carries `SiteNumber` (the addressing
    key), `SiteName` and `StatusCode`.

    TWO THINGS MEASURED ON LIVE TENANTS (2026-09-04) THAT DECIDE HOW THIS IS USED:

    1. THE REQUISITIONS ARE TENANT-WIDE, NOT PER-SITE. Three different sites on one tenant
       (CX_1001, CX_1002, CX_2001 -- a main board, a Chase-branded board and an alumni board)
       returned byte-identical requisition ids, and every site on a host reports the same
       `TotalJobsCount`. The site controls branding and search configuration, not which reqs
       exist. So a BOARD IS A HOST: seeding more than one site per host fetches the same jobs
       twice and writes the same `_id`s from two URLs.
    2. MOST SITES ARE DEAD ONES. The names say so out loud -- "FOR REFERENCE ONLY - REPLACED
       BY", "Backup", "Baseline DO NOT UPDATE", "NO LONGER USED" -- and they still answer the
       jobs API perfectly well, so probing cannot tell them apart. `StatusCode` can:
       `ORA_ACTIVE` vs `ORA_INACTIVE`. On one tenant only 1 of 6 sites was active.
    """
    q = urllib.parse.urlencode({"onlyData": "true", "limit": 50})
    d = _get_json(f"https://{host}{_SITES_API}?{q}", timeout=timeout)
    if not isinstance(d, dict):
        return []
    return [x for x in (d.get("items") or []) if isinstance(x, dict)]


def active_site(host, timeout=25):
    """The one site number to poll this tenant through, or None.

    Fails CLOSED on purpose: a tenant with no ORA_ACTIVE site is not a board we can trust, and
    an inactive site is exactly the kind of phantom that burns a poll slot forever while
    serving a decommissioned board's jobs.
    """
    live = [s for s in list_sites(host, timeout=timeout)
            if str(s.get("StatusCode") or "").upper() == "ORA_ACTIVE" and s.get("SiteNumber")]
    if not live:
        return None
    # Stable choice when a tenant runs several active sites (one had three, all serving the
    # same reqs): the lowest SequenceNumber, then the lowest site number, so re-running
    # discovery does not churn the catalog between equivalent sites.
    def _key(s):
        seq = s.get("SequenceNumber")
        return (seq if isinstance(seq, (int, float)) else 1e9, str(s.get("SiteNumber")))
    return str(sorted(live, key=_key)[0]["SiteNumber"])


def probe(host, site, location_id=None):
    """Is this (host, site) a real, readable ORC career site? Used by the discovery tool.

    Fails CLOSED, like every predicate in tools/ats_prober.py: anything that is not a parsed
    response with a requisition list is NOT a board. A phantom board burns a poll slot forever.
    """
    try:
        res = _page(host, site, 1, 0, location_id)
    except Exception:
        return False, None
    if res is None:
        return False, None
    _, total = res
    return True, total
