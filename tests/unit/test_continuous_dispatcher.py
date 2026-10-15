import os
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client import REGISTRY

from src.config import Config
from src.dispatch.continuous import (
    ByteBudget, ContinuousDispatcher, Lane, Unit, calculate_phone_allocation,
)


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    from src.registry import db as rdb
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "dispatch.db"), raising=False)
    rdb.reset()
    yield
    rdb.reset()


def _dispatcher(byte_total=32 * 1024 * 1024):
    dispatch = ContinuousDispatcher.__new__(ContinuousDispatcher)
    dispatch.max_workers = 32
    dispatch._futures = {}
    dispatch._inflight = defaultdict(int)
    dispatch._last_no_attempt = {}
    dispatch.bytes = ByteBudget(byte_total)
    dispatch._lanes = []
    dispatch.stop_event = __import__("threading").Event()
    return dispatch


def _unit(name="indeed", route="direct", route_key="listing:indeed", **kwargs):
    return Unit(name, name, object(), False, route, route_key, lambda: None, **kwargs)


def test_decoded_reservations_never_exceed_the_global_budget(monkeypatch):
    dispatch = _dispatcher(byte_total=2 * 1024 * 1024)
    monkeypatch.setattr("src.dispatch.continuous.health.claim_rate_bundle",
                        lambda *args, **kwargs: (True, 0.0))
    one = _unit(estimated_bytes=2 * 1024 * 1024)
    two = _unit("unstop", route_key="listing:unstop", estimated_bytes=1)
    assert dispatch._admit(one) is True
    assert dispatch._admit(two) is False
    dispatch.bytes.release(one.byte_reservation)
    assert dispatch.bytes.used == 0


def test_one_phone_never_has_two_admitted_requests(monkeypatch):
    dispatch = _dispatcher()
    monkeypatch.setattr(Config, "DISPATCH_GLOBAL_START_GAP_S", 0.0, raising=False)
    phone = _unit("linkedin", route="phone", route_key="phone:proxy_1:linkedin")
    dispatch._inflight["phone:proxy_1"] = 1
    assert dispatch._admit(phone) is False


def test_service_gap_preempts_an_older_deadline(monkeypatch):
    dispatch = _dispatcher()
    now = time.time()
    urgent = _unit("ats", deadline_at=now - 100)
    starved = _unit("cutshort", deadline_at=now + 100)
    dispatch._lanes = [
        Lane("ats", 6, lambda: urgent, 10, last_served_at=now),
        Lane("cutshort", 1, lambda: starved, 30, last_served_at=now - 31),
    ]
    assert dispatch._next_unit() is starved


def test_never_served_lane_receives_service_gap_protection(monkeypatch):
    dispatch = _dispatcher()
    now = time.time()
    old_deadline = _unit("ats", deadline_at=now - 100)
    never_served = _unit("cutshort", deadline_at=now + 100)
    dispatch._lanes = [
        Lane("ats", 6, lambda: old_deadline, 10, last_served_at=now),
        Lane("cutshort", 1, lambda: never_served, 0),
    ]
    assert dispatch._next_unit() is never_served


def test_blocked_lane_does_not_hide_another_ready_lane(monkeypatch):
    dispatch = _dispatcher()
    now = time.time()
    blocked = _unit("ats", deadline_at=now - 100)
    runnable = _unit("unstop", deadline_at=now)
    dispatch._lanes = [
        Lane("ats", 6, lambda: blocked, 10, ready=blocked,
             ready_since=now - 20, blocked_until=now + 60),
        Lane("unstop", 1, lambda: runnable, 30),
    ]
    assert dispatch._next_unit() is runnable


def test_weighted_cost_penalizes_large_slow_units(monkeypatch):
    """The old (kill-switch) selector charges bytes and time; WFQ charges 1 per unit."""
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "deadline", raising=False)
    dispatch = _dispatcher()
    small = _unit("indeed", estimated_seconds=1, estimated_bytes=128 * 1024)
    large = _unit("ats", estimated_seconds=12, estimated_bytes=4 * 1024 * 1024)
    dispatch._lanes = [
        Lane("indeed", 2, lambda: small, 20),
        Lane("ats", 6, lambda: large, 10),
    ]
    dispatch._note_lane_started(small)
    dispatch._note_lane_started(large)
    assert dispatch._lanes[1].virtual_finish > dispatch._lanes[0].virtual_finish


def test_every_hidden_board_request_returns_to_the_broker(monkeypatch):
    """One board unit may page, but request two and later cannot bypass route pacing."""
    dispatch = _dispatcher()
    admitted = []
    monkeypatch.setattr(dispatch, "_wait_for_subrequest", lambda unit: admitted.append(unit))

    class Paged:
        needs_enrichment = False

        @staticmethod
        def fetch():
            from src.dispatch.request_gate import before_request
            before_request()
            before_request()
            before_request()
            return []

    unit = Unit("ats", "ats", Paged(), False, "direct", "ats:lv", lambda: None)
    result = dispatch._fetch(unit)
    assert result.error is None
    assert admitted == [unit, unit], "the outer admission pays only for request one"


@pytest.mark.parametrize("kind,insert_sql,expected_adapter", [
    ("ats", "INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
            "VALUES('sr:acme','sr','acme',0,'test')", "AtsAdapter"),
    ("ats", "INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
            "VALUES('oc:jpmc.fa.oraclecloud.com','oc','jpmc.fa.oraclecloud.com',0,'test')",
     "AtsAdapter"),
    ("ats", "INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
            "VALUES('ic:careers-quest','ic','careers-quest',0,'test')", "AtsAdapter"),
    ("ats", "INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
            "VALUES('tl:hyatt/1','tl','hyatt/1',0,'test')", "AtsAdapter"),
    ("workday", "INSERT INTO workday_boards(id,host,tenant,site,next_poll_at,source) "
                "VALUES('acme/external','acme.wd1.myworkdayjobs.com','acme',"
                "'external',0,'test')", "WorkdayAdapter"),
])
def test_large_board_provider_is_claimed_as_one_durable_page(
        monkeypatch, kind, insert_sql, expected_adapter):
    from src.registry import db as rdb
    conn = rdb.connect()
    conn.execute(insert_sql)
    conn.commit()
    dispatch = _dispatcher()
    dispatch.owner = "page-worker"

    unit = dispatch._claim_board(kind)
    assert unit is not None
    assert type(unit.adapter).__name__ == expected_adapter
    assert unit.adapter.claimed_scan_work["continuation"] == {"offset": 0}
    assert conn.execute(
        "SELECT COUNT(*) FROM board_scan_generations WHERE kind=? AND state='active'",
        (kind,)).fetchone()[0] == 1
    unit.release()


