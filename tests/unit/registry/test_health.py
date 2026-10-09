import pytest

import pytest

from src.config import Config
from src.registry import db as rdb
from src.registry import health


@pytest.fixture(autouse=True)
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "health.db"))
    rdb.reset()
    yield
    rdb.reset()


def _obs(identity, outcome="failed", kind="transient"):
    return {"target_id": identity, "outcome": outcome, "failure_kind": kind}


def test_one_bad_target_does_not_open_a_provider():
    state = health.classify_provider_batch("linkedin", [_obs("a", kind="schema")], now=100)
    assert state["state"] == "closed"


def test_two_distinct_schema_failures_open_only_that_provider():
    state = health.classify_provider_batch(
        "linkedin", [_obs("a", kind="schema"), _obs("b", kind="schema")], now=100,
    )
    assert state["state"] == "open" and state["reason_code"] == "schema"
    assert health.get("provider", "indeed") is None


def test_distinct_failures_accumulate_across_real_single_unit_commits():
    first = health.classify_provider_batch(
        "linkedin", [_obs("a", kind="schema")], now=100,
    )
    second = health.classify_provider_batch(
        "linkedin", [_obs("b", kind="schema")], now=101,
    )
    assert first["state"] == "closed"
    assert second["state"] == "open" and second["reason_code"] == "schema"


def test_capacity_deferral_does_not_mutate_provider_health():
    state = health.classify_provider_batch(
        "naukri", [_obs("a", outcome="deferred", kind="capacity")], now=100,
    )
    assert state["state"] == "closed"
    assert health.get("provider", "naukri") is None


def test_half_open_probe_is_claimed_once():
    health.record("provider", "lever", state="open", now=100, cooldown_until=110)
    assert health.claim_half_open("provider", "lever", now=111)
    assert not health.claim_half_open("provider", "lever", now=111)


def test_abandoned_half_open_probe_can_be_reclaimed_after_lease():
    health.record("provider", "lever", state="open", now=100, cooldown_until=110)
    assert health.claim_half_open("provider", "lever", now=111, lease_seconds=10)
    assert not health.claim_half_open("provider", "lever", now=120)
    assert health.claim_half_open("provider", "lever", now=121, lease_seconds=10)


def test_recovery_bundle_is_all_or_nothing():
    health.record("device", "proxy_1", state="open", now=100, cooldown_until=100)
    health.record("phone_route", "proxy_1:linkedin", state="open", now=100,
                  cooldown_until=200)
    assert not health.claim_recovery_bundle([
        ("device", "proxy_1"), ("phone_route", "proxy_1:linkedin")
    ], now=150)
    assert health.get("device", "proxy_1")["state"] == "open"


def test_is_open_reclaims_an_abandoned_half_open_probe():
    health.record("device", "proxy_1", state="open", now=100, cooldown_until=100)
    assert health.claim_half_open("device", "proxy_1", now=101, lease_seconds=10)
    assert health.is_open("device", "proxy_1", now=110)
    assert not health.is_open("device", "proxy_1", now=111)
    assert health.get("device", "proxy_1")["half_open_lease_until"] == 231


def test_persisted_token_bucket_enforces_gap_and_refills():
    allowed, wait = health.claim_rate_token(
        "phone_route", "proxy_1:linkedin", capacity=2, refill_per_second=0.5,
        min_start_gap_seconds=1.6, now=100.0,
    )
    assert allowed and wait == 0
    allowed, wait = health.claim_rate_token(
        "phone_route", "proxy_1:linkedin", capacity=2, refill_per_second=0.5,
        min_start_gap_seconds=1.6, now=100.5,
    )
    assert not allowed and wait == pytest.approx(1.1)
    allowed, wait = health.claim_rate_token(
        "phone_route", "proxy_1:linkedin", capacity=2, refill_per_second=0.5,
        min_start_gap_seconds=1.6, now=101.6,
    )
    assert allowed and wait == 0


def test_open_scope_refuses_rate_token_until_cooldown():
    health.record("device", "proxy_1", state="open", now=100, cooldown_until=200)
    assert health.claim_rate_token(
        "device", "proxy_1", capacity=10, refill_per_second=1, now=150,
    ) == (False, 50.0)


def test_rate_bundle_is_all_or_nothing():
    ok, wait = health.claim_rate_bundle([
        {"scope_type": "direct_host", "scope_id": "ats:gh", "capacity": 1,
         "refill_per_second": 1, "min_start_gap_seconds": 1},
        {"scope_type": "contract", "scope_id": "global", "capacity": 1,
         "refill_per_second": 1, "min_start_gap_seconds": 10},
    ], now=100)
    assert ok and wait == 0
    ok, wait = health.claim_rate_bundle([
        {"scope_type": "direct_host", "scope_id": "ats:lv", "capacity": 1,
         "refill_per_second": 1, "min_start_gap_seconds": 1},
        {"scope_type": "contract", "scope_id": "global", "capacity": 1,
         "refill_per_second": 1, "min_start_gap_seconds": 10},
    ], now=101)
    assert not ok and wait == pytest.approx(9)
    # The host claim was rolled back when the global contract refused the bundle.
    assert health.get("direct_host", "ats:lv") is None


def test_rate_bundle_enforces_strict_rolling_window():
    claim = {"scope_type": "device", "scope_id": "phone-1", "capacity": 10,
             "refill_per_second": 10, "rolling_window_seconds": 60,
             "rolling_max_starts": 2}
    assert health.claim_rate_bundle([claim], now=100)[0]
    assert health.claim_rate_bundle([claim], now=101)[0]
    allowed, wait = health.claim_rate_bundle([claim], now=102)
    assert not allowed and wait == pytest.approx(58)
    assert health.claim_rate_bundle([claim], now=160.01)[0]


def test_dead_boards_do_not_open_the_vendor_breaker():
    """Feed soak 2026-09-27: a burst of removed (404) catalog boards opened the Greenhouse
    breaker for every Greenhouse board, and ATS nearly stopped after 85 minutes."""
    state = None
    for index in range(20):
        state = health.classify_provider_batch(
            "ats:gh", [_obs(f"gh:dead-{index}", kind="absent")], now=100 + index)
    assert state["state"] == "closed"


def test_too_large_boards_do_not_open_the_vendor_breaker():
    state = health.classify_provider_batch(
        "ats:as", [_obs(f"as:big-{i}", outcome="partial", kind="response_too_large")
                   for i in range(5)], now=100)
    assert state["state"] == "closed"


def test_real_transient_failures_still_open_the_breaker_among_dead_boards():
    """Dead boards are ignored, not counted as healthy: real failures still trip it."""
    observations = [_obs(f"gh:dead-{i}", kind="absent") for i in range(10)]
    observations += [_obs(f"gh:live-{i}", kind="transient") for i in range(3)]
    observations += [_obs("gh:ok", outcome="changed", kind="")]
    state = health.classify_provider_batch("ats:gh", observations, now=100)
    assert state["state"] == "open" and state["reason_code"] == "transient"
