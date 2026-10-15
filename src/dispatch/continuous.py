"""Durable, fair, one-unit dispatcher for structured acquisition.

SQLite owns readiness and leases.  This process owns only bounded execution: one shared
request pool, fixed route envelopes, a two-result handoff, and one ingest/commit lane.
"""
from __future__ import annotations

import queue
import threading
from collections import deque
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

from src import metrics
from src.adapters.ats import AtsAdapter
from src.adapters.detail import DetailAdapter
from src.adapters.jobspy import JobSpyAdapter
from src.adapters.niche import NicheAdapter
from src.adapters.workday import WorkdayAdapter
from src.adapters.wellfound import WellfoundAdapter
from src.config import Config, logger, run_context
from src.database.db import Database
from src.notifier.admin_alerts import try_admin_alert
from src.pipeline import pipeline
from src.registry import board_scans, boards, detail_work, health, listings, scans
from src.sources import phone_rates
from src.sources.phone_rates import board_budget, wellfound_route


@dataclass
class Unit:
    lane: str
    source_name: str
    adapter: object
    deliverable: bool
    route: str
    route_key: str
    release: Callable[[], None]
    deadline_at: float = 0.0
    estimated_seconds: float = 4.0
    estimated_bytes: int = 512 * 1024
    byte_reservation: int = 0
    ingest_enabled: bool = True
    provider: str = ""
    admission_wait: float = 0.0
    # Which admission gate refused the last attempt: "capacity", "route", "bytes" or "tokens".
    blocked_on: str = ""
    byte_wait_since: float = 0.0
    retry_at: float = 0.0
    # Backs off this unit alone after its fetch raised: ``retry(error) -> state``.  ``None``
    # (or the kill switch) falls back to a plain release.  ``on_fetch_ok`` clears in-memory
    # exception counts once a fetch returns normally.
    retry: Optional[Callable[[str], Optional[str]]] = None
    on_fetch_ok: Optional[Callable[[], None]] = None
    # When this unit's scan generation stops being useful (scan and board pages only; recurring
    # boards and detail work have none).  Used only by the optional urgent-expiry override.
    expire_at: Optional[float] = None


@dataclass
class Fetched:
    unit: Unit
    raws: list
    fetch_ms: int
    error: Optional[BaseException] = None


@dataclass
class Lane:
    name: str
    weight: int
    claim: Callable[[], Optional[Unit]]
    max_service_gap: float
    virtual_finish: float = 0.0
    last_served_at: float = 0.0
    ready: Optional[Unit] = None
    ready_since: float = 0.0
    blocked_until: float = 0.0
    # An empty claim is not repeated before this time (DISPATCH_IDLE_LANE_BACKOFF_S).
    idle_until: float = 0.0
    # Claimed units waiting only for decoded bytes.  They sit beside the lane, not in
    # ``ready``, so one large unit does not stop the lane from claiming other work.
    byte_waiters: list = field(default_factory=list)


@dataclass(frozen=True)
class PhoneAllocation:
    """Hourly starts reserved for each phone-backed work class."""

    total: int
    linkedin_query: int
    linkedin_detail: int
    naukri: int
    healthy_phones: int
    effective_debts_per_page: float


def calculate_phone_allocation(healthy_phones, debts_per_page, *, pending=0,
                               retry_wait=0, oldest_age_seconds=0,
                               completed_recent=0, pages_recent=0,
                               linkedin_per_phone=None, naukri_per_phone=None,
                               search_floor_share=0.05):
    """Hourly phone capacity for LinkedIn search, LinkedIn detail and Naukri.

    LinkedIn and Naukri each get their OWN per-phone budget (PHONE_BOARD_HOURLY_BUDGET) times
    the healthy phones; neither is a share of the other. LinkedIn's budget is split between
    search and detail close to 1:k, where ``k`` is observed detail debts per search page.
    Recent completion deficit and an aging queue increase ``k``; they never go below the small
    search floor (a share of LinkedIn's budget).
    """
    phones = max(0, int(healthy_phones))
    if linkedin_per_phone is None:
        linkedin_per_phone = board_budget("linkedin")
    if naukri_per_phone is None:
        naukri_per_phone = board_budget("naukri")
    naukri = int(round(phones * max(0.0, float(naukri_per_phone))))
    linkedin = int(round(phones * max(0.0, float(linkedin_per_phone))))
    total = naukri + linkedin
    if total == 0:
        return PhoneAllocation(0, 0, 0, 0, phones, 0.0)
    open_debt = max(0, int(pending)) + max(0, int(retry_wait))
    observed = max(0.0, float(debts_per_page or 0.0))
    pages = max(0, int(pages_recent))
    if pages:
        arrival = observed * pages
        deficit_per_page = max(0.0, arrival - max(0, int(completed_recent))) / pages
        observed += min(5.0, deficit_per_page)
    if oldest_age_seconds >= 1200:
        observed = max(observed, 15.0)
    elif oldest_age_seconds >= 300:
        observed = max(observed, 10.0)
    if not open_debt and observed <= 0:
        return PhoneAllocation(total, linkedin, 0, naukri, phones, 0.0)
    observed = max(1.0, observed)
    search_floor = max(1, int(linkedin * max(0.0, search_floor_share))) if linkedin else 0
    query = max(search_floor, int(linkedin / (1.0 + observed)))
    query = min(linkedin, query)
    detail = max(0, linkedin - query)
    return PhoneAllocation(total, query, detail, naukri, phones, observed)


class ByteBudget:
    """Non-blocking weighted reservation; workers never wait on admission gates."""

    def __init__(self, total):
        self.total = int(total)
        self.used = 0
        # Bytes kept free for the oldest unit that is waiting for bytes.  Without it, a stream
        # of small units could keep the budget busy forever and a large unit would never fit.
        self.held = 0
        self._lock = threading.Lock()

    def try_acquire(self, amount, *, priority=False):
        amount = min(self.total, max(1, int(amount)))
        with self._lock:
            held = 0 if priority else self.held
            if self.used + amount + held > self.total:
                return 0
            self.used += amount
            return amount

    def hold(self, amount):
        with self._lock:
            self.held = min(self.total, max(0, int(amount or 0)))

    def release(self, amount):
        with self._lock:
            self.used = max(0, self.used - int(amount or 0))


