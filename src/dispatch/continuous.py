"""Durable, fair, one-unit dispatcher for structured acquisition.

SQLite owns readiness and leases.  This process owns only bounded execution: one shared
request pool, fixed route envelopes, a two-result handoff, and one ingest/commit lane.
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
                               per_phone=475, naukri_share=0.15,
                               search_floor_share=0.05):
    """Compute a stable, work-conserving C11 phone-capacity envelope.

    Search produces detail debt, so LinkedIn's budget is split close to 1:k where ``k`` is
    observed debts/page. Recent completion deficit and an aging queue increase ``k``; they can
    never consume the protected Naukri share or the small LinkedIn discovery floor.
    """
    phones = max(0, int(healthy_phones))
    total = max(0, int(phones * max(0, int(per_phone))))
    if total == 0:
        return PhoneAllocation(0, 0, 0, 0, phones, 0.0)
    naukri = max(1, min(total, int(total * max(0.0, min(0.9, naukri_share)))))
    linkedin = max(0, total - naukri)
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
    search_floor = max(1, int(total * max(0.0, search_floor_share)))
    query = max(search_floor, int(linkedin / (1.0 + observed)))
    query = min(linkedin, query)
    detail = max(0, linkedin - query)
    return PhoneAllocation(total, query, detail, naukri, phones, observed)


class ByteBudget:
    """Non-blocking weighted reservation; workers never wait on admission gates."""

    def __init__(self, total):
        self.total = int(total)
        self.used = 0
        self._lock = threading.Lock()

    def try_acquire(self, amount):
        amount = min(self.total, max(1, int(amount)))
        with self._lock:
            if self.used + amount > self.total:
                return 0
            self.used += amount
            return amount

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
        })
        return self

    def stop(self, timeout=15.0):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=max(0.0, timeout / 2))
        self.executor.shutdown(wait=False, cancel_futures=False)
        if self.processor:
            self.processor.join(timeout=max(0.0, timeout / 2))
        # A lane may have claimed one ready unit that never reached admission.  Do not make a
        # clean deploy wait for its lease to expire before another process can resume it.
        for lane in self._lanes:
            if lane.ready is not None:
                lane.ready.release()
                lane.ready = None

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
                Lane("wellfound-role", 1, lambda: self._claim_wellfound("role"), 150),
            ])
        return lanes

    def _claim_wellfound(self, kind):
        scans.start_due_generations("wellfound", 4)
        rows = scans.claim("wellfound", 1, owner=self.owner, lease_seconds=300, kind=kind)
        if not rows:
            return None
        selected = rows[0]
        fetch_only = bool(Config.WELLFOUND_FETCH_ONLY and not Config.WELLFOUND_ENABLED)
        adapter = WellfoundAdapter(claimed_scan_work=selected, claim_owner=self.owner,
                                   fetch_only=fetch_only)
        deliver = bool(Config.WELLFOUND_ENABLED and Config.WELLFOUND_DELIVER and
                       int(selected.get("delivery_enabled", 1)))
        return Unit(
            f"wellfound-{kind}", "wellfound", adapter, deliver, "direct",
            "listing:wellfound",
            lambda: scans.release(selected["work_id"], owner=self.owner),
            deadline_at=float(selected.get("deadline_at") or time.time()),
            estimated_seconds=2.0, estimated_bytes=2 * 1024 * 1024,
            ingest_enabled=not fetch_only,
            provider="wellfound",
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
                provider=provider)

        rows = boards.claim_due_boards(kind, 1, owner=self.owner, lease_seconds=300)
        if not rows:
            return None
        row = rows[0]
        code = (str(row.get("ats") or row.get("id") or "ats").split(":", 1)[0]
                if kind == "ats" else None)
        if kind == "workday" or code.lower() in {"le", "sr"}:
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
                provider=provider)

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
        return Unit(kind, kind, adapter, deliver, "direct", route_key,
                    lambda: boards.release_board_claim(kind, row["id"], owner=self.owner),
                    deadline_at=float(row.get("next_poll_at") or time.time()),
                    estimated_seconds=4.0,
                    estimated_bytes=((self.bytes.total if kind == "ats" and code.lower() == "as"
                                      else 4 * 1024 * 1024) if kind == "ats"
                                     else 2 * 1024 * 1024), provider=provider)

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
                    provider=provider)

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
                    estimated_bytes=1024 * 1024, provider=provider)

    def _claim_detail(self, provider):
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
                    estimated_bytes=256 * 1024, provider=provider)

    def _phone_allocation(self, *, now=None):
        now = time.time() if now is None else float(now)
        refresh = float(getattr(Config, "DISPATCH_PHONE_ALLOCATION_REFRESH_S", 10.0))
        cached = getattr(self, "_phone_allocation_cached", None)
        cached_at = float(getattr(self, "_phone_allocation_cached_at", 0.0))
        if cached is not None and now - cached_at < refresh:
            return cached
        from src.sources.proxy_pool import get_pool
        phones = len(get_pool().healthy_labels(now=now))
        snapshot = detail_work.flow_snapshot("linkedin", now=now)
        allocation = calculate_phone_allocation(
            phones, snapshot["debts_per_page"], pending=snapshot["pending"],
            retry_wait=snapshot["retry_wait"],
            oldest_age_seconds=snapshot["oldest_age_seconds"],
            completed_recent=snapshot["completed_recent"], pages_recent=snapshot["pages"],
            per_phone=int(getattr(Config, "DISPATCH_PHONE_REQUESTS_PER_HOUR", 475)),
            naukri_share=float(getattr(Config, "DISPATCH_NAUKRI_PROTECTED_SHARE", 0.15)),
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
        return allocation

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
    def _admit(self, unit):
        unit.admission_wait = 0.0
        if len(self._futures) >= self.max_workers:
            unit.admission_wait = 0.05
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
                return False
        else:
            label = unit.route_key.split(":", 2)[1]
            if self._inflight[f"phone:{label}"] >= 1:
                unit.admission_wait = 0.05
                return False

        reservation = self.bytes.try_acquire(unit.estimated_bytes)
        if not reservation:
            unit.admission_wait = 0.05
            return False
        unit.byte_reservation = reservation
        allowed, wait = self._claim_start_tokens(unit, now=now)
        if not allowed:
            self.bytes.release(unit.byte_reservation)
            unit.byte_reservation = 0
            unit.admission_wait = max(0.01, float(wait or 0.01))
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
            hourly = float(getattr(Config, "DISPATCH_PHONE_REQUESTS_PER_HOUR", 475))
            claims.append({
                "scope_type": "device", "scope_id": label,
                "capacity": hourly, "refill_per_second": hourly / 3600.0,
                "min_start_gap_seconds": float(
                    getattr(Config, "JOBSPY_PROXY_PACE_SECONDS", 1.6)),
                "rolling_window_seconds": 3600, "rolling_max_starts": int(hourly),
            })
            allocation = self._phone_allocation(now=now)
            work_class = ("linkedin_detail" if unit.lane == "linkedin-detail" else
                          "naukri" if unit.lane == "naukri" else "linkedin_query")
            class_hourly = float(getattr(allocation, work_class))
            if class_hourly <= 0:
                return False, min(60.0, float(
                    getattr(Config, "DISPATCH_PHONE_ALLOCATION_REFRESH_S", 10.0)))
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
        try:
            from src.dispatch.request_gate import request_scope
            with run_context(f"dispatch_{unit.lane}"), \
                    request_scope(lambda: self._wait_for_subrequest(unit),
                                  decoded_limit=unit.byte_reservation):
                raws = unit.adapter.fetch()
            return Fetched(unit, raws, int((time.perf_counter() - started) * 1000))
        except BaseException as exc:
            return Fetched(unit, [], int((time.perf_counter() - started) * 1000), exc)

    def _dispatch_loop(self):
        while not self.stop_event.is_set():
            progressed = self._collect_finished()
            if len(self._futures) < self.max_workers:
                unit = self._next_unit()
                if unit is not None:
                    if self._admit(unit):
                        self._mark_started(unit)
                        self._note_lane_started(unit)
                        try:
                            future = self.executor.submit(self._fetch, unit)
                            self._futures[future] = unit
                            progressed = True
                        except Exception:
                            self._mark_finished(unit)
                            self.bytes.release(unit.byte_reservation)
                            unit.byte_reservation = 0
                            unit.release()
                            raise
                    else:
                        lane = next((item for item in self._lanes
                                     if item.name == unit.lane), None)
                        if lane is None or lane.ready is not None:
                            unit.release()
                        else:
                            lane.ready = unit
                            lane.ready_since = lane.ready_since or time.time()
                            lane.blocked_until = time.time() + unit.admission_wait
            if not progressed:
                self.stop_event.wait(self._next_wake_delay())
        # Requests already in flight are bounded by their source timeout. Keep collecting them
        # after shutdown is requested so the writer can release their leases and byte budget.
        while self._futures:
            if not self._collect_finished(force=True):
                self.stop_event.wait(0.05)

    def _next_unit(self):
        if not self._lanes:
            return None
        now = time.time()
        for lane in self._lanes:
            if lane.ready is None and lane.blocked_until <= now:
                lane.ready = lane.claim()
                if lane.ready is not None:
                    lane.ready_since = now
            if lane.ready is None:
                lane.ready_since = 0.0
        ready = [lane for lane in self._lanes
                 if lane.ready is not None and lane.blocked_until <= now]
        if not ready:
            return None
        starved = [lane for lane in ready
                   if now - (lane.last_served_at or lane.ready_since) >= lane.max_service_gap]
        if starved:
            lane = max(starved,
                       key=lambda item: now - (item.last_served_at or item.ready_since))
        else:
            lane = min(ready, key=lambda item: (
                float(item.ready.deadline_at or float("inf")), item.virtual_finish))
        unit = lane.ready
        lane.ready = None
        lane.ready_since = 0.0
        lane.blocked_until = 0.0
        return unit

    def _next_wake_delay(self):
        """Sleep until work can change instead of polling a blocked durable head."""
        now = time.time()
        waits = [lane.blocked_until - now for lane in self._lanes
                 if lane.ready is not None and lane.blocked_until > now]
        if waits:
            return max(0.01, min(min(waits), 1.0))
        return max(0.05, float(getattr(Config, "DISPATCH_IDLE_SLEEP_S", 0.05)))

    def _note_lane_started(self, unit):
        lane = next((item for item in self._lanes if item.name == unit.lane), None)
        if lane is None:
            return
        cost = (1.0 + float(unit.estimated_seconds) / 4.0 +
                float(unit.estimated_bytes) / (512 * 1024))
        lane.virtual_finish += cost / max(float(lane.weight), 0.01)
        lane.last_served_at = time.time()
        if unit.route == "phone":
            kind = ("linkedin_detail" if unit.lane == "linkedin-detail" else
                    "naukri" if unit.lane == "naukri" else "linkedin_query")
            metrics.phone_starts.labels(kind).inc()

    def _collect_finished(self, force=False):
        progressed = False
        for future, unit in list(self._futures.items()):
            if not future.done():
                continue
            try:
                fetched = future.result()
                self.handoff.put(fetched, timeout=0.1 if not force else 2.0)
            except queue.Full:
                continue
            self._futures.pop(future, None)
            self._mark_finished(unit)
            progressed = True
        return progressed

    def _process_loop(self):
        while not self.stop_event.is_set() or self._futures or not self.handoff.empty():
            try:
                fetched = self.handoff.get(timeout=0.2)
            except queue.Empty:
                continue
            wall_started = time.perf_counter()
            cpu_started = time.process_time()
            self._process(fetched)
            self.handoff.task_done()
            self._respect_processor_cpu_duty(cpu_started, wall_started)

    def _respect_processor_cpu_duty(self, cpu_started, wall_started):
        """Keep parsing/writes inside the accepted single-core CPU duty envelope."""
        duty = float(getattr(Config, "DISPATCH_PROCESSOR_CPU_DUTY", 0.10))
        if duty <= 0 or duty >= 1:
            return
        cpu_used = max(0.0, time.process_time() - cpu_started)
        wall_used = max(0.0, time.perf_counter() - wall_started)
        required_wall = cpu_used / duty
        delay = required_wall - wall_used
        deadline = time.monotonic() + max(0.0, delay)
        while not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.stop_event.wait(min(remaining, 60.0))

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
                unit.release()
                return
            started = time.perf_counter()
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
                self.db.record_source_health(unit.source_name, ok=healthy, outcome=outcome,
                                             counts=stats)
                metrics.record_ingest(unit.source_name, stats)
                metrics.record_source_run(unit.source_name, ok=healthy,
                                          duration_seconds=(fetched.fetch_ms / 1000.0 +
                                                            time.perf_counter() - started))
                logger.info("Dispatcher unit complete", extra={
                    "event": "dispatcher_unit_complete", "service": "Dispatcher",
                    "lane": unit.lane, "source": unit.source_name,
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
