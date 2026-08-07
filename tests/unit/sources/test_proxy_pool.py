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


class TestThrottleFindsTheCeiling:
    """The coverage matrix is fixed by the product requirement, so this is the only thing that
    adapts to capacity. It exists to ANSWER "how much can the phones take?" rather than to
    encode a guess about it -- pre-shrinking the matrix, which is what it replaced, guaranteed
    that number could never be learned."""

    def _t(self, start=1.0, floor=0.15):
        from src.sources.proxy_pool import Throttle
        return Throttle(start=start, floor=floor)

    def test_a_block_halves_the_budget(self):
        t = self._t()
        assert t.budget(8) == 8
        t.note_block()
        assert t.budget(8) == 4

    def test_repeated_blocks_keep_backing_off(self):
        t = self._t()
        for _ in range(3):
            t.note_block()
        assert t.budget(8) == 1

    def test_it_never_reaches_zero(self):
        """Dropping to nothing would stop the proxied boards permanently, and they are the
        highest-value ones."""
        t = self._t()
        for _ in range(20):
            t.note_block()
        assert t.budget(8) >= 1

    def test_clean_ticks_ramp_it_back_up(self, monkeypatch):
        monkeypatch.setattr(Config, "PROXY_THROTTLE_RAMP_TICKS", 2, raising=False)
        t = self._t(start=0.5)
        before = t.factor
        for _ in range(2):
            t.note_clean_tick(did_work=True)
        assert t.factor > before

    def test_one_clean_tick_does_not_undo_a_backoff(self, monkeypatch):
        """Additive up, multiplicative down: overshooting flags a personal phone's IP for an
        hour, undershooting only means a slower sweep."""
        monkeypatch.setattr(Config, "PROXY_THROTTLE_RAMP_TICKS", 5, raising=False)
        t = self._t(start=1.0)
        t.note_block()
        after_block = t.factor
        t.note_clean_tick(did_work=True)
        assert t.factor == after_block

    def test_a_tick_that_used_no_proxy_is_not_evidence(self):
        """An Indeed-only tick says nothing about what the phones tolerate."""
        t = self._t(start=0.5)
        for _ in range(10):
            t.note_clean_tick(did_work=False)
        assert t.factor == 0.5

    def test_it_never_exceeds_the_configured_ceiling(self, monkeypatch):
        monkeypatch.setattr(Config, "PROXY_THROTTLE_RAMP_TICKS", 1, raising=False)
        t = self._t(start=0.9)
        for _ in range(20):
            t.note_clean_tick(did_work=True)
        assert t.budget(8) == 8, "1.0 is the cap; the ceiling is the configured budget"

    def test_a_bad_link_backs_it_off_even_with_no_block(self):
        """The measurement that forced this. Across ~60 LinkedIn calls through one mobile proxy
        at concurrency 1 to 6, the board issued ZERO blocks -- while the link itself went from 1
        failure in 20 to 12 in 12 within half an hour. A throttle that only watched for blocks
        would have held full rate straight through a total outage."""
        t = self._t(start=1.0)
        t.note_tick(blocked=False, attempts=12, errors=12)
        assert t.factor == 0.5

    def test_normal_noise_does_not_back_it_off(self):
        """A healthy phone still loses about one call in twenty. Treating that as trouble would
        ratchet the rate down to the floor and never recover."""
        t = self._t(start=1.0)
        t.note_tick(blocked=False, attempts=20, errors=1)
        assert t.factor == 1.0

    def test_a_block_still_backs_it_off(self):
        """Blocks are not the failure mode today, but if LinkedIn ever starts refusing us that
        must not need a code change to notice."""
        t = self._t(start=1.0)
        t.note_tick(blocked=True, attempts=4, errors=0)
        assert t.factor == 0.5

    def test_a_tick_with_no_proxied_work_is_not_evidence(self):
        t = self._t(start=0.5)
        t.note_tick(blocked=False, attempts=0, errors=0)
        assert t.factor == 0.5

    def test_concurrency_narrows_with_the_factor(self):
        """One factor drives budget and parallelism together, so a degrading link goes serial by
        itself. Measured: concurrency 3 on a bad link took a 42% failure rate to 100%."""
        t = self._t(start=1.0)
        assert t.concurrency(4) == 4
        t.note_tick(blocked=False, attempts=10, errors=10)
        assert t.concurrency(4) == 2

    def test_concurrency_never_reaches_zero(self):
        t = self._t(start=1.0)
        for _ in range(20):
            t.note_block()
        assert t.concurrency(4) >= 1

    def test_it_records_the_best_rate_it_sustained(self, monkeypatch):
        """This is the number the whole mechanism exists to produce."""
        monkeypatch.setattr(Config, "PROXY_THROTTLE_RAMP_TICKS", 1, raising=False)
        t = self._t(start=0.5)
        for _ in range(3):
            t.note_clean_tick(did_work=True)
        peak = t.stats()["best_seen"]
        t.note_block()
        assert t.stats()["best_seen"] == peak, "a later block does not erase what worked"
        assert peak > 0.5


