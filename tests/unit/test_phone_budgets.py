"""Per-(phone, board) budgets, the adaptive rate inside them, and the Wellfound route switch.

Background: every phone used to have ONE 475/h bucket shared by every board.  Each site blocks
on its own rule (Naukri: cumulative volume per IP; LinkedIn: bursts), so the budget is now per
(phone, board), with an AIMD rate below it.  ``DISPATCH_PHONE_BUDGET_MODE=shared`` restores the
old rule exactly.
"""
import os
import tempfile
import time
from collections import defaultdict

import pytest
from prometheus_client import REGISTRY

from src.config import Config
from src.dispatch.continuous import (
    ByteBudget, ContinuousDispatcher, Lane, PhoneAllocation, Unit, calculate_phone_allocation,
)
from src.sources import phone_rates
from src.sources.phone_rates import PhoneRateController


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    from src.registry import db as rdb
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "phone.db"), raising=False)
    rdb.reset()
    phone_rates.reset_controller()
    yield
    phone_rates.reset_controller()
    rdb.reset()


def _dispatcher():
    dispatch = ContinuousDispatcher.__new__(ContinuousDispatcher)
    dispatch.max_workers = 32
    dispatch._futures = {}
    dispatch._inflight = defaultdict(int)
    dispatch._last_no_attempt = {}
    dispatch.bytes = ByteBudget(32 * 1024 * 1024)
    dispatch._lanes = []
    dispatch.stop_event = __import__("threading").Event()
    dispatch.owner = "dispatcher-test"
    return dispatch


def _phone_unit(lane, label, provider):
    return Unit(lane, "jobspy", object(), False, "phone", f"phone:{label}:{provider}",
                lambda: None, provider=provider)


def _captured_claims(monkeypatch, dispatch, unit, allocation=None):
    """The exact claim list ``_claim_start_tokens`` hands to the rate bundle."""
    captured = []
    monkeypatch.setattr("src.dispatch.continuous.health.claim_rate_bundle",
                        lambda claims, now=None: (captured.append(claims) or (True, 0.0)))
    if allocation is not None:
        monkeypatch.setattr(dispatch, "_phone_allocation", lambda now=None: allocation)
    assert dispatch._claim_start_tokens(unit, now=1_000_000.0) == (True, 0.0)
    return captured[0]


def _sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ------------------------------------------------------------------ defaults = old numbers
def test_default_budgets_are_the_old_shares():
    assert Config.DISPATCH_PHONE_BUDGET_MODE == "per_board"
    linkedin = phone_rates.board_budget("linkedin")
    naukri = phone_rates.board_budget("naukri")
    assert linkedin + naukri == Config.DISPATCH_PHONE_REQUESTS_PER_HOUR == 475
    assert naukri / (linkedin + naukri) == pytest.approx(Config.DISPATCH_NAUKRI_PROTECTED_SHARE)
    assert phone_rates.board_budget("wellfound") == 3600.0 / Config.WELLFOUND_START_GAP_S


@pytest.mark.parametrize("phones", range(0, 9))
@pytest.mark.parametrize("debts,pending,age", [(0, 0, 0), (6, 50, 0), (15, 100, 400),
                                               (2, 10, 1500)])
def test_default_budgets_reproduce_the_old_allocation(monkeypatch, phones, debts, pending, age):
    """per_board defaults give the SAME LinkedIn query/detail and Naukri numbers as shared."""
    old = calculate_phone_allocation(
        phones, debts, pending=pending, oldest_age_seconds=age, per_phone=475,
        naukri_share=0.15, search_floor_share=0.05)
    monkeypatch.setattr(Config, "DISPATCH_PHONE_BUDGET_MODE", "per_board", raising=False)
    per_phone, share = phone_rates.class_inputs()
    new = calculate_phone_allocation(
        phones, debts, pending=pending, oldest_age_seconds=age, per_phone=per_phone,
        naukri_share=share, search_floor_share=0.05)
    assert new == old
    if phones:
        assert new.naukri == int(phones * 71.25)          # e.g. 1 phone: 71, 2 phones: 142