class ContinuousDispatcher:
    """One process-wide request broker with durable per-item ownership."""

    def __init__(self, db=None):
        self.db = db or Database()
        self.owner = f"dispatcher-{uuid.uuid4().hex[:12]}"
        self.max_workers = int(getattr(Config, "DISPATCH_MAX_REQUESTS", 32))
        self.handoff = queue.Queue(maxsize=int(getattr(Config, "DISPATCH_RESULT_HANDOFF", 2)))
        self.executor = ThreadPoolExecutor(max_workers=self.max_workers,
                                           thread_name_prefix="source-unit")
        self.stop_event = threading.Event()
        self.thread = None
        self.processor = None
        self._futures = {}
        self._inflight = defaultdict(int)
        self._last_no_attempt = {}
        self._phone_allocation_cached_at = 0.0
        self._phone_allocation_cached = None
        # Consecutive fetch exceptions per recurring board ((kind, id) -> count).  Boards have
        # no durable attempt counter, and a process restart resetting it only means one more
        # short backoff before the cap is reached again.
        self._board_fetch_errors = {}
        self._host_cpu_sampled_at = 0.0
        # WFQ system virtual time: the tag of the last lane picked by fair-share order.
        self._vtime = 0.0
        self._last_pick_urgent = False
        # Health coalescing: source -> ((ok, outcome), monotonic time written); pending holds
        # the newest skipped write per source so it can be flushed later.
        self._health_written = {}
        self._health_pending = {}
        # (monotonic, process CPU seconds) samples for the whole-process CPU backstop.
        self._process_cpu_samples = deque()
        self.bytes = ByteBudget(int(getattr(Config, "DISPATCH_DECODED_BYTES",
                                            32 * 1024 * 1024)))
        self._lanes = self._build_lanes()
        # One-time migration: only page-one rows remain recurring roots. Continuations are
        # generated durably by the shared scan state machine.
        scans.migrate_page_targets(
            ["unstop", "internshala", "cutshort", "indeed", "linkedin", "naukri",
             "wellfound"])

    # --------------------------------------------------------------- lifecycle
    def start(self):
        if self.thread and self.thread.is_alive():
            return self
        self.processor = threading.Thread(target=self._process_loop, name="source-writer",
                                          daemon=True)
        self.thread = threading.Thread(target=self._dispatch_loop, name="source-dispatch",
                                       daemon=True)
        self.processor.start()
        self.thread.start()
        logger.info("Continuous source dispatcher started", extra={
            "event": "dispatcher_started", "service": "Dispatcher",
            "request_ceiling": self.max_workers, "handoff": self.handoff.maxsize,
            "lanes": [lane.name for lane in self._lanes],
            # A string mode is not in the ON/OFF switch report, so log what was resolved.
            "wellfound_route": wellfound_route(),
        })
        return self

    def stop(self, timeout=15.0):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=max(0.0, timeout / 2))
        self.executor.shutdown(wait=False, cancel_futures=False)
        if self.processor:
            self.processor.join(timeout=max(0.0, timeout / 2))
        self._flush_health(max_age=0.0)
        # A lane may have claimed one ready unit that never reached admission.  Do not make a
        # clean deploy wait for its lease to expire before another process can resume it.
        for lane in self._lanes:
            if lane.ready is not None:
                lane.ready.release()
                lane.ready = None
            for unit in lane.byte_waiters:
                unit.release()
            lane.byte_waiters = []

    # --------------------------------------------------------------- lanes
    def _build_lanes(self):
        lanes = []
        if Config.ATS_INGESTER_ENABLED:
            lanes.extend([
                Lane("ats", 6, lambda: self._claim_board("ats"), 10),
                Lane("ats-detail", 3, lambda: self._claim_detail("ats"), 8),
            ])
        if Config.WORKDAY_ENABLED:
            lanes.extend([
                Lane("workday", 2, lambda: self._claim_board("workday"), 10),
                Lane("workday-detail", 2, lambda: self._claim_detail("workday"), 8),
            ])
        if Config.NICHE_ENABLED:
            for provider in ("unstop", "internshala", "cutshort"):
                weight, gap = ((2, 20) if provider == "internshala" else (1, 30))
                lanes.append(Lane(provider, weight,
                                  lambda p=provider: self._claim_listing_provider(p), gap))
        if Config.JOBSPY_ENABLED:
            lanes.extend([
                Lane("indeed", 2, lambda: self._claim_jobspy("indeed"), 20),
                Lane("linkedin", 4, lambda: self._claim_jobspy("linkedin"), 10),
                Lane("linkedin-detail", 5, lambda: self._claim_detail("linkedin"), 8),
                Lane("naukri", 2, lambda: self._claim_jobspy("naukri"), 30),
            ])
        if Config.WELLFOUND_ENABLED or Config.WELLFOUND_FETCH_ONLY:
            lanes.extend([
                Lane("wellfound-broad", 5, lambda: self._claim_wellfound("broad"), 45),
                # Equal weights: both lanes share one 120/h route; at 5:1 the role lane got
                # ~20/h whenever broad also had work, below its ~36/h demand (515 roots/24 h).
                Lane("wellfound-role", 5, lambda: self._claim_wellfound("role"), 150),
            ])
        return lanes

    def _claim_wellfound(self, kind):
        scans.start_due_generations("wellfound", 4)
        rows = scans.claim("wellfound", 1, owner=self.owner, lease_seconds=300, kind=kind)
        if not rows:
            return None
        selected = rows[0]
        route, route_key, proxy_choice = "direct", "listing:wellfound", None
        if wellfound_route() == "phone":
            from src.sources.proxy_pool import get_pool
            proxy_choice = get_pool().choose(site="wellfound")
            if not proxy_choice or not proxy_choice[1]:
                # Never fall back to the server IP: the phone route was chosen on purpose.
                scans.release(selected["work_id"], owner=self.owner)
                self._record_no_attempt("wellfound", f"wellfound-{kind}", "no_healthy_phone")
                return None
            route, route_key = "phone", f"phone:{proxy_choice[0]}:wellfound"
        fetch_only = bool(Config.WELLFOUND_FETCH_ONLY and not Config.WELLFOUND_ENABLED)
        adapter = WellfoundAdapter(claimed_scan_work=selected, claim_owner=self.owner,
                                   fetch_only=fetch_only, proxy_choice=proxy_choice)
        deliver = bool(Config.WELLFOUND_ENABLED and Config.WELLFOUND_DELIVER and
                       int(selected.get("delivery_enabled", 1)))
        return Unit(
            f"wellfound-{kind}", "wellfound", adapter, deliver, route, route_key,
            lambda: scans.release(selected["work_id"], owner=self.owner),
            deadline_at=float(selected.get("deadline_at") or time.time()),
            estimated_seconds=5.0 if route == "phone" else 2.0,
            estimated_bytes=2 * 1024 * 1024,
            ingest_enabled=not fetch_only,
            provider="wellfound",
            retry=self._scan_retry(selected["work_id"]),
            expire_at=float(selected.get("deadline_at") or 0) or None,
        )

    def _claim_board(self, kind):
        page_rows = board_scans.claim(kind, 1, owner=self.owner, lease_seconds=300)
        if page_rows:
            page = page_rows[0]
            row = page["board"]
            if kind == "ats":
                code = str(row.get("ats") or row.get("id") or "ats").split(":", 1)[0]
                route_key = f"ats:{code.lower()}"
                adapter = AtsAdapter(
                    claim_owner=self.owner, drain_details=False,
                    claimed_scan_work=page)
                deliver = bool(Config.ATS_DELIVER)
                from src.sources.ats import ATS_NAME
                provider = ATS_NAME.get(str(row.get("ats") or code), code)
            else:
                host = str(row.get("host") or "workday").lower()
                tenant = str(row.get("tenant") or row["id"]).lower()
                route_key = f"workday:{host}:{tenant}"
                adapter = WorkdayAdapter(
                    claim_owner=self.owner, drain_details=False,
                    claimed_scan_work=page)
                deliver = bool(Config.WORKDAY_DELIVER)
                provider = "workday"
            return Unit(
                kind, kind, adapter, deliver, "direct", route_key,
                lambda: board_scans.release(page["work_id"], owner=self.owner),
                deadline_at=float(page.get("deadline_at") or time.time()),
                estimated_seconds=2.0,
                estimated_bytes=4 * 1024 * 1024,
                provider=provider,
                retry=self._board_page_retry(page["work_id"]),
                expire_at=float(page.get("deadline_at") or 0) or None)

        rows = boards.claim_due_boards(kind, 1, owner=self.owner, lease_seconds=300)
        if not rows:
            return None
        row = rows[0]
        code = (str(row.get("ats") or row.get("id") or "ats").split(":", 1)[0]
                if kind == "ats" else None)
        from src.sources.ats import OFFSET_PAGED
        if kind == "workday" or code.lower() in OFFSET_PAGED or (
                code.lower() == "lv" and bool(getattr(Config, "DISPATCH_LEVER_PAGED", True))):
            if kind == "ats":
                from src.sources.ats import ATS_NAME
                provider = ATS_NAME.get(code, code)
            else:
                provider = "workday"
            board_scans.start(kind, row, provider=provider)
            page_rows = board_scans.claim(kind, 1, owner=self.owner, lease_seconds=300)
            if not page_rows:
                return None
            page = page_rows[0]
            if kind == "ats":
                route_key = f"ats:{code.lower()}"
                adapter = AtsAdapter(
                    claim_owner=self.owner, drain_details=False,
                    claimed_scan_work=page)
                deliver = bool(Config.ATS_DELIVER)
                from src.sources.ats import ATS_NAME
                provider = ATS_NAME.get(str(row.get("ats") or code), code)
            else:
                host = str(row.get("host") or "workday").lower()
                tenant = str(row.get("tenant") or row["id"]).lower()
                route_key = f"workday:{host}:{tenant}"
                adapter = WorkdayAdapter(
                    claim_owner=self.owner, drain_details=False,
                    claimed_scan_work=page)
                deliver = bool(Config.WORKDAY_DELIVER)
                provider = "workday"
            return Unit(
                kind, kind, adapter, deliver, "direct", route_key,
                lambda: board_scans.release(page["work_id"], owner=self.owner),
                deadline_at=float(page.get("deadline_at") or time.time()),
                estimated_seconds=2.0,
                estimated_bytes=4 * 1024 * 1024,
                provider=provider,
                retry=self._board_page_retry(page["work_id"]),
                expire_at=float(page.get("deadline_at") or 0) or None)

        if kind == "ats":
            # Every tenant of one ATS vendor reaches the same public API host.  Company-slug
            # keys would accidentally multiply the vendor's four-request allowance.
            route_key = f"ats:{code.lower()}"
            adapter = AtsAdapter(claimed_boards=rows, claim_owner=self.owner,
                                 drain_details=False)
            deliver = bool(Config.ATS_DELIVER)
        else:
            host = str(row.get("host") or "workday").lower()
            tenant = str(row.get("tenant") or row["id"]).lower()
            route_key = f"workday:{host}:{tenant}"
            adapter = WorkdayAdapter(claimed_boards=rows, claim_owner=self.owner,
                                     drain_details=False)
            deliver = bool(Config.WORKDAY_DELIVER)
        provider = (str(row.get("ats") or "ats") if kind == "ats" else "workday")
        if kind == "ats":
            from src.sources.ats import ATS_NAME
            provider = ATS_NAME.get(provider, provider)
        if kind != "ats":
            estimated_bytes = 2 * 1024 * 1024
        elif code.lower() == "as":
            # Ashby is one unpageable stream.  Its reservation is also its hard decoded
            # limit (request_scope), so a bounded share keeps memory safe without making
            # the board wait for an empty budget.
            estimated_bytes = int(getattr(Config, "DISPATCH_ASHBY_DECODED_BYTES",
                                          8 * 1024 * 1024))
        else:
            estimated_bytes = 4 * 1024 * 1024
        board_key = (kind, row["id"])
        return Unit(kind, kind, adapter, deliver, "direct", route_key,
                    lambda: boards.release_board_claim(kind, row["id"], owner=self.owner),
                    deadline_at=float(row.get("next_poll_at") or time.time()),
                    estimated_seconds=4.0, estimated_bytes=estimated_bytes,
                    provider=provider,
                    retry=lambda error: self._retry_board(board_key),
                    on_fetch_ok=lambda: self._board_fetch_errors.pop(board_key, None))

    def _claim_listing_provider(self, provider):
        scans.start_due_generations(provider, 4)
        rows = scans.claim(provider, 1, owner=self.owner, lease_seconds=300)
        if not rows:
            return None
        row = rows[0]
        adapter = NicheAdapter(
            sources=[provider], max_targets=1, detail_budget=0,
            claimed_scan_work=row, claim_owner=self.owner,
        )
        deliver = bool(Config.NICHE_DELIVER and int(row.get("delivery_enabled", 1)))
        return Unit(provider, "niche", adapter, deliver, "direct",
                    f"listing:{provider}",
                    lambda: scans.release(row["work_id"], owner=self.owner),
                    deadline_at=float(row.get("deadline_at") or time.time()),
                    estimated_seconds=2.0, estimated_bytes=1024 * 1024,
                    provider=provider, retry=self._scan_retry(row["work_id"]),
                    expire_at=float(row.get("deadline_at") or 0) or None)

    def _claim_jobspy(self, provider):
        route = "direct" if provider == "indeed" else "phone"
        scans.start_due_generations(provider, 4)
        rows = scans.claim(provider, 1, owner=self.owner, lease_seconds=300)
        if not rows:
            return None
        row = rows[0]
        proxy_choice = None
        if route == "phone":
            from src.sources.proxy_pool import get_pool
            proxy_choice = get_pool().choose(site=provider)
            if not proxy_choice[1]:
                if bool(getattr(Config, "JOBSPY_ALLOW_DIRECT", False)):
                    # Measurement-only residential fallback. Production leaves the switch OFF,
                    # so a dead phone can never burn the fixed OCI datacenter address.
                    route = "direct"
                    proxy_choice = None
                else:
                    scans.release(row["work_id"], owner=self.owner)
                    self._record_no_attempt(provider, provider, "no_healthy_phone")
                    return None
        route_key = (f"phone:{proxy_choice[0]}:{provider}" if proxy_choice
                     else f"direct:{provider}")
        adapter = JobSpyAdapter(
            max_targets=1, proxied_per_tick=1, lane=provider,
            claimed_scan_work=row, claim_owner=self.owner, proxy_choice=proxy_choice,
        )
        deliver = bool(Config.JOBSPY_DELIVER and int(row.get("delivery_enabled", 1)))
        return Unit(provider, "jobspy", adapter, deliver, route,
                    route_key,
                    lambda: scans.release(row["work_id"], owner=self.owner),
                    deadline_at=float(row.get("deadline_at") or time.time()),
                    estimated_seconds=5.0 if route == "phone" else 2.0,
                    estimated_bytes=1024 * 1024, provider=provider,
                    retry=self._scan_retry(row["work_id"]),
                    expire_at=float(row.get("deadline_at") or 0) or None)

    def _claim_detail(self, provider):
        # Deadline projection is local and indexed. Close stale debts before choosing a phone
        # or constructing a route-admitted unit, so they consume no proxy or rate allowance.
        try:
            expired = detail_work.expire_due(provider, limit=256)
            if provider == "linkedin":
                for row in expired:
                    DetailAdapter._settle_linkedin_seen(row.get("payload") or {})
        except Exception:
            logger.exception("Detail expiry sweep failed open", extra={
                "event": "detail_expiry_failed", "service": "Dispatcher",
                "provider": provider,
            })
        if not detail_work.has_ready(provider):
            return None
        proxy_choice = None
        route = "phone" if provider == "linkedin" else "direct"
        if provider == "linkedin":
            from src.sources.proxy_pool import get_pool
            proxy_choice = get_pool().choose(site="linkedin")
            if not proxy_choice[1]:
                if bool(getattr(Config, "JOBSPY_ALLOW_DIRECT", False)):
                    route = "direct"
                    proxy_choice = None
                else:
                    self._record_no_attempt("linkedin", "linkedin-detail", "no_healthy_phone")
                    return None
        rows = detail_work.claim(provider, 1, lease_seconds=300)
        if not rows:
            return None
        row = rows[0]
        if row.get("late_alert_due"):
            now = time.time()
            alert_key = ("detail", provider, "late_alert")
            if now - self._last_no_attempt.get(alert_key, 0) >= 300:
                self._last_no_attempt[alert_key] = now
                snapshot = detail_work.flow_snapshot(provider)
                try_admin_alert(lambda client: client.send_admin_alert(
                    "<b>Detail work is late</b>\n\n"
                    f"Provider: <code>{provider}</code>\n"
                    f"Oldest open debt: <b>{snapshot['oldest_age_seconds'] // 60}m</b>\n"
                    f"Pending: <b>{snapshot['pending']}</b>; retry: "
                    f"<b>{snapshot['retry_wait']}</b>.\n"
                    "Delivery remains blocked until evidence is checked or freshness expires."
                ))
        deliver = bool(Config.ATS_DELIVER if provider == "ats" else
                       Config.WORKDAY_DELIVER if provider == "workday" else
                       Config.JOBSPY_DELIVER)
        if provider == "linkedin":
            target = ((row.get("payload") or {}).get("target") or {})
            deliver = bool(deliver and int(target.get("delivery_enabled", 1)))
        if proxy_choice:
            route_key = f"phone:{proxy_choice[0]}:linkedin"
        elif provider == "linkedin":
            route_key = "direct:linkedin"
        elif provider == "ats":
            board = (row.get("payload") or {}).get("board") or {}
            code = str(board.get("id") or "ats").split(":", 1)[0].lower()
            route_key = f"ats:{code}"
        else:
            board = (row.get("payload") or {}).get("board") or {}
            host = str(board.get("host") or "workday").lower()
            tenant = str(board.get("tenant") or board.get("id") or "unknown").lower()
            route_key = f"workday:{host}:{tenant}"
        return Unit(f"{provider}-detail", provider,
                    DetailAdapter(provider, claimed_work=row, proxy_choice=proxy_choice),
                    deliver, route, route_key,
                    lambda: detail_work.release(row["work_key"]),
                    deadline_at=float(row.get("next_attempt_at") or time.time()),
                    estimated_seconds=4.0 if route == "phone" else 2.0,
                    estimated_bytes=256 * 1024, provider=provider,
                    retry=lambda error: detail_work.retry(row["work_key"], error=error))

    # --------------------------------------------------------------- fetch-exception backoff
    def _scan_retry(self, work_id):
        return lambda error: scans.retry(
            work_id, owner=self.owner, outcome="failed", error=error,
            failure_kind="fetch_exception", classify_provider=False)

    def _board_page_retry(self, work_id):
        return lambda error: board_scans.retry(
            work_id, owner=self.owner, failure_kind="fetch_exception", error=error)

    def _retry_board(self, board_key):
        """Recurring boards are never dead; at the alert threshold they report "dead" once so
        the operator hears about it, while the board keeps retrying at the maximum backoff."""
        attempts = self._board_fetch_errors.get(board_key, 0) + 1
        self._board_fetch_errors[board_key] = attempts
        delay = boards.retry_board_claim(
            board_key[0], board_key[1], owner=self.owner, attempts=attempts,
            base_seconds=int(getattr(Config, "DISPATCH_FETCH_ERROR_BOARD_BASE_S", 60)),
            max_seconds=int(getattr(Config, "DISPATCH_FETCH_ERROR_BOARD_MAX_S", 3600)))
        if delay is None:
            return None
        threshold = int(getattr(Config, "DISPATCH_FETCH_ERROR_ALERT_ATTEMPTS", 8))
        return "dead" if attempts == threshold else "retry_wait"

    def _after_fetch_error(self, unit, error):
        """Back the failed unit off (unit only), or release it when backoff does not apply."""
        provider = unit.provider or unit.source_name
        stopping = isinstance(error, RuntimeError) and str(error) == "dispatcher_stopping"
        backoff_on = bool(getattr(Config, "DISPATCH_FETCH_ERROR_BACKOFF", True))
        if (stopping or unit.retry is None or not isinstance(error, Exception)
                or not backoff_on):
            # A deploy stop is not a failure of the unit, and a non-Exception (KeyboardInterrupt,
            # SystemExit) must not be turned into a backoff either.
            unit.release()
            result = ("backoff_off" if not backoff_on and not stopping
                      and unit.retry is not None and isinstance(error, Exception)
                      else "released")
            metrics.fetch_exceptions.labels(provider=provider, lane=unit.lane,
                                            result=result).inc()
            return
        try:
            state = unit.retry(f"{type(error).__name__}: {error}"[:300])
        except Exception:
            logger.exception("Fetch-error backoff failed; releasing the unit", extra={
                "event": "dispatcher_backoff_failed", "service": "Dispatcher",
                "lane": unit.lane, "provider": provider})
            unit.release()
            return
        dead = state in {"dead", "freshness_expired"}
        metrics.fetch_exceptions.labels(provider=provider, lane=unit.lane,
                                        result="dead" if dead else "backoff").inc()
        if not dead:
            return
        now = time.time()
        key = ("fetch_exception", provider, unit.lane)
        if now - self._last_no_attempt.get(key, 0) < 300:
            return
        self._last_no_attempt[key] = now
        target = self._unit_target(unit)
        try_admin_alert(lambda client: client.send_admin_alert(
            "<b>Fetch keeps failing inside the feed</b>\n\n"
            f"Provider: <code>{provider}</code> - lane <code>{unit.lane}</code>\n"
            f"Target: <code>{target}</code>\n"
            f"Error: <code>{type(error).__name__}</code>\n"
            "The unit reached its retry limit. This is a code or payload problem, "
            "not a provider block."
        ))

    def _phone_allocation(self, *, now=None):
        now = time.time() if now is None else float(now)
        refresh = float(getattr(Config, "DISPATCH_PHONE_ALLOCATION_REFRESH_S", 10.0))
        cached = getattr(self, "_phone_allocation_cached", None)
        cached_at = float(getattr(self, "_phone_allocation_cached_at", 0.0))
        if cached is not None and now - cached_at < refresh:
            return cached
        from src.sources.proxy_pool import get_pool
        pool = get_pool()
        labels = list(pool.healthy_labels(now=now))
        phone_states = pool.stats(now=now)
        self._observe_phone_outage(phone_states, now=now)
        phones = len(labels)
        snapshot = detail_work.flow_snapshot("linkedin", now=now)
        allocation = calculate_phone_allocation(
            phones, snapshot["debts_per_page"], pending=snapshot["pending"],
            retry_wait=snapshot["retry_wait"],
            oldest_age_seconds=snapshot["oldest_age_seconds"],
            completed_recent=snapshot["completed_recent"], pages_recent=snapshot["pages"],
            linkedin_per_phone=board_budget("linkedin"),
            naukri_per_phone=board_budget("naukri"),
            search_floor_share=float(getattr(
                Config, "DISPATCH_LINKEDIN_SEARCH_FLOOR_SHARE", 0.05)),
        )
        self._phone_allocation_cached = allocation
        self._phone_allocation_cached_at = now
        metrics.phone_detail_debts_per_page.set(snapshot["debts_per_page"])
        for kind, value in (("linkedin_query", allocation.linkedin_query),
                            ("linkedin_detail", allocation.linkedin_detail),
                            ("naukri", allocation.naukri)):
            metrics.phone_capacity_allocation.labels(kind).set(value)
        self._publish_phone_budgets(labels, phone_states=phone_states, now=now)
        return allocation

    def _observe_phone_outage(self, phone_states, *, now):
        """Alert once after 30 minutes with no confirmed phone, and once on recovery."""
        if not phone_states:
            return
        confirmed = [row for row in phone_states if row.get("confirmed_healthy")]
        alerted = bool(getattr(self, "_phone_outage_alerted", False))
        if confirmed:
            self._phone_outage_started_at = None
            if alerted:
                self._phone_outage_alerted = False
                label = str(confirmed[0].get("proxy") or "a phone")
                try_admin_alert(lambda client: client.send_phone_pool_recovered_alert(label))
            return
        started = getattr(self, "_phone_outage_started_at", None)
        if started is None:
            self._phone_outage_started_at = float(now)
            return
        if not alerted and float(now) - float(started) >= 30 * 60:
            # Once per episode, even if the best-effort notification endpoint is down.
            self._phone_outage_alerted = True
            minutes = max(30, int((float(now) - float(started)) // 60))
            try_admin_alert(lambda client: client.send_phone_pool_outage_alert(
                minutes, phone_states))

    @staticmethod
    def _publish_phone_budgets(labels, *, phone_states=(), now=None):
        """Per-board budgets (all healthy phones together), and each phone's live rate."""
        try:
            controller = phone_rates.get_controller()
            budgets = dict(getattr(Config, "PHONE_BOARD_HOURLY_BUDGET", {}) or {})
            for board in budgets:
                budget = phone_rates.board_budget(board)
                metrics.phone_board_budget.labels(board).set(budget)
                # The whole-fleet budget next to the dynamic class split above.
                metrics.phone_capacity_allocation.labels(f"{board}_budget").set(
                    budget * len(labels))
                for label in labels:
                    metrics.phone_board_rate.labels(label, board).set(
                        controller.rate(label, board, now=now))
            for label, board, rate, _budget in controller.snapshot():
                metrics.phone_board_rate.labels(label, board).set(rate)
            for label in labels:
                latency = controller.latency_s(label)
                if latency is not None:
                    metrics.phone_latency_ewma.labels(label).set(latency)
            for row in phone_states:
                label = str(row.get("proxy") or "")
                current = str(row.get("state") or "closed")
                if not label:
                    continue
                for state in ("closed", "open", "half_open"):
                    metrics.phone_health_state.labels(label, state).set(
                        1 if state == current else 0)
        except Exception:
            # Observability is best-effort; it must never refuse a phone start.
            logger.debug("phone budget metrics failed", exc_info=True)

    def _record_no_attempt(self, provider, lane, reason):
        now = time.time()
        key = (provider, lane, reason)
        if now - self._last_no_attempt.get(key, 0) < 60:
            return
        self._last_no_attempt[key] = now
        metrics.work_units.labels(provider=provider, lane=lane, outcome="no_attempt").inc()
        logger.warning("Dispatcher work blocked before attempt", extra={
            "event": "dispatcher_no_attempt", "service": "Dispatcher",
            "provider": provider, "lane": lane, "reason": reason,
        })

    # --------------------------------------------------------------- admission
    def _admit(self, unit, *, priority=False):
        """Try every admission gate once; record which gate refused the unit.

        ``priority`` lets the oldest byte waiter use bytes that are held free for it.
        """
        unit.admission_wait = 0.0
        unit.blocked_on = ""
        if len(self._futures) >= self.max_workers:
            unit.admission_wait = 0.05
            unit.blocked_on = "capacity"
            return False
        now = time.time()
        if unit.route == "direct":
            limit = self.max_workers
            if unit.route_key.startswith("workday:"):
                limit = int(getattr(Config, "DISPATCH_WORKDAY_TENANT_INFLIGHT", 1))
            elif unit.route_key == "ats:lv":
                limit = int(getattr(Config, "DISPATCH_LEVER_HOST_INFLIGHT", 2))
            elif unit.route_key.startswith("ats:"):
                limit = int(getattr(Config, "DISPATCH_ATS_HOST_INFLIGHT", 4))
            elif unit.route_key in {"direct:indeed", "direct:linkedin", "direct:naukri",
                                    "listing:internshala",
                                    "listing:unstop", "listing:cutshort",
                                    "listing:wellfound"}:
                limit = (1 if unit.route_key == "listing:wellfound" else
                         int(getattr(Config, "DISPATCH_AGGREGATOR_HOST_INFLIGHT", 2)))
            if self._inflight[unit.route_key] >= limit:
                unit.admission_wait = 0.05
                unit.blocked_on = "route"
                return False
        else:
            label = unit.route_key.split(":", 2)[1]
            if self._inflight[f"phone:{label}"] >= 1:
                unit.admission_wait = 0.05
                unit.blocked_on = "route"
                return False

        reservation = self.bytes.try_acquire(unit.estimated_bytes, priority=priority)
        if not reservation:
            unit.admission_wait = 0.05
            unit.blocked_on = "bytes"
            return False
        unit.byte_reservation = reservation
        allowed, wait = self._claim_start_tokens(unit, now=now)
        if not allowed:
            self.bytes.release(unit.byte_reservation)
            unit.byte_reservation = 0
            unit.admission_wait = max(0.01, float(wait or 0.01))
            unit.blocked_on = "tokens"
            return False
        return True

    def _claim_start_tokens(self, unit, *, now=None):
        """Charge one actual HTTP start to the unit's route and global contracts."""
        now = time.time() if now is None else float(now)
        claims = []
        if unit.route == "direct":
            host_gap = float(
                getattr(Config, "WELLFOUND_START_GAP_S", 30.0)
                if unit.route_key == "listing:wellfound"
                else getattr(Config, "DISPATCH_HOST_START_GAP_S", 0.25)
            )
            if (unit.route_key.startswith("ats:") or
                    unit.route_key.startswith("workday:") or
                    unit.route_key in {"direct:indeed", "direct:linkedin", "direct:naukri",
                                       "listing:internshala",
                                       "listing:unstop", "listing:cutshort",
                                       "listing:wellfound"}):
                claims.append({
                    "scope_type": "direct_host", "scope_id": unit.route_key,
                    "capacity": 1, "refill_per_second": 1.0 / max(host_gap, 0.001),
                    "min_start_gap_seconds": host_gap,
                })
            direct_rate = float(getattr(Config, "DISPATCH_DIRECT_REQUESTS_PER_SECOND", 5.95))
            claims.append({
                "scope_type": "contract", "scope_id": "dispatcher:direct",
                "capacity": 1, "refill_per_second": direct_rate,
                "min_start_gap_seconds": 1.0 / direct_rate,
            })
        else:
            label = unit.route_key.split(":", 2)[1]
            provider = unit.route_key.rsplit(":", 1)[-1]
            pace = float(getattr(Config, "JOBSPY_PROXY_PACE_SECONDS", 1.6))
            refresh_wait = min(60.0, float(
                getattr(Config, "DISPATCH_PHONE_ALLOCATION_REFRESH_S", 10.0)))
            # The phone itself: only the physical start gap (stretched when the link is slow).
            # The hourly volume is budgeted per board.
            gap = phone_rates.get_controller().effective_gap(label, pace)
            claims.append({
                "scope_type": "device", "scope_id": label,
                "capacity": 1, "refill_per_second": 1.0 / max(gap, 0.001),
                "min_start_gap_seconds": gap,
            })
            budget_claim = self._phone_budget_claim(label, provider, now=now)
            if budget_claim is None:
                return False, refresh_wait
            claims.append(budget_claim)
            if provider in {"linkedin", "naukri"}:
                allocation = self._phone_allocation(now=now)
                work_class = ("linkedin_detail" if unit.lane == "linkedin-detail" else
                              "naukri" if unit.lane == "naukri" else "linkedin_query")
                class_hourly = float(getattr(allocation, work_class))
                if class_hourly <= 0:
                    return False, refresh_wait
                claims.append({
                    "scope_type": "contract", "scope_id": f"phone-class:{work_class}",
                    "capacity": 1, "refill_per_second": class_hourly / 3600.0,
                    "min_start_gap_seconds": 3600.0 / class_hourly,
                })
            if provider == "naukri":
                cap = float((getattr(Config, "PROXY_SITE_HOURLY_CAP", {}) or {}).get(
                    "naukri", 300))
                claims.append({
                    "scope_type": "phone_route", "scope_id": f"{label}:naukri",
                    "capacity": cap, "refill_per_second": cap / 3600.0,
                    "rolling_window_seconds": 3600, "rolling_max_starts": int(cap),
                })
        global_gap = float(getattr(Config, "DISPATCH_GLOBAL_START_GAP_S", 0.05))
        claims.append({
            "scope_type": "contract", "scope_id": "dispatcher:global-start",
            "capacity": 1, "refill_per_second": 1.0 / max(0.001, global_gap),
            "min_start_gap_seconds": global_gap,
        })
        return health.claim_rate_bundle(claims, now=now)

    @staticmethod
    def _phone_budget_claim(label, board, *, now=None):
        """The (phone, board) hourly budget claim, at the adaptive rate.  None = no budget.

        The bucket holds at most PHONE_BUDGET_BURST_S of the rate, and a rolling-hour ledger
        makes the rate a hard hourly ceiling even for a full bucket.  ``contract`` scope, not
        ``phone_route``: the ``phone_route`` row for (phone, board) is the block circuit and
        Naukri's PROXY_SITE_HOURLY_CAP ledger, and one bundle must not claim a row twice.
        """
        rate = phone_rates.get_controller().rate(label, board, now=now)
        if rate <= 0:
            return None
        burst_s = max(0.0, float(getattr(Config, "PHONE_BUDGET_BURST_S", 300.0)))
        claim = {
            "scope_type": "contract", "scope_id": f"phone-budget:{label}:{board}",
            "capacity": max(1.0, rate * burst_s / 3600.0),
            "refill_per_second": rate / 3600.0,
            "rolling_window_seconds": 3600, "rolling_max_starts": max(1, int(rate)),
        }
        if board == "wellfound":
            # The same per-IP pace Wellfound gets from the server IP today.
            claim["min_start_gap_seconds"] = float(
                getattr(Config, "WELLFOUND_START_GAP_S", 30.0))
        return claim

    def _wait_for_subrequest(self, unit):
        """A paginated board may start another request only after the broker admits it."""
        while not self.stop_event.is_set():
            allowed, wait = self._claim_start_tokens(unit)
            if allowed:
                return
            self.stop_event.wait(max(0.01, min(float(wait or 0.01), 60.0)))
        raise RuntimeError("dispatcher_stopping")

    def _mark_started(self, unit):
        self._inflight[unit.route_key] += 1
        if unit.route == "phone":
            self._inflight[":".join(unit.route_key.split(":")[:2])] += 1

    def _mark_finished(self, unit):
        self._inflight[unit.route_key] = max(0, self._inflight[unit.route_key] - 1)
        if unit.route == "phone":
            key = ":".join(unit.route_key.split(":")[:2])
            self._inflight[key] = max(0, self._inflight[key] - 1)

    # --------------------------------------------------------------- execution
    def _fetch(self, unit):
        started = time.perf_counter()
        cpu_started = time.thread_time()
        try:
            from src.dispatch.request_gate import request_scope
            with run_context(f"dispatch_{unit.lane}"), \
                    request_scope(lambda: self._wait_for_subrequest(unit),
                                  decoded_limit=unit.byte_reservation):
                raws = unit.adapter.fetch()
            return Fetched(unit, raws, int((time.perf_counter() - started) * 1000))
        except BaseException as exc:
            return Fetched(unit, [], int((time.perf_counter() - started) * 1000), exc)
        finally:
            # This thread's own CPU (parsing, gates, adapter work), not time spent waiting.
            metrics.add_unit_cpu(unit.provider or unit.source_name, unit.lane, "fetch",
                                 time.thread_time() - cpu_started)

    def _dispatch_loop(self):
        while not self.stop_event.is_set():
            if not self._dispatch_once():
                self.stop_event.wait(self._next_wake_delay())
        # Requests already in flight are bounded by their source timeout. Keep collecting them
        # after shutdown is requested so the writer can release their leases and byte budget.
        while self._futures:
            if not self._collect_finished(force=True):
                self.stop_event.wait(0.05)

    def _multi_start_attempts(self):
        configured = int(getattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 0))
        return configured if configured > 0 else max(1, 2 * len(self._lanes))

    def _dispatch_once(self):
        """One broker pass: collect results, start byte waiters, then lane heads.

        A refused head (route full, start gap not due, no bytes) is parked and the pass goes on
        to the next lane, up to ``_multi_start_attempts()`` selections.  Parked heads carry a
        ``blocked_until`` and empty lanes an ``idle_until``, so neither is selected or claimed
        again within the same pass; every start still passes every admission gate.
        """
        self._maybe_sample_host_cpu()
        progressed = self._collect_finished()
        if self._admit_byte_waiters():
            progressed = True
        for _attempt in range(self._multi_start_attempts()):
            if len(self._futures) >= self.max_workers:
                break
            unit = self._next_unit()
            if unit is None:
                break
            if self._admit(unit):
                self._start(unit)
                progressed = True
            else:
                self._park(unit)
        return progressed

    def _maybe_sample_host_cpu(self):
        now = time.monotonic()
        interval = float(getattr(Config, "DISPATCH_HOST_CPU_SAMPLE_S", 15.0))
        if now - getattr(self, "_host_cpu_sampled_at", 0.0) >= interval:
            self._host_cpu_sampled_at = now
            metrics.sample_host_cpu()

    def _start(self, unit):
        self._mark_started(unit)
        self._note_lane_started(unit)
        try:
            future = self.executor.submit(self._fetch, unit)
            self._futures[future] = unit
        except Exception:
            self._mark_finished(unit)
            self.bytes.release(unit.byte_reservation)
            unit.byte_reservation = 0
            unit.release()
            raise

    def _park(self, unit):
        """Keep a refused unit without letting a byte shortage block its whole lane.

        A unit that waits only for decoded bytes moves to the lane's bounded waiter list, and
        the lane may claim other work at once.  Other refusals (route in-flight, start tokens)
        clear within seconds, so those units stay at the lane head as before.
        """
        now = time.time()
        lane = next((item for item in self._lanes if item.name == unit.lane), None)
        waiters = max(0, int(getattr(Config, "DISPATCH_LANE_BYTE_WAITERS", 2)))
        if lane is not None and unit.blocked_on == "bytes" and len(lane.byte_waiters) < waiters:
            unit.byte_wait_since = unit.byte_wait_since or now
            unit.retry_at = now + unit.admission_wait
            lane.byte_waiters.append(unit)
        elif lane is None or lane.ready is not None:
            unit.release()
        else:
            lane.ready = unit
            lane.ready_since = lane.ready_since or now
            lane.blocked_until = now + unit.admission_wait

    def _admit_byte_waiters(self):
        """Start byte waiters oldest-first; keep bytes free for the oldest one.

        The hold is what guarantees a large unit (an Ashby board) eventually runs: once it has
        waited ``DISPATCH_BYTE_HOLD_AFTER_S``, smaller units may only take bytes that leave room
        for it.  Before that, free bytes go to whatever fits, so no byte sits idle for a unit
        that may get its turn a moment later anyway.
        """
        waiting = sorted(((lane, unit) for lane in self._lanes for unit in lane.byte_waiters),
                         key=lambda item: item[1].byte_wait_since)
        if not waiting:
            self.bytes.hold(0)
            return False
        now = time.time()
        progressed = False
        grace = float(getattr(Config, "DISPATCH_BYTE_HOLD_AFTER_S", 2.0))

        def holder_of(units):
            # The hold always belongs to the oldest waiter that is still short of bytes after
            # the grace period, and only that waiter may use the held bytes.
            return next((unit for unit in units if unit.blocked_on == "bytes" and
                         now - unit.byte_wait_since >= grace), None)

        max_wait = float(getattr(Config, "DISPATCH_BYTE_WAITER_MAX_S", 240.0))
        for lane, unit in list(waiting):
            if now - unit.byte_wait_since >= max_wait:
                lane.byte_waiters.remove(unit)
                waiting.remove((lane, unit))
                unit.release()
                logger.warning("Byte waiter released before its lease expired", extra={
                    "event": "dispatcher_byte_waiter_released", "service": "Dispatcher",
                    "lane": unit.lane, "provider": unit.provider,
                    "waited_s": round(now - unit.byte_wait_since, 1)})
        holder = holder_of(unit for _lane, unit in waiting)
        for lane, unit in waiting:
            if len(self._futures) >= self.max_workers:
                break
            if unit.retry_at > now:
                continue
            if self._admit(unit, priority=unit is holder):
                lane.byte_waiters.remove(unit)
                self._start(unit)
                progressed = True
            else:
                unit.retry_at = now + unit.admission_wait
        # Hold only for a waiter that is still short of bytes.  A waiter paused by a route
        # gap would otherwise keep bytes idle that other lanes could use.
        holder = holder_of(unit for lane, unit in waiting if unit in lane.byte_waiters)
        self.bytes.hold(holder.estimated_bytes if holder is not None else 0)
        return progressed

    def _next_unit(self):
        if not self._lanes:
            return None
        now = time.time()
        idle_backoff = max(0.0, float(getattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 1.0)))
        for lane in self._lanes:
            if (lane.ready is None and lane.blocked_until <= now
                    and lane.idle_until <= now):
                lane.ready = lane.claim()
                if lane.ready is not None:
                    lane.ready_since = now
                    lane.idle_until = 0.0
                    # A lane that was empty re-joins at the current virtual time: idle time is
                    # not saved up as credit for a burst.
                    lane.virtual_finish = max(lane.virtual_finish, getattr(self, "_vtime", 0.0))
                    metrics.dispatch_claims.labels(lane=lane.name, result="hit").inc()
                else:
                    lane.idle_until = now + idle_backoff
                    metrics.dispatch_claims.labels(lane=lane.name, result="empty").inc()
            if lane.ready is None:
                lane.ready_since = 0.0
        ready = [lane for lane in self._lanes
                 if lane.ready is not None and lane.blocked_until <= now]
        if not ready:
            return None
        starved = [lane for lane in ready
                   if now - (lane.last_served_at or lane.ready_since) >= lane.max_service_gap]
        wfq = self._selector() == "wfq"
        if starved:
            lane = max(starved,
                       key=lambda item: now - (item.last_served_at or item.ready_since))
            metrics.dispatch_picks.labels(lane=lane.name, reason="floor").inc()
        elif wfq:
            lane = self._urgent_lane(ready, now)
            if lane is not None:
                metrics.dispatch_picks.labels(lane=lane.name, reason="urgent").inc()
            else:
                lane = min(ready, key=lambda item: (item.virtual_finish, item.name))
                # Only fair-share picks move system virtual time.  Floor and urgent picks are
                # out of order; letting them move it would push every lane that turns busy
                # later up to an inflated time and cost it its share.
                self._vtime = max(getattr(self, "_vtime", 0.0), lane.virtual_finish)
                metrics.dispatch_picks.labels(lane=lane.name, reason="order").inc()
        else:
            lane = min(ready, key=lambda item: (
                float(item.ready.deadline_at or float("inf")), item.virtual_finish))
            metrics.dispatch_picks.labels(lane=lane.name, reason="order").inc()
        unit = lane.ready
        lane.ready = None
        lane.ready_since = 0.0
        lane.blocked_until = 0.0
        return unit

    @staticmethod
    def _selector():
        return str(getattr(Config, "DISPATCH_SELECTOR", "wfq")).lower()

    def _urgent_lane(self, ready, now):
        """Optional override: the lane whose scan work expires first, if within the window.

        Off by default.  Even when on, it wins at most every other pick, so a batch of
        generations expiring together cannot starve recurring boards and detail work.
        """
        window = float(getattr(Config, "DISPATCH_URGENT_EXPIRY_S", 0.0))
        if window <= 0 or getattr(self, "_last_pick_urgent", False):
            self._last_pick_urgent = False
            return None
        urgent = [lane for lane in ready
                  if lane.ready.expire_at and 0 < lane.ready.expire_at - now <= window]
        if not urgent:
            return None
        self._last_pick_urgent = True
        return min(urgent, key=lambda item: item.ready.expire_at)

    def _next_wake_delay(self):
        """Sleep until work can change instead of polling a blocked durable head."""
        now = time.time()
        waits = [lane.blocked_until - now for lane in self._lanes
                 if lane.ready is not None and lane.blocked_until > now]
        waits.extend(unit.retry_at - now for lane in self._lanes
                     for unit in lane.byte_waiters)
        # A finished fetch waiting for room in the handoff is handed over on the next pass.
        if any(future.done() for future in getattr(self, "_futures", {})):
            waits.append(0.01)
        # Wake when the first idle lane may be claimed again, not on a fixed poll.
        waits.extend(lane.idle_until - now for lane in self._lanes
                     if lane.ready is None and lane.idle_until > now)
        if waits:
            return max(0.01, min(min(waits), 1.0))
        return max(0.01, float(getattr(Config, "DISPATCH_IDLE_SLEEP_S", 0.05)))

    def _note_lane_started(self, unit):
        lane = next((item for item in self._lanes if item.name == unit.lane), None)
        if lane is None:
            # A unit whose lane name matches no lane is never charged, so under WFQ its lane
            # would win every pick.  Every claim builds units with its own lane name; say so
            # loudly (once per name) if that ever stops being true.
            warned = self.__dict__.setdefault("_unmatched_lane_warned", set())
            if unit.lane not in warned:
                warned.add(unit.lane)
                logger.warning("Started unit matches no dispatcher lane", extra={
                    "event": "dispatcher_unit_lane_unmatched", "service": "Dispatcher",
                    "lane": unit.lane})
            return
        if self._selector() == "wfq":
            # One unit costs 1, so fair shares follow lane weights.  Byte and time estimates
            # are admission reservations, not the work a unit costs the pipeline.
            cost = 1.0
        else:
            cost = (1.0 + float(unit.estimated_seconds) / 4.0 +
                    float(unit.estimated_bytes) / (512 * 1024))
        lane.virtual_finish += cost / max(float(lane.weight), 0.01)
        lane.last_served_at = time.time()
        if unit.route == "phone":
            kind = ("linkedin_detail" if unit.lane == "linkedin-detail" else
                    "naukri" if unit.lane == "naukri" else
                    "wellfound" if unit.provider == "wellfound" else "linkedin_query")
            label = unit.route_key.split(":", 2)[1] if unit.route_key.count(":") >= 2 else ""
            metrics.phone_starts.labels(kind, label).inc()

    def _collect_finished(self, force=False):
        progressed = False
        for future, unit in list(self._futures.items()):
            if not future.done():
                continue
            waited = time.perf_counter()
            put_timeout = (2.0 if force else
                           float(getattr(Config, "DISPATCH_HANDOFF_PUT_TIMEOUT_S", 0.0)))
            try:
                fetched = future.result()
                if put_timeout > 0:
                    self.handoff.put(fetched, timeout=put_timeout)
                else:
                    self.handoff.put_nowait(fetched)
            except queue.Full:
                metrics.dispatch_handoff_wait_seconds.inc(time.perf_counter() - waited)
                continue
            metrics.dispatch_handoff_wait_seconds.inc(time.perf_counter() - waited)
            self._futures.pop(future, None)
            self._mark_finished(unit)
            progressed = True
        return progressed

    def _process_loop(self):
        while not self.stop_event.is_set() or self._futures or not self.handoff.empty():
            idle_started = time.perf_counter()
            try:
                fetched = self.handoff.get(timeout=0.2)
            except queue.Empty:
                metrics.dispatch_writer_seconds.labels("idle").inc(
                    time.perf_counter() - idle_started)
                self._flush_health()
                continue
            wall_started = time.perf_counter()
            metrics.dispatch_writer_seconds.labels("idle").inc(wall_started - idle_started)
            cpu_started = self._cpu_clock()
            self._process(fetched)
            self.handoff.task_done()
            busy_done = time.perf_counter()
            metrics.dispatch_writer_seconds.labels("busy").inc(busy_done - wall_started)
            self._respect_processor_cpu_duty(cpu_started, wall_started)
            metrics.dispatch_writer_seconds.labels("duty_sleep").inc(
                time.perf_counter() - busy_done)

    @staticmethod
    def _cpu_clock():
        """The writer's CPU clock: its own thread (default) or, as before, the whole process."""
        if str(getattr(Config, "DISPATCH_PROCESSOR_CPU_CLOCK", "thread")).lower() == "process":
            return time.process_time()
        return time.thread_time()

    def _respect_processor_cpu_duty(self, cpu_started, wall_started):
        """Keep the writer inside its CPU duty, and the whole process under the backstop."""
        delay = 0.0
        duty = float(getattr(Config, "DISPATCH_PROCESSOR_CPU_DUTY", 0.15))
        if 0 < duty < 1:
            cpu_used = max(0.0, self._cpu_clock() - cpu_started)
            wall_used = max(0.0, time.perf_counter() - wall_started)
            delay = cpu_used / duty - wall_used
        delay = max(delay, self._process_cpu_backstop_delay())
        deadline = time.monotonic() + max(0.0, delay)
        while not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.stop_event.wait(min(remaining, 60.0))

    def _process_cpu_backstop_delay(self, *, now=None, process_cpu=None):
        """Seconds to pause so the process's CPU rate over the window falls to the ceiling.

        The thread-clock duty caps only the writer.  Fetch parsing, the broker and the pusher
        are otherwise uncapped, and the OCI host is burstable, so this keeps the whole feed
        near a known share of one core.  At most 2 s per unit, so the writer never stalls long.
        """
        ceiling = float(getattr(Config, "DISPATCH_PROCESS_CPU_CEILING", 0.5))
        now = time.monotonic() if now is None else float(now)
        process_cpu = time.process_time() if process_cpu is None else float(process_cpu)
        samples = self.__dict__.setdefault("_process_cpu_samples", deque())
        samples.append((now, process_cpu))
        window = float(getattr(Config, "DISPATCH_PROCESS_CPU_WINDOW_S", 60.0))
        while len(samples) > 2 and now - samples[1][0] >= window:
            samples.popleft()
        span = now - samples[0][0]
        if span < min(10.0, window):
            return 0.0
        used = max(0.0, process_cpu - samples[0][1])
        metrics.process_cpu_ratio.set(used / span)
        if ceiling <= 0 or used / span <= ceiling:
            return 0.0
        return min(2.0, used / ceiling - span)

    # --------------------------------------------------------------- source health
    def _record_health(self, source, *, ok, outcome, counts):
        """Write source health, skipping unchanged repeats inside the coalescing interval.

        A failure (breaker streak) and any change of (ok, outcome) are written at once; only a
        repeat of the same healthy or partial state is deferred.  Nothing in dispatcher mode
        reads this document between writes (alerts and Grafana use the Prometheus gauges).
        """
        interval = float(getattr(Config, "DISPATCH_HEALTH_COALESCE_S", 30.0))
        state = (bool(ok), str(outcome))
        now = time.monotonic()
        written = self.__dict__.setdefault("_health_written", {})
        pending = self.__dict__.setdefault("_health_pending", {})
        last = written.get(source)
        repeat_ok = bool(ok) or str(outcome) in {"degraded", "deferred"}
        if (interval > 0 and repeat_ok and last is not None and last[0] == state
                and now - last[1] < interval):
            pending[source] = (ok, outcome, counts, now)
            return False
        self.db.record_source_health(source, ok=ok, outcome=outcome, counts=counts)
        written[source] = (state, now)
        pending.pop(source, None)
        return True

    def _flush_health(self, max_age=None):
        """Write deferred health whose interval has passed (or all of it when max_age=0)."""
        pending = getattr(self, "_health_pending", None)
        if not pending:
            return 0
        interval = float(getattr(Config, "DISPATCH_HEALTH_COALESCE_S", 30.0))
        max_age = interval if max_age is None else float(max_age)
        now = time.monotonic()
        written = 0
        for source, (ok, outcome, counts, _at) in list(pending.items()):
            last = self._health_written.get(source)
            if last is not None and now - last[1] < max_age:
                continue
            try:
                self.db.record_source_health(source, ok=ok, outcome=outcome, counts=counts)
            except Exception:
                logger.warning("Deferred source-health write failed", exc_info=True, extra={
                    "event": "source_health_flush_failed", "service": "Dispatcher",
                    "source": source})
                continue
            self._health_written[source] = ((bool(ok), str(outcome)), now)
            pending.pop(source, None)
            written += 1
        return written

    def _process(self, fetched):
        unit = fetched.unit
        with run_context(f"dispatch_{unit.lane}"):
            if fetched.error is not None:
                provider = unit.provider or unit.source_name
                metrics.work_units.labels(provider=provider, lane=unit.lane,
                                          outcome="transient_failure").inc()
                metrics.work_unit_seconds.labels(provider=provider, lane=unit.lane).observe(
                    fetched.fetch_ms / 1000.0)
                logger.error("Dispatcher fetch unit failed", exc_info=(
                    type(fetched.error), fetched.error, fetched.error.__traceback__), extra={
                    "event": "dispatcher_unit_failed", "service": "Dispatcher",
                    "lane": unit.lane, "source": unit.source_name,
                    "error_type": type(fetched.error).__name__,
                })
                self.bytes.release(unit.byte_reservation)
                unit.byte_reservation = 0
                self._after_fetch_error(unit, fetched.error)
                return
            if unit.on_fetch_ok is not None:
                try:
                    unit.on_fetch_ok()
                except Exception:
                    pass
            started = time.perf_counter()
            cpu_started = time.thread_time()
            try:
                if unit.ingest_enabled:
                    stats = pipeline.ingest(
                        fetched.raws,
                        needs_enrichment=getattr(unit.adapter, "needs_enrichment", False),
                        deliverable=unit.deliverable, db=self.db,
                    )
                else:
                    stats = {"fetched": len(fetched.raws), "candidates": 0, "written": 0,
                             "delivered": 0, "fetch_only": len(fetched.raws)}
                commit = getattr(unit.adapter, "commit", None)
                if callable(commit):
                    commit(stats)
                metrics.add_unit_cpu(unit.provider or unit.source_name, unit.lane, "ingest",
                                     time.thread_time() - cpu_started)
                outcome = getattr(unit.adapter, "run_outcome", "success")
                typed = ("empty_success" if not fetched.raws and outcome == "success" else
                         "partial" if outcome == "degraded" else
                         outcome if outcome in {"success", "empty_success", "blocked",
                                                "transient_failure", "permanent_failure",
                                                "partial"} else "success")
                provider = unit.provider or unit.source_name
                metrics.work_units.labels(provider=provider, lane=unit.lane,
                                          outcome=typed).inc()
                metrics.work_unit_seconds.labels(provider=provider, lane=unit.lane).observe(
                    fetched.fetch_ms / 1000.0 + time.perf_counter() - started)
                healthy = typed in {"success", "empty_success"}
                self._record_health(unit.source_name, ok=healthy, outcome=outcome,
                                    counts=stats)
                metrics.record_ingest(unit.source_name, stats)
                # A partial unit is not an adapter failure (source health keeps its streak),
                # so it is counted as "partial", not "error".
                metrics.record_source_run(unit.source_name, ok=healthy,
                                          duration_seconds=(fetched.fetch_ms / 1000.0 +
                                                            time.perf_counter() - started),
                                          status="partial" if typed == "partial" else None)
                if not healthy:
                    self._log_unit_cause(unit, typed)
                logger.info("Dispatcher unit complete", extra={
                    "event": "dispatcher_unit_complete", "service": "Dispatcher",
                    "lane": unit.lane, "source": unit.source_name, "outcome": typed,
                    "fetched": len(fetched.raws), "written": stats.get("written", 0),
                    "fetch_ms": fetched.fetch_ms,
                    "pipeline_ms": int((time.perf_counter() - started) * 1000),
                })
            except Exception as exc:
                provider = unit.provider or unit.source_name
                metrics.work_units.labels(provider=provider, lane=unit.lane,
                                          outcome="transient_failure").inc()
                metrics.work_unit_seconds.labels(provider=provider, lane=unit.lane).observe(
                    fetched.fetch_ms / 1000.0 + time.perf_counter() - started)
                metrics.record_source_run(unit.source_name, ok=False,
                                          duration_seconds=fetched.fetch_ms / 1000.0)
                logger.exception("Dispatcher pipeline unit failed", extra={
                    "event": "dispatcher_pipeline_failed", "service": "Dispatcher",
                    "lane": unit.lane, "source": unit.source_name,
                    "error_type": type(exc).__name__,
                })
                fail_ingestion = getattr(unit.adapter, "fail_ingestion", None)
                if callable(fail_ingestion):
                    fail_ingestion(exc)
                try_admin_alert(lambda client: client.send_source_down_alert(
                    unit.source_name, 1, None, str(exc)[:300]))
            finally:
                self.bytes.release(unit.byte_reservation)
                unit.byte_reservation = 0
                unit.release()

    @staticmethod
    def _unit_target(unit):
        """Best-effort durable id of the work a unit carried (board, scan root, detail)."""
        adapter = unit.adapter
        scan = getattr(adapter, "claimed_scan_work", None)
        if isinstance(scan, dict):
            board = scan.get("board") or {}
            return str(board.get("id") or scan.get("root_target_id") or
                       scan.get("work_id") or "")[:120]
        boards_claimed = getattr(adapter, "claimed_boards", None)
        if boards_claimed:
            return str(boards_claimed[0].get("id") or "")[:120]
        work = getattr(adapter, "claimed_work", None)
        if isinstance(work, dict):
            return str(work.get("work_key") or "")[:16]
        return ""

    def _log_unit_cause(self, unit, typed):
        """One WARNING per unhealthy unit, so every counted error has a logged cause.

        The adapter's ``run_failure`` supplies the cause when it has one.  These fields are log
        fields only; target ids never become metric labels.
        """
        try:
            cause = dict(getattr(unit.adapter, "run_failure", None) or {})
            logger.warning("Dispatcher unit not healthy", extra={
                "event": "dispatcher_unit_degraded", "service": "Dispatcher",
                "lane": unit.lane, "source": unit.source_name,
                "provider": unit.provider or unit.source_name, "outcome": typed,
                "target_id": cause.get("target_id") or self._unit_target(unit),
                "failure_kind": cause.get("failure_kind") or "unknown",
                "http_status": cause.get("http_status"),
                "error_type": cause.get("error_type"),
                "error": str(cause.get("error") or "")[:200] or None,
                "failed_targets": cause.get("failed_targets"),
            })
        except Exception:
            pass        # an observability line must never fail the writer


_dispatcher = None
_dispatcher_lock = threading.Lock()


def get_dispatcher(db=None):
    global _dispatcher
    with _dispatcher_lock:
        if _dispatcher is None:
            _dispatcher = ContinuousDispatcher(db=db)
        return _dispatcher


def reset_dispatcher():
    global _dispatcher
    with _dispatcher_lock:
        if _dispatcher is not None:
            _dispatcher.stop(timeout=1.0)
        _dispatcher = None
