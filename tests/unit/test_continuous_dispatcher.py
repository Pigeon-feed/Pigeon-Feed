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


def test_one_linkedin_refusal_opens_route_before_the_next_queued_item(monkeypatch):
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