def test_wellfound_budget_is_outside_the_linkedin_naukri_split(monkeypatch):
    """Raising Wellfound's budget must not change LinkedIn's or Naukri's allocation."""
    before = phone_rates.class_inputs()
    monkeypatch.setattr(Config, "PHONE_BOARD_HOURLY_BUDGET",
                        dict(Config.PHONE_BOARD_HOURLY_BUDGET, wellfound=900.0), raising=False)
    assert phone_rates.class_inputs() == before


# ------------------------------------------------------------------ shared = exact old rule
def test_shared_mode_claims_are_exactly_the_old_claims(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_PHONE_BUDGET_MODE", "shared", raising=False)
    dispatch = _dispatcher()
    allocation = PhoneAllocation(950, 300, 500, 142, 2, 1.0)
    device = {"scope_type": "device", "scope_id": "p1", "capacity": 475.0,
              "refill_per_second": 475.0 / 3600.0, "min_start_gap_seconds": 1.6,
              "rolling_window_seconds": 3600, "rolling_max_starts": 475}
    global_start = {"scope_type": "contract", "scope_id": "dispatcher:global-start",
                    "capacity": 1, "refill_per_second": 1.0 / 0.05,
                    "min_start_gap_seconds": 0.05}

    def klass(name, hourly):
        return {"scope_type": "contract", "scope_id": f"phone-class:{name}", "capacity": 1,
                "refill_per_second": hourly / 3600.0, "min_start_gap_seconds": 3600.0 / hourly}

    naukri_cap = {"scope_type": "phone_route", "scope_id": "p1:naukri", "capacity": 300.0,
                  "refill_per_second": 300.0 / 3600.0, "rolling_window_seconds": 3600,
                  "rolling_max_starts": 300}
    cases = [
        (_phone_unit("linkedin", "p1", "linkedin"),
         [device, klass("linkedin_query", 300), global_start]),
        (_phone_unit("linkedin-detail", "p1", "linkedin"),
         [device, klass("linkedin_detail", 500), global_start]),
        (_phone_unit("naukri", "p1", "naukri"),
         [device, klass("naukri", 142), naukri_cap, global_start]),
    ]
    for unit, expected in cases:
        assert _captured_claims(monkeypatch, dispatch, unit, allocation) == expected, unit.lane


def test_shared_mode_ignores_the_adaptive_rate_and_latency(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_PHONE_BUDGET_MODE", "shared", raising=False)
    controller = phone_rates.get_controller()
    controller.note("p1", "blocked", site="linkedin", now=0)
    controller.note("p1", "ok", site="linkedin", latency_ms=20_000, now=0)
    claims = _captured_claims(monkeypatch, _dispatcher(), _phone_unit("linkedin", "p1", "linkedin"),
                              PhoneAllocation(475, 100, 304, 71, 1, 1.0))
    assert claims[0]["min_start_gap_seconds"] == 1.6
    assert not any(c["scope_id"].startswith("phone-budget:") for c in claims)


# ------------------------------------------------------------------ per_board claims
def test_per_board_linkedin_claims_its_own_budget_and_keeps_the_class_split(monkeypatch):
    claims = _captured_claims(monkeypatch, _dispatcher(), _phone_unit("linkedin", "p1", "linkedin"),
                              PhoneAllocation(475, 100, 304, 71, 1, 1.0))
    by_id = {c["scope_id"]: c for c in claims}
    assert by_id["p1"]["min_start_gap_seconds"] == Config.JOBSPY_PROXY_PACE_SECONDS
    assert "rolling_max_starts" not in by_id["p1"], "no shared per-phone hourly total"
    budget = by_id["phone-budget:p1:linkedin"]
    assert budget["refill_per_second"] == pytest.approx(403.75 / 3600.0)
    assert budget["rolling_max_starts"] == 403
    assert "phone-class:linkedin_query" in by_id
    assert "phone-budget:p1:naukri" not in by_id


def test_per_board_naukri_keeps_the_300_rolling_cap(monkeypatch):
    claims = _captured_claims(monkeypatch, _dispatcher(), _phone_unit("naukri", "p1", "naukri"),
                              PhoneAllocation(475, 100, 304, 71, 1, 1.0))
    by_id = {c["scope_id"]: c for c in claims}
    assert by_id["p1:naukri"]["rolling_max_starts"] == 300
    assert by_id["phone-budget:p1:naukri"]["rolling_max_starts"] == 71
    assert "phone-class:naukri" in by_id


def test_wellfound_phone_unit_is_charged_only_to_the_wellfound_budget(monkeypatch):
    dispatch = _dispatcher()

    def no_allocation(now=None):
        raise AssertionError("Wellfound must not touch the LinkedIn/Naukri class split")
    monkeypatch.setattr(dispatch, "_phone_allocation", no_allocation)
    unit = Unit("wellfound-broad", "wellfound", object(), False, "phone",
                "phone:p1:wellfound", lambda: None, provider="wellfound")
    claims = _captured_claims(monkeypatch, dispatch, unit)
    ids = [c["scope_id"] for c in claims]
    assert ids == ["p1", "phone-budget:p1:wellfound", "dispatcher:global-start"]
    budget = claims[1]
    assert budget["refill_per_second"] == pytest.approx(120.0 / 3600.0)
    assert budget["min_start_gap_seconds"] == Config.WELLFOUND_START_GAP_S


def test_wellfound_starts_leave_linkedin_and_naukri_budgets_untouched(monkeypatch):
    """Real SQLite bundles: a Wellfound start writes only its own budget row."""
    from src.registry import health
    dispatch = _dispatcher()
    unit = Unit("wellfound-broad", "wellfound", object(), False, "phone",
                "phone:p1:wellfound", lambda: None, provider="wellfound")
    assert dispatch._claim_start_tokens(unit, now=1_000.0)[0] is True
    allowed, wait = dispatch._claim_start_tokens(unit, now=1_005.0)
    assert allowed is False and wait == pytest.approx(25.0), "30 s per-phone Wellfound gap"
    assert health.get("contract", "phone-budget:p1:wellfound") is not None
    for scope_id in ("phone-budget:p1:linkedin", "phone-budget:p1:naukri",
                     "phone-class:linkedin_query", "phone-class:linkedin_detail",
                     "phone-class:naukri"):
        assert health.get("contract", scope_id) is None, scope_id
    assert health.get("phone_route", "p1:naukri") is None
    # And LinkedIn on the same phone still has its full budget right after.
    monkeypatch.setattr(dispatch, "_phone_allocation",
                        lambda now=None: PhoneAllocation(475, 100, 304, 71, 1, 1.0))
    assert dispatch._claim_start_tokens(_phone_unit("linkedin", "p1", "linkedin"),
                                        now=1_010.0)[0] is True


def test_wellfound_phone_start_is_counted_as_wellfound():
    dispatch = _dispatcher()
    dispatch._lanes = [Lane("wellfound-broad", 5, lambda: None, 45)]
    unit = Unit("wellfound-broad", "wellfound", object(), False, "phone",
                "phone:p3:wellfound", lambda: None, provider="wellfound")
    before = _sample("feed_phone_starts_total", kind="wellfound", phone="p3")
    dispatch._note_lane_started(unit)
    assert _sample("feed_phone_starts_total", kind="wellfound", phone="p3") == before + 1


# ------------------------------------------------------------------ adaptive rate
def test_a_naukri_block_halves_only_naukri_on_that_phone(monkeypatch):
    from src.sources.proxy_pool import ProxyPool
    pool = ProxyPool(["http://a", "http://b"])
    pool.report("proxy_1", "blocked", site="naukri", now=100.0)
    controller = phone_rates.get_controller()
    assert controller.rate("proxy_1", "naukri") == pytest.approx(71.25 * 0.5)
    assert controller.rate("proxy_1", "linkedin") == pytest.approx(403.75)
    assert controller.rate("proxy_2", "naukri") == pytest.approx(71.25)
    # The claim the dispatcher builds follows the new rate; LinkedIn's does not change.
    dispatch = _dispatcher()
    allocation = PhoneAllocation(950, 300, 500, 142, 2, 1.0)
    naukri = {c["scope_id"]: c for c in _captured_claims(
        monkeypatch, dispatch, _phone_unit("naukri", "proxy_1", "naukri"), allocation)}
    assert naukri["phone-budget:proxy_1:naukri"]["refill_per_second"] == pytest.approx(
        71.25 * 0.5 / 3600.0)
    assert naukri["phone-budget:proxy_1:naukri"]["rolling_max_starts"] == 35
    linkedin = {c["scope_id"]: c for c in _captured_claims(
        monkeypatch, dispatch, _phone_unit("linkedin", "proxy_1", "linkedin"), allocation)}
    assert linkedin["phone-budget:proxy_1:linkedin"]["refill_per_second"] == pytest.approx(
        403.75 / 3600.0)


def test_an_error_cuts_by_the_error_factor_and_never_below_the_floor():
    controller = PhoneRateController()
    controller.note("p1", "error", site="linkedin", now=0)
    assert controller.rate("p1", "linkedin") == pytest.approx(403.75 * 0.7)
    for i in range(30):
        controller.note("p1", "blocked", site="linkedin", now=i)
    assert controller.rate("p1", "linkedin") == pytest.approx(403.75 * 0.10)


def test_an_error_with_no_board_cuts_every_board_on_that_phone_only():
    controller = PhoneRateController()
    controller.note("p1", "error", now=0)
    for board, budget in Config.PHONE_BOARD_HOURLY_BUDGET.items():
        assert controller.rate("p1", board) == pytest.approx(budget * 0.7)
        assert controller.rate("p2", board) == pytest.approx(budget)


def test_growth_is_slow_and_never_exceeds_the_budget():
    controller = PhoneRateController()
    controller.note("p1", "blocked", site="naukri", now=0)            # 71.25 -> 35.625
    controller.note("p1", "ok", site="naukri", latency_ms=1500, now=599)
    assert controller.rate("p1", "naukri") == pytest.approx(35.625), "no growth inside 10 min"
    controller.note("p1", "ok", site="naukri", latency_ms=1500, now=600)
    assert controller.rate("p1", "naukri") == pytest.approx(35.625 + 7.125)
    controller.note("p1", "ok", site="naukri", latency_ms=1500, now=700)
    assert controller.rate("p1", "naukri") == pytest.approx(35.625 + 7.125), "one step per 10 min"
    seen = []
    for step in range(2, 40):
        controller.note("p1", "ok", site="naukri", latency_ms=1500, now=600 * step)
        seen.append(controller.rate("p1", "naukri"))
    assert max(seen) == pytest.approx(71.25)
    assert all(rate <= 71.25 + 1e-9 for rate in seen)
    assert controller.rate("p1", "naukri") == pytest.approx(71.25)


def test_no_growth_while_latency_is_unhealthy():
    controller = PhoneRateController()
    controller.note("p1", "blocked", site="linkedin", now=0)
    controller.note("p1", "ok", site="linkedin", latency_ms=9000, now=1200)
    assert controller.rate("p1", "linkedin") == pytest.approx(403.75 * 0.5)


def test_adaptive_kill_switch_runs_every_pair_at_its_budget(monkeypatch):
    monkeypatch.setattr(Config, "PHONE_RATE_ADAPTIVE", False, raising=False)
    controller = PhoneRateController()
    controller.note("p1", "blocked", site="naukri", now=0)
    controller.note("p1", "ok", site="naukri", latency_ms=20_000, now=0)
    assert controller.rate("p1", "naukri") == pytest.approx(71.25)
    assert controller.effective_gap("p1", 1.6) == 1.6


def test_a_lowered_budget_caps_an_existing_rate(monkeypatch):
    controller = PhoneRateController()
    controller.note("p1", "error", site="linkedin", now=0)             # 282.6
    monkeypatch.setattr(Config, "PHONE_BOARD_HOURLY_BUDGET",
                        dict(Config.PHONE_BOARD_HOURLY_BUDGET, linkedin=100.0), raising=False)
    assert controller.rate("p1", "linkedin") == pytest.approx(100.0)


# ------------------------------------------------------------------ latency stretches the gap
def test_high_latency_stretches_the_phone_gap(monkeypatch):
    controller = phone_rates.get_controller()
    assert controller.effective_gap("p1", 1.6) == 1.6, "no measurement = configured gap"
    controller.note("p1", "ok", site="linkedin", latency_ms=6000, now=0)
    assert controller.effective_gap("p1", 1.6) == pytest.approx(6.0)
    claims = _captured_claims(monkeypatch, _dispatcher(), _phone_unit("linkedin", "p1", "linkedin"),
                              PhoneAllocation(475, 100, 304, 71, 1, 1.0))
    assert claims[0]["scope_id"] == "p1"
    assert claims[0]["min_start_gap_seconds"] == pytest.approx(6.0)
    # Another phone keeps the configured pace.
    assert controller.effective_gap("p2", 1.6) == 1.6


def test_latency_gap_is_capped_and_uses_an_average():
    controller = PhoneRateController()
    controller.note("p1", "ok", latency_ms=120_000, now=0)
    assert controller.effective_gap("p1", 1.6) == Config.PHONE_GAP_LATENCY_MAX_S
    controller = PhoneRateController()
    controller.note("p1", "ok", latency_ms=1000, now=0)
    controller.note("p1", "ok", latency_ms=11000, now=1)
    assert controller.latency_s("p1") == pytest.approx(0.7 * 1.0 + 0.3 * 11.0)
    # A failed request's duration is a timeout, not link speed: it must not move the average.
    controller.note("p1", "error", site="linkedin", latency_ms=60_000, now=2)
    assert controller.latency_s("p1") == pytest.approx(4.0)


# ------------------------------------------------------------------ Wellfound route switch
def _wellfound_scan(monkeypatch, released):
    work = {"work_id": "wf-1", "deadline_at": time.time() + 600, "delivery_enabled": 1,
            "root_target_id": "wellfound:broad:india", "kind": "broad"}
    monkeypatch.setattr("src.dispatch.continuous.scans.start_due_generations",
                        lambda *args, **kwargs: 1)
    monkeypatch.setattr("src.dispatch.continuous.scans.claim", lambda *args, **kwargs: [work])
    monkeypatch.setattr("src.dispatch.continuous.scans.release",
                        lambda work_id, owner: released.append(work_id))
    return work


def test_wellfound_direct_route_is_unchanged(monkeypatch):
    released = []
    _wellfound_scan(monkeypatch, released)
    assert Config.WELLFOUND_ROUTE == "direct"

    class NoPoolCalls:
        @staticmethod
        def choose(**kwargs):
            raise AssertionError("the direct route must not ask for a phone")
    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: NoPoolCalls())
    unit = _dispatcher()._claim_wellfound("broad")
    assert (unit.route, unit.route_key) == ("direct", "listing:wellfound")
    assert unit.adapter.proxy_choice is None
    assert unit.estimated_seconds == 2.0
    assert released == []


def test_wellfound_phone_route_uses_a_chosen_phone(monkeypatch):
    released = []
    _wellfound_scan(monkeypatch, released)
    monkeypatch.setattr(Config, "WELLFOUND_ROUTE", "phone", raising=False)
    asked = []

    class OnePhone:
        @staticmethod
        def choose(site=None, **kwargs):
            asked.append(site)
            return "proxy_2", "http://phone-2"
    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: OnePhone())
    unit = _dispatcher()._claim_wellfound("role")
    assert asked == ["wellfound"]
    assert (unit.route, unit.route_key) == ("phone", "phone:proxy_2:wellfound")
    assert unit.adapter.proxy_choice == ("proxy_2", "http://phone-2")
    assert unit.lane == "wellfound-role" and unit.provider == "wellfound"