def test_jobspy_without_healthy_phone_releases_work_and_throttles_no_attempt(monkeypatch):
    dispatch = _dispatcher()
    dispatch.owner = "dispatcher-test"
    released = []
    work = {"work_id": "scan-1", "deadline_at": time.time()}
    monkeypatch.setattr("src.dispatch.continuous.scans.start_due_generations",
                        lambda *args, **kwargs: 1)
    monkeypatch.setattr("src.dispatch.continuous.scans.claim",
                        lambda *args, **kwargs: [work])
    monkeypatch.setattr("src.dispatch.continuous.scans.release",
                        lambda work_id, owner: released.append((work_id, owner)))

    class NoPhone:
        @staticmethod
        def choose(site=None):
            return None, None

    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: NoPhone())
    monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", False, raising=False)
    labels = {"provider": "linkedin", "lane": "linkedin", "outcome": "no_attempt"}
    before = REGISTRY.get_sample_value("feed_work_units_total", labels) or 0
    assert dispatch._claim_jobspy("linkedin") is None
    assert dispatch._claim_jobspy("linkedin") is None
    after = REGISTRY.get_sample_value("feed_work_units_total", labels) or 0
    assert released == [("scan-1", "dispatcher-test"), ("scan-1", "dispatcher-test")]
    assert after == before + 1, "an unavailable route is visible without log/metric storms"


def test_jobspy_direct_measurement_claims_work_without_a_phone(monkeypatch):
    dispatch = _dispatcher()
    dispatch.owner = "dispatcher-test"
    work = {"work_id": "scan-1", "deadline_at": time.time(), "delivery_enabled": 1}
    monkeypatch.setattr("src.dispatch.continuous.scans.start_due_generations",
                        lambda *args, **kwargs: 1)
    monkeypatch.setattr("src.dispatch.continuous.scans.claim",
                        lambda *args, **kwargs: [work])

    class NoPhone:
        @staticmethod
        def choose(site=None):
            return None, None

    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: NoPhone())
    monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", True, raising=False)
    unit = dispatch._claim_jobspy("linkedin")
    assert unit is not None
    assert unit.route == "direct"
    assert unit.route_key == "direct:linkedin"
    assert unit.adapter.proxy_choice is None


def test_detail_route_circuit_prevents_claiming_and_burning_queue_items(monkeypatch):
    dispatch = _dispatcher()
    claimed = []

    class OpenCircuit:
        @staticmethod
        def choose(site=None):
            assert site == "linkedin"
            return None, None

    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: OpenCircuit())
    monkeypatch.setattr("src.dispatch.continuous.detail_work.claim",
                        lambda *args, **kwargs: claimed.append(True))
    monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", False, raising=False)
    assert dispatch._claim_detail("linkedin") is None
    assert claimed == [], "an open route must pause before an item attempt is consumed"


def test_expired_linkedin_detail_closes_before_phone_selection(monkeypatch):
    from src.pipeline.freshness import POLICY_VERSION
    from src.registry import detail_work

    boundary = datetime.now(timezone.utc) - timedelta(seconds=5)
    detail_work.enqueue("linkedin", "li:expired", "fp", {
        "deliverable_until": boundary.isoformat(),
        "freshness_policy_version": POLICY_VERSION,
        "job": {"url_hash": "hash", "url": "https://linkedin.com/jobs/view/1"},
    })
    monkeypatch.setattr(
        "src.sources.proxy_pool.get_pool",
        lambda: (_ for _ in ()).throw(AssertionError("phone selection must not run")),
    )
    seen = []
    monkeypatch.setattr("src.registry.listings.mark_seen",
                        lambda source, rows: seen.extend(rows))

    assert _dispatcher()._claim_detail("linkedin") is None
    assert detail_work.counts("linkedin") == {"freshness_expired": 1}
    assert seen == [("hash", "https://linkedin.com/jobs/view/1")]


def test_one_linkedin_refusal_opens_route_before_the_next_queued_item(monkeypatch):
    from src.pipeline.freshness import POLICY_VERSION
    from src.registry import db as rdb, detail_work
    from src.sources.proxy_pool import ProxyPool

    pool = ProxyPool(["http://phone"])
    monkeypatch.setattr("src.sources.proxy_pool.get_pool", lambda: pool)
    monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", False, raising=False)
    monkeypatch.setattr("src.sources.linkedin.fetch_detail",
                        lambda *args, **kwargs: (None, "blocked_429"))
    boundary = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    for index in range(3):
        detail_work.enqueue("linkedin", f"li:{index}", f"fp:{index}", {
            "deliverable_until": boundary,
            "freshness_policy_version": POLICY_VERSION,
            "job": {"id": str(index), "url": f"https://linkedin/jobs/{index}",
                    "url_hash": f"h{index}"},
            "target": {"kind": "linkedin", "delivery_enabled": 1},
        })
    dispatch = _dispatcher()
    first = dispatch._claim_detail("linkedin")
    assert first is not None
    assert first.adapter.fetch() == []

    before = list(rdb.connect().execute(
        "SELECT work_key,attempts,state FROM detail_work ORDER BY work_key"))
    assert dispatch._claim_detail("linkedin") is None
    after = list(rdb.connect().execute(
        "SELECT work_key,attempts,state FROM detail_work ORDER BY work_key"))
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    assert sum(row["attempts"] for row in after) == 1


@pytest.mark.parametrize("debts", [5, 10, 15])
def test_dynamic_phone_allocation_keeps_up_with_observed_detail_arrivals(debts):
    allocation = calculate_phone_allocation(
        1, debts, pending=100, completed_recent=debts * 10, pages_recent=10)
    assert allocation.total == 475
    assert allocation.naukri > 0
    assert allocation.linkedin_query > 0
    assert allocation.linkedin_detail >= allocation.linkedin_query * debts
    assert (allocation.linkedin_query + allocation.linkedin_detail + allocation.naukri ==
            allocation.total)


def test_phone_allocation_tracks_phone_health_and_protects_naukri():
    one = calculate_phone_allocation(1, 15, pending=100)
    two = calculate_phone_allocation(2, 15, pending=100)
    none = calculate_phone_allocation(0, 15, pending=100)
    assert two.total == one.total * 2
    assert two.linkedin_detail > one.linkedin_detail
    assert one.naukri > 0 and two.naukri > one.naukri
    assert none == type(none)(0, 0, 0, 0, 0, 0.0)


def test_phone_outage_alerts_after_thirty_minutes_and_once_on_recovery(monkeypatch):
    dispatch = _dispatcher()
    sent = []

    class Alerts:
        def send_phone_pool_outage_alert(self, minutes, states):
            sent.append(("down", minutes, len(states)))
            return True

        def send_phone_pool_recovered_alert(self, label):
            sent.append(("up", label))
            return True

    monkeypatch.setattr("src.dispatch.continuous.try_admin_alert",
                        lambda callback: callback(Alerts()))
    down = [{"proxy": "proxy_1", "state": "open", "confirmed_healthy": False},
            {"proxy": "proxy_2", "state": "half_open", "confirmed_healthy": False}]
    dispatch._observe_phone_outage(down, now=100)
    dispatch._observe_phone_outage(down, now=1899)
    assert sent == []
    dispatch._observe_phone_outage(down, now=1900)
    dispatch._observe_phone_outage(down, now=2500)
    assert sent == [("down", 30, 2)]
    dispatch._observe_phone_outage(
        [{"proxy": "proxy_2", "state": "closed", "confirmed_healthy": True}], now=2501)
    assert sent == [("down", 30, 2), ("up", "proxy_2")]


