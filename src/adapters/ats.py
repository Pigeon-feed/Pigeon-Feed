"""ATS adapter — serves DUE boards from the local SQLite polling engine (src/registry)
and fetches them CONCURRENTLY.

Boards are seeded externally (BigQuery -> Mongo catalog -> SQLite); this adapter just
reads the boards that are due (`get_due_boards`, capped so a run is bounded in
time+memory), fetches each in a thread pool (I/O-bound), applies the India filter, and
records the per-board outcome back to the registry so the backoff tiering can adapt.

ATS boards are GLOBAL, so the adapter applies the India filter itself (India-native
sources like niche/naukri/wellfound must NOT be filtered — their "Remote" is India-remote).
"""
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from src import metrics
from src.adapters.base import RawJob, failed_board_result as _failed
from src.registry import pacing
from src.sources.jobspy import verdict_for_exception


def _log_backlog(kind, registry, batch, taken, logger):
    """Report how much work was due against how much this tick could take.

    Without this line a saturated queue is invisible. `get_due_boards` caps its result at the
    batch size, so "exactly enough work" and "eight times more work than we can do" look
    identical to the caller. The ATS queue really was ~8x oversubscribed -- 37,863 boards
    seeded on the 3h `new` tier against a tick that could do 1,600/hour -- which is why every
    tick took a full batch and produced a CPU spike, and nothing in the logs said so.

    Best-effort: an observability line must never be able to fail a run.
    """
    try:
        total_due = registry.count_due_boards(kind)
    except Exception:
        return
    behind = total_due > batch
    logger.log(
        30 if behind else 20,                       # WARNING when behind, else INFO
        "Board tick backlog" if behind else "Board tick",
        extra={"event": "board_tick_backlog", "service": "Registry", "kind": kind,
               "due_total": total_due, "batch": batch, "taken": taken,
               "backlog": max(0, total_due - batch),
               "status": "behind" if behind else "keeping_up"})