def test_wellfound_phone_route_without_a_phone_records_no_attempt(monkeypatch):
    released = []
    _wellfound_scan(monkeypatch, released)
    monkeypatch.setattr(Config, "WELLFOUND_ROUTE", "phone", raising=False)

    class NoPhone:
        @staticmethod
        def choose(site=None, **kwargs):
            return None, None
    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: NoPhone())
    labels = {"provider": "wellfound", "lane": "wellfound-broad", "outcome": "no_attempt"}
    before = _sample("feed_work_units_total", **labels)
    dispatch = _dispatcher()
    assert dispatch._claim_wellfound("broad") is None
    assert dispatch._claim_wellfound("broad") is None
    assert released == ["wf-1", "wf-1"], "the work waits; it is not run from the server IP"
    assert _sample("feed_work_units_total", **labels) == before + 1


class _RecordingPool:
    def __init__(self):
        self.reports = []

    def report(self, label, outcome, **kwargs):
        self.reports.append((label, outcome, kwargs.get("site"),
                             kwargs.get("latency_ms") is not None))


class _Session:
    def close(self):
        pass


@pytest.mark.parametrize("kind,outcome", [("blocked", "blocked"), ("rate_limited", "blocked"),
                                          ("transport_failed", "error"),
                                          ("schema_failed", "ok")])
