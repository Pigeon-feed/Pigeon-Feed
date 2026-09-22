import os
import tempfile
import time
from collections import defaultdict

import pytest
from prometheus_client import REGISTRY

from src.config import Config
from src.dispatch.continuous import ByteBudget, ContinuousDispatcher, Lane, Unit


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


def test_weighted_cost_penalizes_large_slow_units():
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
