"""Oracle adapter — serves DUE boards from the local SQLite polling engine (src/registry)
and fetches them CONCURRENTLY via Oracle Recruiting Cloud's public `hcmRestApi` JSON API.

Same shape as the Workday adapter, for the same reason: an ORC board is addressed by a
(host, site) PAIR rather than a single slug, so it lives in its own registry kind instead of
being smuggled through the ATS table's `slug` column. Boards are seeded externally (discovery
-> Mongo catalog -> SQLite); this adapter reads the due boards (capped), fetches each in a
thread pool, applies the India filter, and records the per-board outcome so the backoff
tiering can adapt.

ORC boards are GLOBAL, so the India filter is applied HERE, at the fetch boundary.

One difference from Workday worth knowing: the listing already carries a real `PostedDate`,
so no second request is needed for the date. The detail GET buys only EXPERIENCE, and it is
skipped entirely when the listing's own teaser already states a number.
"""
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from src import metrics
from src.adapters.base import RawJob

ORACLE_SOURCE = "oraclecloud.com"


class OracleAdapter:
    name = "oracle"
    needs_enrichment = False
    source_scoped = False   # ORC boards are mixed (all functions) -> classify strictly
    extra_is_prose = False  # Oracle RawJobs carry no `extra` at all
    applies_gate = True     # global boards -> filters India + tech itself, owns raw_items_seen

    def __init__(self, max_boards: Optional[int] = None, pages: Optional[int] = None):
        self.max_boards = max_boards
        self.pages = pages

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context, logger
        from src.registry import boards as registry
        from src.sources import oracle as src
        from src.pipeline.categorize import is_india, classify_category

        # `is not None`, not `or`: max_boards=0 means "fetch no boards", not "use the default".
        limit = (self.max_boards if self.max_boards is not None
                 else getattr(Config, "ORACLE_MAX_BOARDS_PER_RUN", 8))
        pages = (self.pages if self.pages is not None
                 else getattr(Config, "ORACLE_PAGES_PER_BOARD", 3))
        # The geo facet id is PER-TENANT and is resolved from each tenant's own facet tree
        # (see sources/oracle.py). It was briefly a hardcoded constant, which returned an
        # empty board on 7 of 8 live tenants -- and an empty board reads as `ok, india=0`,
        # so the platform would have gone dormant silently. Set ORACLE_SCOPE_LOCATION="" to
        # skip scoping entirely and filter client-side.
        scope_name = (getattr(Config, "ORACLE_SCOPE_LOCATION", "India") or "").strip()

        due = registry.get_due_boards("oracle", limit=limit)
        from src.adapters.ats import _log_backlog
        _log_backlog("oracle", registry, limit, len(due), logger)
        if not due:
            return []

        def _fetch_board(b):
            # WHOLE body guarded, not just the network call. `list(ex.map(...))` re-raises the
            # first worker exception, which would discard EVERY board's jobs AND skip
            # record_board_results() -- losing the run's polling state over one malformed
            # posting. Fail-open per board is guardrail #2.
            try:
                return _fetch_board_inner(b)
            except Exception:
                logger.warning("oracle board fetch failed", extra={
                    "service": "OracleAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_host": b.get("host", ""), "board_site": b.get("site", "")},
                    exc_info=True)
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}

        def _fetch_board_inner(b):
            # Resolve this tenant's own facet id (cached per process). None is a legitimate
            # answer -- the tenant publishes no such node, or the lookup failed -- and it
            # means "fetch unscoped and let the India gate below do the work". More requests,
            # identical jobs. What it must never become is an empty board.
            location_id = None
            if scope_name:
                try:
                    location_id = src.resolve_location_id(b["host"], b["site"], scope_name)
                except Exception:
                    location_id = None
                if not location_id:
                    logger.info("oracle: no location facet for this tenant — fetching unscoped",
                                extra={"service": "OracleAdapter", "operation": "resolve_facet",
                                       "event_category": "source", "status": "unscoped",
                                       "board_host": b.get("host", ""), "board_site": b.get("site", ""),
                                       "scope": scope_name})
            try:
                jobs, total = src.fetch(b["host"], b["site"], pages=pages,
                                        location_id=location_id)
            except Exception:
                # Includes BoardUnreachable -> ok: False, so the board backs off instead of
                # being parked on the dormant cadence as "alive but empty".
                return {"board": b, "raws": [], "india_count": 0, "total": 0, "ok": False}

            raws, seen, tech_count = [], set(), 0
            newest_pub = None
            passing = []
            # Gate accounting mirrors the ATS/Workday adapters: these two filters run BEFORE
            # the pipeline, so without counting them here the supply funnel starts half-way
            # through. India is tested first, so `not_tech` means "an India role that is not
            # tech", not "any non-tech role".
            n_seen = n_not_india = n_not_tech = 0
            for j in jobs:
                url = j.get("url")
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                if not url or not title or url in seen:
                    continue
                n_seen += 1
                # Still applied even when the server-side facet already scoped to India: the
                # facet is an optimisation, not a guarantee, and a tenant with the facet
                # disabled must not silently ship the whole world.
                if not is_india(loc):
                    n_not_india += 1
                    continue
                if classify_category(title) is None:
                    n_not_tech += 1
                    continue
                seen.add(url)
                tech_count += 1

                pub = src_pub(j.get("posted"))
                if pub:
                    try:
                        pub_epoch = int(pub.timestamp())
                        if newest_pub is None or pub_epoch > newest_pub:
                            newest_pub = pub_epoch
                    except Exception:
                        pass
                j["published"] = pub
                passing.append(j)

            metrics.record_gate("oracle", ORACLE_SOURCE,
                                seen=n_seen, not_india=n_not_india, not_tech=n_not_tech)

            # Experience for the survivors only, serial + jittered on this thread (see the
            # source module). Bounded so one enormous board cannot dominate the tick.
            budget = max(0, getattr(Config, "ORACLE_MAX_DETAIL_FETCHES", 40))
            if passing:
                try:
                    src.fetch_jds(b["host"], b["site"], passing[:budget])
                except Exception:
                    # Per-req failures are absorbed inside the source. Reaching here means
                    # something systemic (host-wide throttle, import). Jobs still ship without
                    # experience -- but silently dropping it for EVERY posting on the board,
                    # with no log line, would make that outage invisible.
                    logger.warning("oracle JD enrichment failed for the whole board", extra={
                        "service": "OracleAdapter", "operation": "fetch_jds",
                        "event_category": "source", "status": "error",
                        "board_host": b.get("host", ""), "board_site": b.get("site", ""),
                        "jobs_without_experience": len(passing)}, exc_info=True)

            for p in passing:
                raws.append(RawJob(
                    title=p["title"], url=p["url"], company=b.get("company_name", ""),
                    location=p["location"] or "India", job_type=p.get("job_type"),
                    published=p.get("published"), experience=p.get("experience"),
                    experience_source="jd" if p.get("experience") else None,
                    source=ORACLE_SOURCE, source_tag=f"oracle:{b.get('host', '')}",
                ))

            # Tech-heavy heuristic, same as the other two board adapters. NOTE the denominator
            # SHIFTS with the scope: when the facet resolved, `total` is already the INDIA
            # total and the ratio reads "how much of this tenant's India hiring is tech";
            # unscoped it is the global total and the ratio is much smaller. A tenant that
            # falls back to unscoped will therefore look less tech-heavy than it is -- it
            # earns a slower tier, never a wrong one.
            tech_heavy = (total >= 5 and tech_count >= 5
                          and (tech_count / max(total, 1)) >= 0.30)

            return {"board": b, "raws": raws, "india_count": len(raws), "total": total,
                    "ok": True, "last_india_seen": newest_pub,
                    "tech_heavy": tech_heavy, "etag_changed": True, "etag": None}

        workers = getattr(Config, "ORACLE_FETCH_WORKERS", 4)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            # in_current_context: raw executor threads don't inherit contextvars -> keep run_id
            results = list(ex.map(in_current_context(_fetch_board), due))

        out, seen = [], set()
        for r in results:
            for rj in r["raws"]:
                if rj.url in seen:
                    continue
                seen.add(rj.url)
                out.append(rj)
        # one batched write back to the registry (tiering/backoff) -- never per-thread.
        registry.record_board_results("oracle", results)
        return out


def src_pub(v):
    """`PostedDate` -> real datetime or None. Never now().

    ORC sends a bare `2026-08-28` (date only, no offset). `_epoch_or_iso` pins a naive value to
    UTC deliberately, so the same payload parses to the same instant on the IST dev box and the
    UTC server -- a date-only value read in local time landed on the previous day.
    """
    from src.sources.ats import _epoch_or_iso
    return _epoch_or_iso(v)
