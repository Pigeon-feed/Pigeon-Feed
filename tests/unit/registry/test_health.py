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