def test_wellfound_adapter_reports_phone_outcomes_like_linkedin_detail(monkeypatch, kind,
                                                                      outcome):
    from src.adapters.wellfound import WellfoundAdapter
    from src.sources import wellfound
    pool = _RecordingPool()
    sessions = []
    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: pool)
    monkeypatch.setattr(wellfound, "_session",
                        lambda proxy_url=None: sessions.append(proxy_url) or _Session())

    def refuse(session, target, filter_new):
        raise wellfound.WellfoundError(kind, "refused")
    monkeypatch.setattr(wellfound, "fetch_target", refuse)
    monkeypatch.setattr("src.registry.scans.retry", lambda *args, **kwargs: "retry_wait")
    work = {"work_id": "wf-1", "root_target_id": "wellfound:role:x", "kind": "role",
            "continuation": {}}
    adapter = WellfoundAdapter(claimed_scan_work=work, claim_owner="o",
                               proxy_choice=("proxy_1", "http://phone-1"))
    assert adapter.fetch() == []
    assert sessions == ["http://phone-1"]
    assert pool.reports == [("proxy_1", outcome, "wellfound", False)]


def test_wellfound_adapter_reports_ok_with_latency_and_direct_reports_nothing(monkeypatch):
    from src.adapters.wellfound import WellfoundAdapter
    from src.sources import wellfound
    pool = _RecordingPool()
    sessions = []
    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: pool)
    monkeypatch.setattr(wellfound, "_session",
                        lambda proxy_url=None: sessions.append(proxy_url) or _Session())
    monkeypatch.setattr(wellfound, "fetch_target",
                        lambda session, target, filter_new: ([], {"rows_seen": 0}))
    work = {"work_id": "wf-1", "root_target_id": "wellfound:role:x", "kind": "role",
            "continuation": {}}
    WellfoundAdapter(claimed_scan_work=work, claim_owner="o",
                     proxy_choice=("proxy_1", "http://phone-1")).fetch()
    WellfoundAdapter(claimed_scan_work=work, claim_owner="o").fetch()
    assert sessions == ["http://phone-1", None]
    assert pool.reports == [("proxy_1", "ok", "wellfound", True)]


def test_wellfound_session_uses_the_phone_proxy():
    from src.sources import wellfound
    session = wellfound._session("http://phone-1")
    try:
        assert session.proxies == {"http": "http://phone-1", "https": "http://phone-1"}
    finally:
        session.close()
    plain = wellfound._session()
    try:
        assert not plain.proxies
    finally:
        plain.close()


def test_manifest_capacity_is_unchanged_by_default():
    from src.registry.catalogs import validate_manifest_capacity
    forecast = validate_manifest_capacity("linkedin", [])
    assert forecast["phone_capacity"] == 2.0 * 475 * 24