def test_phone_circuit_state_is_published_as_a_bounded_one_hot_metric():
    ContinuousDispatcher._publish_phone_budgets([], phone_states=[
        {"proxy": "proxy_1", "state": "half_open"},
    ], now=100)
    name = "feed_phone_health_state"
    assert REGISTRY.get_sample_value(name, {"phone": "proxy_1", "state": "closed"}) == 0
    assert REGISTRY.get_sample_value(name, {"phone": "proxy_1", "state": "open"}) == 0
    assert REGISTRY.get_sample_value(name, {"phone": "proxy_1", "state": "half_open"}) == 1


# ------------------------------------------------------------------ release soak: ATS lane
def test_ashby_board_reserves_a_bounded_share_not_the_whole_budget():
    """Soak: every Ashby unit reserved all 32 MiB, so it could start only when no other unit
    held a byte, and ATS ran in bursts minutes apart."""
    from src.registry import db as rdb
    conn = rdb.connect()
    conn.execute("INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
                 "VALUES('as:acme','as','acme',0,'test')")
    conn.commit()
    dispatch = _dispatcher()
    dispatch.owner = "ashby-worker"
    unit = dispatch._claim_board("ats")
    assert unit is not None and unit.route_key == "ats:as"
    assert unit.estimated_bytes == Config.DISPATCH_ASHBY_DECODED_BYTES
    assert unit.estimated_bytes < dispatch.bytes.total
    unit.release()


def _byte_lane_dispatcher(monkeypatch, byte_total, units):
    dispatch = _dispatcher(byte_total=byte_total)
    monkeypatch.setattr("src.dispatch.continuous.health.claim_rate_bundle",
                        lambda *args, **kwargs: (True, 0.0))
    started = []
    monkeypatch.setattr(dispatch, "_start", started.append)
    pending = list(units)
    dispatch._lanes = [Lane("ats", 6, lambda: pending.pop(0) if pending else None, 10)]
    return dispatch, started


def test_a_unit_short_of_bytes_does_not_hold_its_lane(monkeypatch):
    """Soak: the waiting Ashby unit sat in lane.ready, so no other ATS vendor was claimed."""
    ashby = _unit("ats", route_key="ats:as", estimated_bytes=8)
    greenhouse = _unit("ats", route_key="ats:gh", estimated_bytes=2)
    dispatch, started = _byte_lane_dispatcher(monkeypatch, 10, [ashby, greenhouse])
    assert dispatch.bytes.try_acquire(6)          # other in-flight work holds 6 of 10 bytes
    lane = dispatch._lanes[0]

    dispatch._dispatch_once()
    assert lane.byte_waiters == [ashby] and lane.ready is None

    dispatch._dispatch_once()
    assert started == [greenhouse], "the lane claimed and started the next vendor at once"


def test_oldest_byte_waiter_gets_held_bytes_and_cannot_starve(monkeypatch):
    ashby = _unit("ats", route_key="ats:as", estimated_bytes=8)
    dispatch, started = _byte_lane_dispatcher(monkeypatch, 10, [ashby])
    assert dispatch.bytes.try_acquire(6)
    dispatch._dispatch_once()
    lane = dispatch._lanes[0]
    assert lane.byte_waiters == [ashby]

    ashby.byte_wait_since -= Config.DISPATCH_BYTE_HOLD_AFTER_S + 1
    ashby.retry_at = 0
    dispatch._admit_byte_waiters()
    assert dispatch.bytes.held == 8
    small = _unit("unstop", route_key="listing:unstop", estimated_bytes=2)
    assert dispatch._admit(small) is False and small.blocked_on == "bytes", \
        "2 bytes are free, but taking them would push the waiting Ashby unit back again"

    dispatch.bytes.release(6)                     # the writer finishes the other work
    ashby.retry_at = 0
    dispatch._admit_byte_waiters()
    assert started == [ashby] and lane.byte_waiters == []
    assert dispatch.bytes.held == 0


def test_before_the_hold_delay_free_bytes_go_to_whatever_fits(monkeypatch):
    ashby = _unit("ats", route_key="ats:as", estimated_bytes=8)
    dispatch, _started = _byte_lane_dispatcher(monkeypatch, 10, [ashby])
    assert dispatch.bytes.try_acquire(6)
    dispatch._dispatch_once()
    ashby.retry_at = 0
    dispatch._admit_byte_waiters()
    assert dispatch.bytes.held == 0
    assert dispatch._admit(_unit("unstop", route_key="listing:unstop", estimated_bytes=2))