class AtsAdapter:
    name = "ats"
    needs_enrichment = False
    source_scoped = False   # ATS boards are mixed (all roles) -> classify strictly
    extra_is_prose = False  # ATS RawJobs carry no `extra` at all
    # ATS boards are GLOBAL, so this adapter filters to India + tech ITSELF, before the
    # pipeline. It therefore owns its own `raw_items_seen` accounting (see record_gate below);
    # the orchestrator must not also count `fetched` as "read", or the two would double.
    applies_gate = True

    def __init__(self, max_boards: Optional[int] = None):
        self.max_boards = max_boards

    def fetch(self) -> List[RawJob]:
        from src.config import Config, in_current_context, logger
        from src.registry import boards as registry
        from src.sources.ats import FETCHERS, ATS_SOURCE
        from src.pipeline.categorize import is_india, classify_category

        # `is not None`, not `or`: max_boards=0 means "fetch no boards" but fell through to
        # the full 800 -- the opposite of what the caller asked for.
        limit = (self.max_boards if self.max_boards is not None
                 else getattr(Config, "ATS_MAX_BOARDS_PER_RUN", 80))
        due = registry.get_due_boards("ats", limit=limit)
        _log_backlog("ats", registry, limit, len(due), logger)
        if not due:
            return []

        def _fetch_board(b):
            # WHOLE body guarded, not just the fetcher call. `list(ex.map(...))` below
            # re-raises the first worker exception, which would discard EVERY board's jobs
            # AND skip record_board_results() -- losing the entire run's polling state over
            # one malformed posting. Fail-open per board is guardrail #2. This matters more
            # as the catalog grows across platforms: a new ATS returning an unexpected shape
            # must cost one board, never the run.
            try:
                return _fetch_board_inner(b)
            except Exception as e:
                logger.warning("ats board fetch failed", extra={
                    "service": "AtsAdapter", "operation": "fetch_board",
                    "event_category": "source", "status": "error",
                    "board_id": str(b.get("id", ""))[:120]}, exc_info=True)
                return _failed(b, verdict_for_exception(e))

        def _fetch_board_inner(b):
            # id is canonical "{code}:{slug}" (e.g. "gh:stripe") -> code selects the fetcher
            code = (b.get("id") or "").split(":", 1)[0]
            fetcher = FETCHERS.get(code)
            if not fetcher:
                # A board id whose platform we have no fetcher for is OUR problem, and waiting
                # will not grow one.
                return _failed(b, pacing.BROKEN)
            old_etag = b.get("etag")
            try:
                res = fetcher(b["slug"], etag=old_etag)
            except Exception as e:
                # The three ways this fails are a timeout, a refusal and a changed API, and
                # until now all three cost the board the same sleep. See src/registry/pacing.py.
                return _failed(b, verdict_for_exception(e))
            if not res:   # fetcher returns None when the board is gone / API shape is wrong
                return _failed(b, pacing.BROKEN)
            company, jobs, new_etag = res

            # ETag 304: fetcher returned empty list + same etag → no change
            etag_changed = (new_etag != old_etag) if (old_etag and new_etag) else True

            raws, seen, tech_count = [], set(), 0
            newest_pub = None
            # Gate accounting. These two filters reject the overwhelming majority of every
            # board (a US-heavy Greenhouse board can be 100% not_india) and used to be counted
            # nowhere -- `fetched` starts AFTER them, so the funnel began mid-way. Order
            # matters for attribution: India is tested first, so `not_tech` means "an India
            # role that isn't tech", not "any non-tech role".
            n_seen = n_not_india = n_not_tech = 0
            for j in jobs:
                url = j.get("url")
                title = str(j.get("title") or "").strip()
                loc = str(j.get("location") or "").strip()
                if not url or not title or url in seen:
                    continue
                n_seen += 1
                if not is_india(loc):
                    n_not_india += 1
                    continue
                if classify_category(title) is None:
                    n_not_tech += 1
                    continue
                seen.add(url)
                tech_count += 1

                pub = j.get("published")
                if pub:
                    try:
                        pub_epoch = int(pub.timestamp())
                        if newest_pub is None or pub_epoch > newest_pub:
                            newest_pub = pub_epoch
                    except Exception:
                        pass

                raws.append(RawJob(
                    title=title, url=url,
                    company=company or b.get("company_name") or "",
                    location=loc or "India", job_type=j.get("job_type"),
                    published=pub,   # real date or None (fetchers never fake now())
                    # Set by _dated() at the fetcher, off the RAW value: these APIs are split
                    # between true timestamps and bare "2026-07-20" dates, and once parsed the
                    # two are the same object.
                    published_precision=j.get("published_precision"),
                    experience=j.get("experience"),
                    source=ATS_SOURCE.get(code, code),
                    source_tag=b.get("board_url") or f"ats:{code}",
                ))

            # Fail-open (guardrail #2): metrics must never cost a board its jobs.
            metrics.record_gate("ats", ATS_SOURCE.get(code, code),
                                seen=n_seen, not_india=n_not_india, not_tech=n_not_tech)

            # Tech-heavy heuristic: ≥30% of board's jobs are tech AND ≥5 tech jobs
            total_jobs = len(jobs)
            tech_heavy = (total_jobs >= 5 and tech_count >= 5
                          and (tech_count / max(total_jobs, 1)) >= 0.30)

            return {"board": b, "raws": raws, "india_count": len(raws), "total": total_jobs,
                    "ok": True, "last_india_seen": newest_pub,
                    "tech_heavy": tech_heavy, "etag_changed": etag_changed,
                    "etag": new_etag}

        # Fallback matches Config. It used to read 32 -- the pre-redesign value -- which is
        # unreachable (Config always defines the attribute) but told every reader the pool was
        # four times its real width. Same for the 800 above.
        workers = getattr(Config, "ATS_FETCH_WORKERS", 8)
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
        registry.record_board_results("ats", results)
        return out