class TestAPathologicallySlowPreferredProxy:
    """Priority order (proxy 1 before 2) is a SOCIAL constraint -- proxy 1 is the founder's own
    phone, proxy 2 a friend's. It is right almost always, but it cannot be absolute.

    Measured live 2026-08-07: proxy_1 1.3s, proxy_2 11.9s -- a 9x spread. With that reversed,
    strict priority spends the whole sweep on the 11.9s link while the 1.3s one idles. This
    source is bound by the tick's wall clock, so that is a 6.5h sweep against 1.2h: 5.3x worse,
    and the difference between meeting the freshness target and missing it outright.
    """

    def _pool(self, monkeypatch, ratio=3.0, min_n=5):
        from src.sources.proxy_pool import ProxyPool
        monkeypatch.setattr(Config, "PROXY_PREFER_FASTER_RATIO", ratio, raising=False)
        monkeypatch.setattr(Config, "PROXY_LATENCY_MIN_SAMPLES", min_n, raising=False)
        return ProxyPool(["http://a@1", "http://b@2"])

    def _load(self, pool, label, ms, n=6):
        for _ in range(n):
            pool.report(label, "ok", latency_ms=ms)

    def test_priority_still_wins_when_both_are_comparable(self, monkeypatch):
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 1300)
        self._load(pool, "proxy_2", 1500)
        assert pool.choose()[0] == "proxy_1"

    def test_priority_survives_a_merely_slower_preferred_phone(self, monkeypatch):
        """2x slower is not pathological -- the friend's phone stays a fallback."""
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 2600)
        self._load(pool, "proxy_2", 1300)
        assert pool.choose()[0] == "proxy_1"

    def test_a_9x_gap_switches_to_the_faster_phone(self, monkeypatch):
        """The measured real-world spread, reversed."""
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 11900)
        self._load(pool, "proxy_2", 1300)
        assert pool.choose()[0] == "proxy_2"

    def test_one_unlucky_request_never_switches(self, monkeypatch):
        """A mobile link spikes routinely. Below the sample floor the ordering must not move."""
        pool = self._pool(monkeypatch, min_n=5)
        pool.report("proxy_1", "ok", latency_ms=20000)
        self._load(pool, "proxy_2", 1300)
        assert pool.choose()[0] == "proxy_1"

    def test_a_failed_request_does_not_count_as_slow(self, monkeypatch):
        """A failure's duration is a timeout and says nothing about the link's speed. Counting
        it would make a benched phone look permanently slow and never recover its priority."""
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 1300)
        for _ in range(6):
            pool.report("proxy_1", "error", latency_ms=21000)
        self._load(pool, "proxy_2", 1300)
        st = {p["proxy"]: p for p in pool.stats()}
        assert st["proxy_1"]["latency_ms"] == 1300

    def test_health_still_outranks_speed(self, monkeypatch):
        """A benched proxy is never chosen however fast it looks."""
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 1300)
        self._load(pool, "proxy_2", 11900)
        for _ in range(5):
            pool.report("proxy_1", "blocked")
        assert pool.choose()[0] == "proxy_2"

    def test_exclude_still_works(self, monkeypatch):
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 1300)
        self._load(pool, "proxy_2", 1400)
        assert pool.choose(exclude="proxy_1")[0] == "proxy_2"

    def test_latency_is_reported_in_stats(self, monkeypatch):
        pool = self._pool(monkeypatch)
        self._load(pool, "proxy_1", 1300)
        st = {p["proxy"]: p for p in pool.stats()}
        assert st["proxy_1"]["latency_ms"] == 1300
        assert st["proxy_2"]["latency_ms"] is None


class TestSpreadingLoadAcrossPhones:
    """The pace is PER PHONE, so two targets through ONE phone queue behind the same interval
    and concurrency buys nothing. Two phones are two independent 38 req/min budgets -- 76
    combined, which halves the LinkedIn sweep from 2.7h to 1.35h.

    OFF by default on purpose: PROXY_URL_2 is a friend's phone, so this is a decision about
    whose device carries the traffic, not a tuning knob.
    """

    def _pool(self, monkeypatch, spread):
        from src.sources.proxy_pool import ProxyPool
        monkeypatch.setattr(Config, "PROXY_SPREAD_LOAD", spread, raising=False)
        return ProxyPool(["http://a@1", "http://b@2"])

    def test_off_by_default_keeps_the_friends_phone_as_a_fallback(self, monkeypatch):
        pool = self._pool(monkeypatch, False)
        assert [pool.choose()[0] for _ in range(5)] == ["proxy_1"] * 5

    def test_on_it_alternates_by_least_recently_used(self, monkeypatch):
        pool = self._pool(monkeypatch, True)
        picks = []
        for _ in range(4):
            label, _url = pool.choose()
            picks.append(label)
            pool.pace(label)          # what a real caller does; advances that phone's clock
        assert set(picks) == {"proxy_1", "proxy_2"}, picks
        assert picks.count("proxy_2") >= 1

    def test_it_never_picks_a_benched_phone(self, monkeypatch):
        pool = self._pool(monkeypatch, True)
        for _ in range(5):
            pool.report("proxy_2", "blocked")
        assert [pool.choose()[0] for _ in range(3)] == ["proxy_1"] * 3

    def test_a_single_phone_is_unaffected(self, monkeypatch):
        from src.sources.proxy_pool import ProxyPool
        monkeypatch.setattr(Config, "PROXY_SPREAD_LOAD", True, raising=False)
        pool = ProxyPool(["http://only@1"])
        assert pool.choose()[0] == "proxy_1"