def test_full_waiter_list_falls_back_to_the_lane_head(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_LANE_BYTE_WAITERS", 1, raising=False)
    first = _unit("ats", route_key="ats:as", estimated_bytes=8)
    second = _unit("ats", route_key="ats:as", estimated_bytes=8)
    dispatch, started = _byte_lane_dispatcher(monkeypatch, 10, [first, second])
    assert dispatch.bytes.try_acquire(6)
    dispatch._dispatch_once()
    dispatch._dispatch_once()
    lane = dispatch._lanes[0]
    assert lane.byte_waiters == [first] and lane.ready is second and started == []


def test_stop_releases_byte_waiters(monkeypatch):
    released = []
    unit = Unit("ats", "ats", object(), False, "direct", "ats:as",
                lambda: released.append("ashby"), estimated_bytes=8)
    dispatch = _dispatcher()
    dispatch.thread = dispatch.processor = None
    dispatch.executor = __import__("concurrent.futures").futures.ThreadPoolExecutor(1)
    dispatch._lanes = [Lane("ats", 6, lambda: None, 10, byte_waiters=[unit])]
    dispatch.stop(timeout=0)
    assert released == ["ashby"] and dispatch._lanes[0].byte_waiters == []


# ------------------------------------------------------------------ release soak: causes
class _Health:
    def __init__(self):
        self.calls = []

    def record_source_health(self, source, **kwargs):
        self.calls.append((source, kwargs))


def _degraded_unit(run_failure=None):
    class Degraded:
        needs_enrichment = False
        run_outcome = "degraded"

        def __init__(self):
            self.run_failure = run_failure or {}
            self.claimed_scan_work = {"board": {"id": "acme/external"}, "work_id": "w1"}

        def commit(self, stats):
            pass

    return Unit("workday", "workday", Degraded(), False, "direct",
                "workday:acme.wd1:acme", lambda: None, provider="workday")


def test_degraded_unit_logs_its_cause_and_counts_as_partial(monkeypatch, caplog):
    import logging
    from src.dispatch.continuous import Fetched
    dispatch = _dispatcher()
    dispatch.db = _Health()
    monkeypatch.setattr("src.dispatch.continuous.pipeline.ingest",
                        lambda raws, **kwargs: {"fetched": 0, "written": 0})
    unit = _degraded_unit({"target_id": "acme/external", "failure_kind": "rate_limited",
                           "http_status": 429, "error_type": None, "error": None})
    labels = {"source": "workday", "status": "partial"}
    error_labels = {"source": "workday", "status": "error"}
    before = REGISTRY.get_sample_value("feed_source_runs_total", labels) or 0
    errors_before = REGISTRY.get_sample_value("feed_source_runs_total", error_labels) or 0
    with caplog.at_level(logging.WARNING):
        dispatch._process(Fetched(unit, [], 10))
    assert REGISTRY.get_sample_value("feed_source_runs_total", labels) == before + 1
    assert (REGISTRY.get_sample_value("feed_source_runs_total", error_labels) or 0) == \
        errors_before, "source health does not call a partial unit a failure; neither may this"
    warnings = [r for r in caplog.records if getattr(r, "event", "") == "dispatcher_unit_degraded"]
    assert len(warnings) == 1
    record = warnings[0]
    assert (record.lane, record.provider, record.target_id, record.failure_kind,
            record.http_status) == ("workday", "workday", "acme/external", "rate_limited", 429)


def test_degraded_unit_without_adapter_cause_still_names_its_target(monkeypatch, caplog):
    import logging
    from src.dispatch.continuous import Fetched
    dispatch = _dispatcher()
    dispatch.db = _Health()
    monkeypatch.setattr("src.dispatch.continuous.pipeline.ingest",
                        lambda raws, **kwargs: {"fetched": 0, "written": 0})
    with caplog.at_level(logging.WARNING):
        dispatch._process(Fetched(_degraded_unit(), [], 10))
    record = next(r for r in caplog.records
                  if getattr(r, "event", "") == "dispatcher_unit_degraded")
    assert record.target_id == "acme/external" and record.failure_kind == "unknown"


def test_a_long_byte_waiter_returns_its_claim_before_the_lease_expires(monkeypatch):
    """Board leases (300 s) are not renewed. A waiter that kept its claim longer could be
    claimed again by the dispatcher and fetched twice."""
    released = []
    ashby = Unit("ats", "ats", object(), False, "direct", "ats:as",
                 lambda: released.append("as"), estimated_bytes=8)
    dispatch, started = _byte_lane_dispatcher(monkeypatch, 10, [ashby])
    assert dispatch.bytes.try_acquire(6)
    dispatch._dispatch_once()
    lane = dispatch._lanes[0]
    assert lane.byte_waiters == [ashby]

    ashby.byte_wait_since -= Config.DISPATCH_BYTE_WAITER_MAX_S + 1
    dispatch._admit_byte_waiters()
    assert lane.byte_waiters == [] and released == ["as"] and started == []
    assert Config.DISPATCH_BYTE_WAITER_MAX_S < 300


# ------------------------------------------------------------------ fetch-exception backoff
def _failing_unit(retry=None, release=None, lane="indeed"):
    calls = {"retry": [], "release": 0}

    def _release():
        calls["release"] += 1

    def _retry(error):
        calls["retry"].append(error)
        return retry(error) if callable(retry) else retry

    unit = Unit(lane, lane, object(), False, "direct", f"listing:{lane}",
                release or _release, retry=_retry if retry is not None else None,
                provider=lane)
    return unit, calls


def _process_error(dispatch, unit, error):
    from src.dispatch.continuous import Fetched
    dispatch.db = None
    dispatch._board_fetch_errors = {}
    dispatch._process(Fetched(unit, [], 5, error))


def test_fetch_exception_backs_off_the_unit_instead_of_releasing_it():
    """Load lab: release-without-backoff re-ran one failing page 336 times in 8.5 minutes."""
    unit, calls = _failing_unit(retry="retry_wait")
    _process_error(_dispatcher(), unit, ValueError("bad payload"))
    assert calls["release"] == 0
    assert calls["retry"] and calls["retry"][0].startswith("ValueError: bad payload")


def test_deploy_stop_releases_without_counting_an_attempt():
    unit, calls = _failing_unit(retry="retry_wait")
    _process_error(_dispatcher(), unit, RuntimeError("dispatcher_stopping"))
    assert calls["retry"] == [] and calls["release"] == 1


def test_non_exception_base_errors_are_released_not_backed_off():
    unit, calls = _failing_unit(retry="retry_wait")
    _process_error(_dispatcher(), unit, KeyboardInterrupt())
    assert calls["retry"] == [] and calls["release"] == 1


def test_kill_switch_restores_plain_release(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_FETCH_ERROR_BACKOFF", False, raising=False)
    unit, calls = _failing_unit(retry="retry_wait")
    _process_error(_dispatcher(), unit, ValueError("x"))
    assert calls["retry"] == [] and calls["release"] == 1


def test_backoff_failure_falls_back_to_release():
    def broken(_error):
        raise RuntimeError("registry busy")
    unit, calls = _failing_unit(retry=broken)
    _process_error(_dispatcher(), unit, ValueError("x"))
    assert calls["release"] == 1


def test_dead_unit_alerts_once_per_window(monkeypatch):
    sent = []
    monkeypatch.setattr("src.dispatch.continuous.try_admin_alert", sent.append)
    dispatch = _dispatcher()
    for _ in range(3):
        unit, _calls = _failing_unit(retry="dead")
        _process_error(dispatch, unit, ValueError("x"))
    assert len(sent) == 1


def test_failing_board_is_not_claimed_again_until_its_backoff_passes(monkeypatch):
    """End to end on the real registry: claim, fail, and the board is no longer due."""
    from src.registry import boards
    from src.registry import db as rdb
    conn = rdb.connect()
    conn.execute("INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
                 "VALUES('gh:acme','gh','acme',0,'test')")
    conn.commit()
    dispatch = _dispatcher()
    dispatch.owner = "worker"
    dispatch._board_fetch_errors = {}
    unit = dispatch._claim_board("ats")
    assert unit is not None
    _process_error_keep = dispatch._board_fetch_errors
    from src.dispatch.continuous import Fetched
    dispatch.db = None
    dispatch._process(Fetched(unit, [], 5, ValueError("parser bug")))
    assert dispatch._board_fetch_errors is _process_error_keep
    assert dispatch._board_fetch_errors[("ats", "gh:acme")] == 1
    assert boards.claim_due_boards("ats", 5, owner="worker") == []
    due = conn.execute("SELECT next_poll_at FROM ats_boards WHERE id='gh:acme'").fetchone()[0]
    assert due >= time.time() + 50


def test_board_backoff_reports_dead_once_at_the_threshold_and_resets_on_success(monkeypatch):
    monkeypatch.setattr("src.registry.boards.retry_board_claim",
                        lambda *a, **k: 60)
    dispatch = _dispatcher()
    dispatch.owner = "w"
    dispatch._board_fetch_errors = {}
    key = ("ats", "gh:x")
    states = [dispatch._retry_board(key)
              for _ in range(Config.DISPATCH_FETCH_ERROR_ALERT_ATTEMPTS + 2)]
    assert states.count("dead") == 1
    assert states[Config.DISPATCH_FETCH_ERROR_ALERT_ATTEMPTS - 1] == "dead"
    dispatch._board_fetch_errors.pop(key, None)      # what on_fetch_ok does
    assert dispatch._retry_board(key) == "retry_wait"


# ------------------------------------------------------------------ idle-lane backoff
def _counting_lane(name, result=None):
    calls = []

    def claim():
        calls.append(time.time())
        return result() if callable(result) else result
    return Lane(name, 1, claim, 30), calls


def test_an_empty_lane_is_not_claimed_again_until_its_backoff_passes(monkeypatch):
    """Load lab: ~233 SQLite claim transactions per second while idle."""
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 1.0, raising=False)
    dispatch = _dispatcher()
    lanes = [_counting_lane(f"lane-{i}") for i in range(14)]
    dispatch._lanes = [lane for lane, _calls in lanes]
    for _ in range(200):                      # a tight broker loop, far below 1 s
        dispatch._next_unit()
    assert all(len(calls) == 1 for _lane, calls in lanes)
    for lane, _calls in lanes:
        lane.idle_until = time.time() - 0.001  # the backoff has passed
    dispatch._next_unit()
    assert all(len(calls) == 2 for _lane, calls in lanes)


def test_a_lane_with_work_is_claimed_again_immediately(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 1.0, raising=False)
    dispatch = _dispatcher()
    lane, calls = _counting_lane("busy", result=lambda: _unit("busy"))
    dispatch._lanes = [lane]
    assert dispatch._next_unit() is not None
    assert dispatch._next_unit() is not None
    assert len(calls) == 2 and lane.idle_until == 0.0


def test_idle_backoff_kill_switch_claims_on_every_pass(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 0.0, raising=False)
    dispatch = _dispatcher()
    lane, calls = _counting_lane("empty")
    dispatch._lanes = [lane]
    for _ in range(5):
        dispatch._next_unit()
    assert len(calls) == 5


def test_broker_sleeps_until_the_first_idle_lane_may_be_claimed(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 0.4, raising=False)
    dispatch = _dispatcher()
    lane, _calls = _counting_lane("empty")
    dispatch._lanes = [lane]
    dispatch._next_unit()
    delay = dispatch._next_wake_delay()
    assert 0.3 <= delay <= 0.41


# ------------------------------------------------------------------ capacity metrics
def _sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_claims_and_picks_are_counted_by_lane_and_reason(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 1.0, raising=False)
    dispatch = _dispatcher()
    empty, _ = _counting_lane("m-empty")
    busy, _ = _counting_lane("m-busy", result=lambda: _unit("m-busy"))
    dispatch._lanes = [empty, busy]
    before = (_sample("feed_dispatch_claims_total", lane="m-empty", result="empty"),
              _sample("feed_dispatch_claims_total", lane="m-busy", result="hit"),
              _sample("feed_dispatch_picks_total", lane="m-busy", reason="order"))
    dispatch._next_unit()
    after = (_sample("feed_dispatch_claims_total", lane="m-empty", result="empty"),
             _sample("feed_dispatch_claims_total", lane="m-busy", result="hit"),
             _sample("feed_dispatch_picks_total", lane="m-busy", reason="order"))
    assert [b - a for a, b in zip(before, after)] == [1, 1, 1]
    busy.ready = _unit("m-busy")
    busy.last_served_at = time.time() - busy.max_service_gap - 1
    floor_before = _sample("feed_dispatch_picks_total", lane="m-busy", reason="floor")
    dispatch._next_unit()
    assert _sample("feed_dispatch_picks_total", lane="m-busy", reason="floor") == floor_before + 1


def test_handoff_wait_is_counted_when_the_writer_is_behind(monkeypatch):
    """Kill-switch value 0.1 s: the old blocking put, which the wait counter measures."""
    monkeypatch.setattr(Config, "DISPATCH_HANDOFF_PUT_TIMEOUT_S", 0.1, raising=False)
    import queue as queue_mod
    from concurrent.futures import Future
    dispatch = _dispatcher()
    dispatch.handoff = queue_mod.Queue(maxsize=1)
    dispatch.handoff.put("full")
    future = Future()
    future.set_result("fetched")
    dispatch._futures = {future: _unit()}
    before = _sample("feed_dispatch_handoff_wait_seconds_total")
    assert dispatch._collect_finished() is False
    assert _sample("feed_dispatch_handoff_wait_seconds_total") >= before + 0.09


def test_host_cpu_sampler_reports_busy_and_steal(tmp_path):
    from src import metrics
    stat = tmp_path / "stat"
    metrics._host_cpu_previous = None
    stat.write_text("cpu  100 0 100 700 0 0 0 100 0 0\ncpu0 1 1 1 1\n")
    assert metrics.sample_host_cpu(str(stat)) is False          # first call: baseline only
    stat.write_text("cpu  200 0 200 1300 0 0 0 300 0 0\n")       # +1000 jiffies
    assert metrics.sample_host_cpu(str(stat)) is True
    assert _sample("feed_host_cpu_ratio", mode="busy") == pytest.approx(0.2)
    assert _sample("feed_host_cpu_ratio", mode="steal") == pytest.approx(0.2)
    assert metrics.sample_host_cpu(str(tmp_path / "missing")) is False


def test_writer_time_is_split_into_busy_and_duty_sleep(monkeypatch):
    import queue as queue_mod
    dispatch = _dispatcher()
    dispatch.handoff = queue_mod.Queue(maxsize=2)
    dispatch.handoff.put("work")
    monkeypatch.setattr(dispatch, "_process", lambda fetched: time.sleep(0.02), raising=False)
    monkeypatch.setattr(dispatch, "_respect_processor_cpu_duty",
                        lambda *args: time.sleep(0.03), raising=False)
    dispatch.stop_event.set()          # drain what is queued, then leave the loop
    busy = _sample("feed_dispatch_writer_seconds_total", state="busy")
    sleep = _sample("feed_dispatch_writer_seconds_total", state="duty_sleep")
    dispatch._process_loop()
    assert _sample("feed_dispatch_writer_seconds_total", state="busy") >= busy + 0.015
    assert _sample("feed_dispatch_writer_seconds_total", state="duty_sleep") >= sleep + 0.025


# ------------------------------------------------------------------ writer: clock, backstop
def _burn_cpu(seconds):
    end = time.process_time() + seconds
    while time.process_time() < end:
        pass


def _duty_delay(dispatch, monkeypatch, burn_elsewhere):
    import threading
    waits = []
    monkeypatch.setattr(dispatch.stop_event, "wait", lambda t: waits.append(t) or False)
    monkeypatch.setattr(dispatch, "_process_cpu_backstop_delay", lambda: 0.0)
    wall = time.perf_counter()
    cpu = dispatch._cpu_clock()
    worker = threading.Thread(target=_burn_cpu, args=(burn_elsewhere,))
    worker.start()
    worker.join()
    dispatch._respect_processor_cpu_duty(cpu, wall)
    return sum(waits)


def test_fetch_thread_cpu_does_not_make_the_writer_sleep(monkeypatch):
    """The old process-wide clock charged the writer for every thread's CPU (~4.5k units/h)."""
    monkeypatch.setattr(Config, "DISPATCH_PROCESSOR_CPU_CLOCK", "thread", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_PROCESSOR_CPU_DUTY", 0.15, raising=False)
    assert _duty_delay(_dispatcher(), monkeypatch, 0.2) < 0.2


def test_process_clock_kill_switch_restores_the_old_rule(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_PROCESSOR_CPU_CLOCK", "process", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_PROCESSOR_CPU_DUTY", 0.10, raising=False)
    assert _duty_delay(_dispatcher(), monkeypatch, 0.2) > 1.0


def test_the_writer_own_cpu_still_obeys_its_duty(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_PROCESSOR_CPU_CLOCK", "thread", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_PROCESSOR_CPU_DUTY", 0.15, raising=False)
    dispatch = _dispatcher()
    waits = []
    monkeypatch.setattr(dispatch.stop_event, "wait", lambda t: waits.append(t) or False)
    monkeypatch.setattr(dispatch, "_process_cpu_backstop_delay", lambda: 0.0)
    wall, cpu = time.perf_counter(), dispatch._cpu_clock()
    _burn_cpu(0.1)                                  # the writer thread's own work
    dispatch._respect_processor_cpu_duty(cpu, wall)
    assert sum(waits) >= 0.4                        # 0.1 / 0.15 - 0.1 = about 0.57 s


def test_process_cpu_backstop(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_PROCESS_CPU_CEILING", 0.5, raising=False)
    monkeypatch.setattr(Config, "DISPATCH_PROCESS_CPU_WINDOW_S", 60.0, raising=False)
    dispatch = _dispatcher()
    assert dispatch._process_cpu_backstop_delay(now=0, process_cpu=0) == 0.0
    assert dispatch._process_cpu_backstop_delay(now=5, process_cpu=5) == 0.0     # too short
    assert dispatch._process_cpu_backstop_delay(now=60, process_cpu=20) == 0.0   # 0.33 < 0.5
    assert dispatch._process_cpu_backstop_delay(now=61, process_cpu=45) == 2.0   # 0.74: capped
    monkeypatch.setattr(Config, "DISPATCH_PROCESS_CPU_CEILING", 0.0, raising=False)
    assert dispatch._process_cpu_backstop_delay(now=62, process_cpu=60) == 0.0   # switched off


def test_backstop_window_slides(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_PROCESS_CPU_CEILING", 0.5, raising=False)
    monkeypatch.setattr(Config, "DISPATCH_PROCESS_CPU_WINDOW_S", 60.0, raising=False)
    dispatch = _dispatcher()
    dispatch._process_cpu_backstop_delay(now=0, process_cpu=0)
    dispatch._process_cpu_backstop_delay(now=30, process_cpu=29)    # a busy first half-minute
    delay = None
    for second in range(31, 200, 10):
        delay = dispatch._process_cpu_backstop_delay(now=second, process_cpu=29)
    assert delay == 0.0                                              # the burst aged out


# ------------------------------------------------------------------ health coalescing
class _HealthDb:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def record_source_health(self, source, ok, outcome=None, counts=None, **_kw):
        if self.fail:
            raise RuntimeError("mongo down")
        self.calls.append((source, ok, outcome))
        return {}


def _health_dispatcher(monkeypatch, interval=30.0):
    monkeypatch.setattr(Config, "DISPATCH_HEALTH_COALESCE_S", interval, raising=False)
    dispatch = _dispatcher()
    dispatch.db = _HealthDb()
    return dispatch


def test_repeated_success_is_written_once_per_interval(monkeypatch):
    dispatch = _health_dispatcher(monkeypatch)
    for _ in range(5):
        dispatch._record_health("ats", ok=True, outcome="success", counts={})
    assert dispatch.db.calls == [("ats", True, "success")]
    assert "ats" in dispatch._health_pending


def test_every_failure_and_every_change_is_written_at_once(monkeypatch):
    """The breaker streak must count every failure, and a recovery must reset it at once."""
    dispatch = _health_dispatcher(monkeypatch)
    sequence = [(True, "success"), (False, "transient_failure"), (False, "transient_failure"),
                (True, "success"), (True, "success"), (False, "degraded"), (False, "degraded")]
    for ok, outcome in sequence:
        dispatch._record_health("naukri", ok=ok, outcome=outcome, counts={})
    assert [(ok, outcome) for _s, ok, outcome in dispatch.db.calls] == [
        (True, "success"), (False, "transient_failure"), (False, "transient_failure"),
        (True, "success"), (False, "degraded")]


def test_sources_are_coalesced_independently(monkeypatch):
    dispatch = _health_dispatcher(monkeypatch)
    for source in ("ats", "workday", "ats", "workday"):
        dispatch._record_health(source, ok=True, outcome="success", counts={})
    assert [call[0] for call in dispatch.db.calls] == ["ats", "workday"]


def test_a_repeat_after_the_interval_is_written(monkeypatch):
    dispatch = _health_dispatcher(monkeypatch, interval=30.0)
    dispatch._record_health("ats", ok=True, outcome="success", counts={})
    state, at = dispatch._health_written["ats"]
    dispatch._health_written["ats"] = (state, at - 31)
    dispatch._record_health("ats", ok=True, outcome="success", counts={"n": 2})
    assert len(dispatch.db.calls) == 2 and "ats" not in dispatch._health_pending


def test_pending_health_is_flushed_when_due_and_on_stop(monkeypatch):
    dispatch = _health_dispatcher(monkeypatch, interval=30.0)
    dispatch._record_health("ats", ok=True, outcome="success", counts={})
    dispatch._record_health("ats", ok=True, outcome="success", counts={"n": 2})
    assert dispatch._flush_health() == 0                 # not due yet
    assert dispatch._flush_health(max_age=0.0) == 1      # what stop() does
    assert len(dispatch.db.calls) == 2 and dispatch._health_pending == {}


def test_health_flush_failure_keeps_the_pending_write(monkeypatch):
    dispatch = _health_dispatcher(monkeypatch)
    dispatch._record_health("ats", ok=True, outcome="success", counts={})
    dispatch._record_health("ats", ok=True, outcome="success", counts={})
    dispatch.db.fail = True
    assert dispatch._flush_health(max_age=0.0) == 0
    assert "ats" in dispatch._health_pending


def test_health_coalescing_kill_switch_writes_every_unit(monkeypatch):
    dispatch = _health_dispatcher(monkeypatch, interval=0.0)
    for _ in range(3):
        dispatch._record_health("ats", ok=True, outcome="success", counts={})
    assert len(dispatch.db.calls) == 3


# ------------------------------------------------------------------ non-blocking handoff
def test_a_full_handoff_does_not_block_the_broker(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_HANDOFF_PUT_TIMEOUT_S", 0.0, raising=False)
    import queue as queue_mod
    from concurrent.futures import Future
    dispatch = _dispatcher()
    dispatch.handoff = queue_mod.Queue(maxsize=1)
    dispatch.handoff.put("full")
    future = Future()
    future.set_result("fetched")
    dispatch._futures = {future: _unit()}
    started = time.perf_counter()
    assert dispatch._collect_finished() is False
    assert time.perf_counter() - started < 0.05
    assert future in dispatch._futures                    # kept, handed over next pass
    assert dispatch._next_wake_delay() == pytest.approx(0.01)
    dispatch.handoff.get()
    assert dispatch._collect_finished() is True and dispatch._futures == {}


# ------------------------------------------------------------------ multi-start
def _recording_dispatcher(monkeypatch):
    dispatch = _dispatcher()
    started = []

    def start(unit):          # the real _start minus the executor
        dispatch._mark_started(unit)
        dispatch._note_lane_started(unit)
        started.append(unit)
    monkeypatch.setattr(dispatch, "_start", start)
    monkeypatch.setattr("src.dispatch.continuous.health.claim_rate_bundle",
                        lambda *args, **kwargs: (True, 0.0))
    return dispatch, started


def test_a_refused_head_does_not_end_the_pass(monkeypatch):
    """Load lab: one start per pass let a refused head stop every other lane."""
    monkeypatch.setattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 0, raising=False)
    dispatch, started = _recording_dispatcher(monkeypatch)
    dispatch._inflight["listing:wellfound"] = 1            # Wellfound route already full
    wellfound = Lane("wellfound-broad", 5,
                     lambda: _unit("wellfound-broad", route_key="listing:wellfound"), 45)
    indeed = Lane("indeed", 2, lambda: _unit("indeed"), 20)
    dispatch._lanes = [wellfound, indeed]
    dispatch._dispatch_once()
    assert [unit.lane for unit in started][:1] == ["indeed"]
    assert wellfound.ready is not None and wellfound.ready.blocked_on == "route"


def test_selections_per_pass_are_bounded(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 0, raising=False)
    dispatch, started = _recording_dispatcher(monkeypatch)
    claims = []

    def claim():
        claims.append(1)
        return _unit("indeed")
    dispatch._lanes = [Lane(f"l{i}", 1, claim, 30) for i in range(3)]
    dispatch._dispatch_once()
    assert len(started) == 2 * 3                          # automatic: 2 x lanes
    assert len(claims) <= 2 * 3 + 3


def test_multi_start_stops_at_the_worker_ceiling(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 50, raising=False)
    dispatch, started = _recording_dispatcher(monkeypatch)
    dispatch.max_workers = 4
    monkeypatch.setattr(dispatch, "_start",
                        lambda unit: (dispatch._futures.__setitem__(object(), unit),
                                      started.append(unit)))
    dispatch._lanes = [Lane("l", 1, lambda: _unit("indeed"), 30)]
    dispatch._dispatch_once()
    assert len(started) == 4


def test_multi_start_kill_switch_starts_one_unit_per_pass(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 1, raising=False)
    dispatch, started = _recording_dispatcher(monkeypatch)
    dispatch._lanes = [Lane(f"l{i}", 1, lambda: _unit("indeed"), 30) for i in range(3)]
    dispatch._dispatch_once()
    assert len(started) == 1


def test_an_idle_pass_claims_each_empty_lane_once(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 0, raising=False)
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 1.0, raising=False)
    dispatch, _started = _recording_dispatcher(monkeypatch)
    lanes = [_counting_lane(f"e{i}") for i in range(14)]
    dispatch._lanes = [lane for lane, _calls in lanes]
    for _ in range(50):
        dispatch._dispatch_once()
    assert all(len(calls) == 1 for _lane, calls in lanes)


def test_every_route_envelope_holds_under_multi_start(monkeypatch):
    """Property test on the REAL token contracts (durable SQLite rate bundles).

    Many lanes compete for the same routes for ~3 s with multi-start on.  Every recorded start
    must respect: Wellfound one per 30 s and one in flight, each phone one in flight and 1.6 s
    apart, ATS vendor in-flight limits and 0.25 s per-host gap, the 0.05 s global gap and the
    direct request rate.
    """
    import random
    from src.dispatch.continuous import PhoneAllocation
    monkeypatch.setattr(Config, "DISPATCH_MULTI_START_ATTEMPTS", 0, raising=False)
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 0.0, raising=False)
    rng = random.Random(7)
    dispatch = _dispatcher()
    monkeypatch.setattr(dispatch, "_phone_allocation",
                        lambda now=None: PhoneAllocation(950, 300, 500, 142, 2, 1.0))
    starts, live, grants = [], [], []
    from src.registry import health as health_mod
    real_bundle = health_mod.claim_rate_bundle

    def recording_bundle(claims, now=None):
        allowed, wait = real_bundle(claims, now=now)
        if allowed:
            grants.append((now, [claim["scope_id"] for claim in claims]))
        return allowed, wait
    monkeypatch.setattr("src.dispatch.continuous.health.claim_rate_bundle", recording_bundle)

    def start(unit):
        dispatch._mark_started(unit)
        dispatch._note_lane_started(unit)
        starts.append((time.time(), unit.route, unit.route_key))
        live.append((time.time() + rng.uniform(0.05, 0.6), unit))
    monkeypatch.setattr(dispatch, "_start", start)

    def finish_some():
        now = time.time()
        for item in [item for item in live if item[0] <= now]:
            live.remove(item)
            dispatch._mark_finished(item[1])
            dispatch.bytes.release(item[1].byte_reservation)

    def phone(lane, label, provider):
        return lambda: Unit(lane, lane, object(), False, "phone",
                            f"phone:{label}:{provider}", lambda: None, provider=provider)
    lanes = [
        Lane("wellfound-broad", 5, lambda: _unit("wellfound-broad",
                                                 route_key="listing:wellfound"), 45),
        Lane("wellfound-role", 1, lambda: _unit("wellfound-role",
                                                route_key="listing:wellfound"), 150),
        Lane("linkedin", 4, phone("linkedin", "p1", "linkedin"), 10),
        Lane("linkedin-detail", 5, phone("linkedin-detail", "p2", "linkedin"), 8),
        Lane("naukri", 2, phone("naukri", rng.choice(["p1", "p2"]), "naukri"), 30),
        Lane("indeed", 2, lambda: _unit("indeed", route_key="direct:indeed"), 20),
        Lane("internshala", 2, lambda: _unit("internshala",
                                             route_key="listing:internshala"), 20),
    ]
    for vendor in ("gh", "lv", "as", "wk"):
        lanes.append(Lane(f"ats-{vendor}", 6,
                          lambda v=vendor: _unit(f"ats-{v}", route_key=f"ats:{v}",
                                                 estimated_bytes=4 * 1024 * 1024), 10))
    dispatch._lanes = lanes
    peak = defaultdict(int)
    ends = time.time() + 3.0
    while time.time() < ends:
        finish_some()
        dispatch._dispatch_once()
        for key, value in dispatch._inflight.items():
            peak[key] = max(peak[key], value)
        time.sleep(0.005)

    def times(pred):
        return sorted(at for at, route, key in starts if pred(route, key))

    def min_gap(values):
        return min((b - a for a, b in zip(values, values[1:])), default=float("inf"))
    # Start gaps are token contracts: check them at grant time (what the real contract allowed).
    # In-flight limits are broker state: check them on the recorded starts.

    def grants_for(scope):
        return sorted(at for at, scopes in grants if scope in scopes)
    assert len(times(lambda r, k: k == "listing:wellfound")) <= 1
    assert len(grants_for("listing:wellfound")) <= 1
    assert peak["listing:wellfound"] <= 1
    for label in ("p1", "p2"):
        assert min_gap(grants_for(label)) >= Config.JOBSPY_PROXY_PACE_SECONDS - 1e-6
        assert peak[f"phone:{label}"] <= 1
    for vendor, limit in (("gh", 4), ("as", 4), ("wk", 4), ("lv", 2)):
        assert peak[f"ats:{vendor}"] <= limit
        assert min_gap(grants_for(f"ats:{vendor}")) >= Config.DISPATCH_HOST_START_GAP_S - 1e-6
    everything = times(lambda r, k: True)
    # Global smoothing and the direct rate are token contracts: check them at grant time.  The
    # recorded start time adds the admission bookkeeping, a few ms of noise per start.
    granted = sorted(at for at, scopes in grants if "dispatcher:global-start" in scopes)
    assert min_gap(granted) >= Config.DISPATCH_GLOBAL_START_GAP_S - 1e-6
    direct_grants = sorted(at for at, scopes in grants if "dispatcher:direct" in scopes)
    assert min_gap(direct_grants) >= 1.0 / Config.DISPATCH_DIRECT_REQUESTS_PER_SECOND - 1e-6
    direct = times(lambda r, k: r == "direct")
    assert len(direct) <= 3.0 * Config.DISPATCH_DIRECT_REQUESTS_PER_SECOND + 2
    assert len(everything) >= 20, "multi-start should keep the routes busy"


# ------------------------------------------------------------------ WFQ selector
def _always_ready(name, weight, *, deadline_in=0.0, expire_in=None, gap=10_000):
    def claim():
        now = time.time()
        return Unit(name, name, object(), False, "direct", f"listing:{name}", lambda: None,
                    deadline_at=now + deadline_in,
                    expire_at=(now + expire_in) if expire_in is not None else None)
    return Lane(name, weight, claim, gap)


def _pick_counts(dispatch, picks):
    from collections import Counter
    counts = Counter()
    for _ in range(picks):
        unit = dispatch._next_unit()
        dispatch._note_lane_started(unit)
        counts[unit.lane] += 1
    return counts


def test_a_scan_lane_gets_its_share_while_boards_are_always_overdue(monkeypatch):
    """The original bug: scan units carry a FUTURE expiry and boards a PAST due time, so the
    deadline rule gave every pick to boards and scan lanes lived on their service-gap floor."""
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    dispatch = _dispatcher()
    dispatch._lanes = [_always_ready("ats", 6, deadline_in=-3600),
                       _always_ready("internshala", 2, deadline_in=+7200)]
    counts = _pick_counts(dispatch, 800)
    assert counts["internshala"] == pytest.approx(200, abs=5)          # 2 / (6 + 2)


def test_deadline_kill_switch_restores_the_old_order(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "deadline", raising=False)
    dispatch = _dispatcher()
    dispatch._lanes = [_always_ready("ats", 6, deadline_in=-3600),
                       _always_ready("internshala", 2, deadline_in=+7200)]
    assert _pick_counts(dispatch, 100)["internshala"] == 0


def test_shares_follow_weights_across_many_lanes(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    dispatch = _dispatcher()
    weights = {"ats": 6, "linkedin-detail": 5, "linkedin": 4, "internshala": 2, "unstop": 1}
    dispatch._lanes = [_always_ready(name, weight) for name, weight in weights.items()]
    counts = _pick_counts(dispatch, 1800)
    for name, weight in weights.items():
        assert counts[name] == pytest.approx(1800 * weight / 18, abs=3), name


def test_an_idle_lane_does_not_burst_when_it_returns(monkeypatch):
    """Idle time is not saved up: a returning lane gets its share, not every pick."""
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_IDLE_LANE_BACKOFF_S", 0.0, raising=False)
    dispatch = _dispatcher()
    has_work = {"flag": False}
    busy = _always_ready("ats", 1)
    returning = _always_ready("unstop", 1)
    real_claim = returning.claim
    returning.claim = lambda: real_claim() if has_work["flag"] else None
    dispatch._lanes = [busy, returning]
    _pick_counts(dispatch, 1000)                      # unstop idle for 1,000 picks
    has_work["flag"] = True
    counts = _pick_counts(dispatch, 100)
    assert counts["unstop"] == pytest.approx(50, abs=2)


def test_floor_and_urgent_picks_do_not_move_system_virtual_time(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    dispatch = _dispatcher()
    starved = _always_ready("wellfound-role", 5, gap=0.0)     # always past its floor
    starved.virtual_finish = 1_000.0
    starved.last_served_at = time.time() - 10
    dispatch._lanes = [starved]
    dispatch._vtime = 0.0
    unit = dispatch._next_unit()
    assert unit.lane == "wellfound-role"
    assert dispatch._vtime == 0.0


def test_urgent_override_is_off_by_default(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    assert Config.DISPATCH_URGENT_EXPIRY_S == 0
    dispatch = _dispatcher()
    dispatch._lanes = [_always_ready("ats", 6),
                       _always_ready("internshala", 2, expire_in=60)]
    counts = _pick_counts(dispatch, 80)
    assert counts["internshala"] == pytest.approx(20, abs=2)


def test_urgent_override_wins_at_most_every_other_pick(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_URGENT_EXPIRY_S", 600.0, raising=False)
    dispatch = _dispatcher()
    dispatch._lanes = [_always_ready("ats", 6),
                       _always_ready("internshala", 2, expire_in=60)]
    sequence, reasons = [], []
    for _ in range(40):
        before = _sample("feed_dispatch_picks_total", lane="internshala", reason="urgent")
        unit = dispatch._next_unit()
        dispatch._note_lane_started(unit)
        sequence.append(unit.lane)
        after = _sample("feed_dispatch_picks_total", lane="internshala", reason="urgent")
        reasons.append("urgent" if after > before else "other")
    assert reasons.count("urgent") == 20                      # exactly every other pick
    assert all(not (a == b == "urgent") for a, b in zip(reasons, reasons[1:]))
    assert sequence.count("ats") >= 15                        # boards are not starved


def test_units_without_expiry_are_never_urgent(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_URGENT_EXPIRY_S", 600.0, raising=False)
    dispatch = _dispatcher()
    dispatch._lanes = [_always_ready("ats", 6), _always_ready("ats-detail", 3)]
    before = _sample("feed_dispatch_picks_total", lane="ats", reason="urgent")
    _pick_counts(dispatch, 30)
    assert _sample("feed_dispatch_picks_total", lane="ats", reason="urgent") == before


def test_expired_work_is_not_treated_as_urgent(monkeypatch):
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    monkeypatch.setattr(Config, "DISPATCH_URGENT_EXPIRY_S", 600.0, raising=False)
    dispatch = _dispatcher()
    dispatch._lanes = [_always_ready("ats", 6),
                       _always_ready("internshala", 2, expire_in=-5)]
    counts = _pick_counts(dispatch, 80)
    assert counts["internshala"] == pytest.approx(20, abs=2)


def test_wellfound_broad_and_role_split_their_route_evenly(monkeypatch):
    """At the old 5:1 weights the role lane got ~20/h of the 120/h route while broad had work."""
    from src.dispatch.continuous import ContinuousDispatcher
    monkeypatch.setattr(Config, "DISPATCH_SELECTOR", "wfq", raising=False)
    monkeypatch.setattr(Config, "WELLFOUND_ENABLED", True, raising=False)
    for flag in ("ATS_INGESTER_ENABLED", "WORKDAY_ENABLED", "NICHE_ENABLED", "JOBSPY_ENABLED"):
        monkeypatch.setattr(Config, flag, False, raising=False)
    built = {lane.name: lane.weight for lane in ContinuousDispatcher._build_lanes(_dispatcher())}
    assert built["wellfound-broad"] == built["wellfound-role"]


def test_phone_starts_are_counted_per_phone():
    """Per-phone Naukri volume decides whether a phone is throttled for the day."""
    dispatch = _dispatcher()
    dispatch._lanes = [Lane("naukri", 2, lambda: None, 30)]
    unit = Unit("naukri", "jobspy", object(), False, "phone", "phone:p2:naukri",
                lambda: None, provider="naukri")
    before = _sample("feed_phone_starts_total", kind="naukri", phone="p2")
    dispatch._note_lane_started(unit)
    assert _sample("feed_phone_starts_total", kind="naukri", phone="p2") == before + 1
