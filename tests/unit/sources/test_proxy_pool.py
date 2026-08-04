"""Proxy selection and health.

These are mobile proxies -- real phones -- so the rules are not the usual pool rules:
PROXY_URL_1 is the founder's own device and PROXY_URL_2 belongs to a friend, which is why
selection is strict priority and never round-robin. python-jobspy's own RotatingProxySession
cycles a list, so handing it both would put the second phone on half the traffic.
"""
import pytest

from src.config import Config
from src.sources.proxy_pool import ProxyPool, OK, BLOCKED, ERROR

P1, P2 = "http://u:p@phone1:2197", "http://u:p@phone2:2022"
NOW = 1_800_000_000


@pytest.fixture
def pool():
    return ProxyPool([P1, P2])


class TestPriorityNotRoundRobin:
    def test_the_first_proxy_is_always_preferred(self, pool):
        """Repeated calls must keep returning proxy_1. A round-robin here would silently spend
        the friend's phone on half the traffic."""
        for _ in range(5):
            assert pool.choose(now=NOW) == ("proxy_1", P1)

    def test_falls_through_to_the_second_only_when_the_first_is_benched(self, pool):
        pool.report("proxy_1", BLOCKED, now=NOW)
        assert pool.choose(now=NOW) == ("proxy_2", P2)

    def test_returns_to_the_first_once_its_cooldown_expires(self, pool):
        pool.report("proxy_1", BLOCKED, now=NOW)
        later = NOW + Config.PROXY_BLOCKED_COOLDOWN_S + 1
        assert pool.choose(now=later)[0] == "proxy_1"

    def test_exclude_lets_a_caller_retry_on_the_other_one(self, pool):
        """After a request fails on proxy_1, the retry asks for anything but proxy_1."""
        assert pool.choose(exclude="proxy_1", now=NOW) == ("proxy_2", P2)

    def test_none_when_everything_is_benched(self, pool):
        pool.report("proxy_1", BLOCKED, now=NOW)
        pool.report("proxy_2", BLOCKED, now=NOW)
        assert pool.choose(now=NOW) == (None, None)
        assert pool.all_benched(now=NOW) is True

    def test_an_empty_pool_is_not_benched(self):
        """No proxies configured is a different state from all proxies down -- the caller
        should run the no-proxy boards, not report an outage."""
        empty = ProxyPool([])
        assert empty.configured is False
        assert empty.all_benched(now=NOW) is False
        assert empty.choose(now=NOW) == (None, None)


class TestHealth:
    def test_a_block_benches_immediately(self, pool):
        """A 429 or recaptcha means the IP itself was flagged. Spending the remaining retries on
        it only deepens the block, so it does not get the usual failure budget."""
        pool.report("proxy_1", BLOCKED, now=NOW)
        assert pool.choose(now=NOW)[0] == "proxy_2"

    def test_a_transient_error_gets_a_budget_first(self, pool):
        """A dropped connection is usually the phone losing signal, not a ban."""
        for _ in range(Config.PROXY_MAX_FAILURES - 1):
            pool.report("proxy_1", ERROR, now=NOW)
        assert pool.choose(now=NOW)[0] == "proxy_1", "still trusted below the threshold"
        pool.report("proxy_1", ERROR, now=NOW)
        assert pool.choose(now=NOW)[0] == "proxy_2", "benched once the budget is spent"

    def test_a_block_rests_longer_than_an_error(self, pool):
        assert Config.PROXY_BLOCKED_COOLDOWN_S > Config.PROXY_ERROR_COOLDOWN_S

    def test_success_clears_the_failure_count(self, pool):
        pool.report("proxy_1", ERROR, now=NOW)
        pool.report("proxy_1", ERROR, now=NOW)
        pool.report("proxy_1", OK, now=NOW)
        pool.report("proxy_1", ERROR, now=NOW)
        assert pool.choose(now=NOW)[0] == "proxy_1", "the streak restarted"

    def test_reporting_an_unknown_proxy_is_harmless(self, pool):
        pool.report("proxy_9", BLOCKED, now=NOW)      # must not raise
        assert pool.choose(now=NOW)[0] == "proxy_1"


class TestObservability:
    def test_stats_never_leak_the_url(self, pool):
        """The URLs carry credentials, so nothing that reaches a log or an alert may hold one."""
        blob = repr(pool.stats(now=NOW))
        assert P1 not in blob and P2 not in blob and "u:p@" not in blob

    def test_stats_report_health_and_counts(self, pool):
        pool.report("proxy_1", BLOCKED, now=NOW)
        s = {x["proxy"]: x for x in pool.stats(now=NOW)}
        assert s["proxy_1"]["healthy"] is False and s["proxy_1"]["blocks"] == 1
        assert s["proxy_2"]["healthy"] is True

    def test_labels_are_stable_and_ordered(self, pool):
        assert [x["proxy"] for x in pool.stats(now=NOW)] == ["proxy_1", "proxy_2"]


class TestSerialAccess:
    def test_pace_spaces_requests_through_one_phone(self, pool, monkeypatch):
        """A mobile proxy is a single IP: back-to-back requests look like a burst from one
        phone, which is what gets an IP flagged."""
        slept = []
        monkeypatch.setattr("src.sources.proxy_pool.time.sleep", lambda s: slept.append(s))
        monkeypatch.setattr(Config, "JOBSPY_PROXY_PACE_SECONDS", 2.0, raising=False)
        pool.pace("proxy_1", now=NOW)
        pool.pace("proxy_1", now=NOW)
        assert slept and slept[-1] == pytest.approx(2.0, abs=0.01)

    def test_two_different_proxies_do_not_wait_on_each_other(self, pool, monkeypatch):
        slept = []
        monkeypatch.setattr("src.sources.proxy_pool.time.sleep", lambda s: slept.append(s))
        monkeypatch.setattr(Config, "JOBSPY_PROXY_PACE_SECONDS", 2.0, raising=False)
        pool.pace("proxy_1", now=NOW)
        pool.pace("proxy_2", now=NOW)
        assert not slept, "separate phones are separate IPs"

    def test_pacing_can_be_switched_off(self, pool, monkeypatch):
        monkeypatch.setattr(Config, "JOBSPY_PROXY_PACE_SECONDS", 0, raising=False)
        assert pool.pace("proxy_1", now=NOW) == 0.0
