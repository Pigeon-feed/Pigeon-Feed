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
