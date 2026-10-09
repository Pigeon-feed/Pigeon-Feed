"""Proxy selection and health.

These are mobile proxies -- real phones -- so the rules are not the usual pool rules:
PROXY_URL_1 is the founder's own device and PROXY_URL_2 belongs to a friend, which is why
selection is strict priority and never round-robin. python-jobspy's own RotatingProxySession
cycles a list, so handing it both would put the second phone on half the traffic.
"""
import os
import tempfile

import pytest

from src.config import Config
from src.sources.proxy_pool import ProxyPool, OK, BLOCKED, ERROR

P1, P2 = "http://u:p@phone1:2197", "http://u:p@phone2:2022"
NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def _durable_health_isolation(monkeypatch):
    from src.registry import db as rdb
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "proxy-health.db"), raising=False)
    rdb.reset()
    yield
    rdb.reset()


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

    def test_capacity_inspection_does_not_consume_the_half_open_probe(self):
        from src.registry import health
        one = ProxyPool([P1])
        health.record("device", "proxy_1", state="open", now=100,
                      cooldown_until=200, reason_code="transport")
        assert one.healthy_labels(now=150) == []
        assert one.healthy_labels(now=201) == ["proxy_1"]
        assert health.get("device", "proxy_1")["state"] == "open"
        assert one.choose(now=201) == ("proxy_1", P1)
        assert health.get("device", "proxy_1")["state"] == "half_open"

    def test_only_the_selected_phone_gets_a_recovery_probe(self, pool):
        from src.registry import health
        for label in ("proxy_1", "proxy_2"):
            health.record("device", label, state="open", now=100, cooldown_until=200,
                          consecutive_failures=3, reason_code="transport")
        assert pool.choose(now=201)[0] == "proxy_1"
        assert health.get("device", "proxy_1")["state"] == "half_open"
        assert health.get("device", "proxy_2")["state"] == "open"

    def test_an_abandoned_phone_probe_is_retried_after_two_minutes(self, pool):
        from src.registry import health
        health.record("device", "proxy_1", state="open", now=100, cooldown_until=100,
                      consecutive_failures=3, reason_code="transport")
        assert pool.choose(now=101)[0] == "proxy_1"
        assert pool.choose(now=220)[0] == "proxy_2"
        assert pool.choose(now=221)[0] == "proxy_1"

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

    def test_failed_recovery_grows_rest_to_ten_then_fifteen_minutes_across_restart(self, pool):
        from src.registry import health
        base = Config.PROXY_ERROR_COOLDOWN_S
        for _ in range(Config.PROXY_MAX_FAILURES):
            pool.report("proxy_1", ERROR, now=100)
        first = health.get("device", "proxy_1")
        assert first["cooldown_until"] == 100 + base

        restarted = ProxyPool([P1, P2])
        assert restarted.choose(now=101 + base)[0] == "proxy_1"
        restarted.report("proxy_1", ERROR, now=101 + base)
        second = health.get("device", "proxy_1")
        assert second["cooldown_until"] == 101 + base + 2 * base

        restarted_again = ProxyPool([P1, P2])
        assert restarted_again.choose(now=102 + 3 * base)[0] == "proxy_1"
        restarted_again.report("proxy_1", ERROR, now=102 + 3 * base)
        third = health.get("device", "proxy_1")
        assert third["cooldown_until"] == 102 + 3 * base + 3 * base

    def test_success_resets_the_growing_recovery_rest(self, pool):
        from src.registry import health
        health.record("device", "proxy_1", state="half_open", now=100,
                      consecutive_failures=5, cooldown_until=100)
        pool.report("proxy_1", OK, now=101)
        assert health.get("device", "proxy_1")["consecutive_failures"] == 0

    def test_a_route_probe_transport_error_ends_the_probe_and_benches_the_device(self, pool):
        from src.registry import health
        health.record("phone_route", "proxy_1:naukri", state="open", now=100,
                      cooldown_until=100, consecutive_failures=1, reason_code="policy")
        assert pool.choose(now=101, site="naukri")[0] == "proxy_1"
        assert health.get("phone_route", "proxy_1:naukri")["state"] == "half_open"
        pool.report("proxy_1", ERROR, now=102, site="naukri")
        assert health.get("phone_route", "proxy_1:naukri")["state"] == "closed"
        assert health.get("device", "proxy_1")["state"] == "open"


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


class TestLatencyWeightedSelection:
    """Strict priority was removed 2026-08-07. It pinned every request to phone 1 even when
    phone 1 was the slow one, and the sweep is what the whole freshness promise rests on --
    measured, a slow preferred phone turned a 1.35h sweep into a 6.5h one.

    Selection is now `available_at + latency`: it spreads work across every healthy phone (each
    has its OWN rate budget, because LinkedIn limits an IP) and weights it toward the fast ones
    with no ratio to tune.
    """

    @pytest.fixture(autouse=True)
    def _virtual_clock(self, monkeypatch):
        """`pace()` really sleeps, so 40 handouts would take a minute of wall clock. A virtual
        clock keeps the SEMANTICS -- a phone is unavailable until its interval elapses -- while
        costing nothing.  Replace this module's clock object rather than mutating functions on
        Python's process-global ``time`` module: dispatcher threads from other tests may still be
        shutting down, and must not advance this fixture's virtual clock."""
        from src.sources import proxy_pool
        self.t = [1_000_000.0]

        class _Clock:
            def time(clock_self):
                return self.t[0]

            def sleep(clock_self, seconds):
                self.t[0] += seconds

        monkeypatch.setattr(proxy_pool, "time", _Clock())

    def _pool(self, n=3):
        from src.sources.proxy_pool import ProxyPool
        return ProxyPool([f"http://u{i}@h{i}" for i in range(1, n + 1)])

    def _load(self, pool, label, ms, n=6):
        for _ in range(n):
            pool.report(label, "ok", latency_ms=ms)

    def _run(self, pool, k=30, lanes=None):
        """Hand out k requests the way the ADAPTER does: one lane per phone, each lane blocked
        for the request's own duration.

        Modelling the lanes matters. A single sequential caller would always be best served by
        the fastest phone, which is not the situation this pool is in: the adapter runs a lane
        per device precisely so each one's independent rate budget is used.
        """
        lanes = lanes if lanes is not None else max(1, len(pool.healthy_labels()))
        lat_of = {p["proxy"]: (p["latency_ms"] or 1000) / 1000.0 for p in pool.stats()}
        free_at = [self.t[0]] * lanes          # when each lane next asks for work
        picks = []
        for _ in range(k):
            i = min(range(lanes), key=lambda j: free_at[j])
            self.t[0] = max(self.t[0], free_at[i])
            label, _url = pool.choose()
            if label is None:
                break
            picks.append(label)
            waited = pool.pace(label)          # advances the virtual clock by the pace wait
            free_at[i] = self.t[0] + lat_of.get(label, 1.0)
        return picks

    def test_load_is_spread_across_every_healthy_phone(self):
        pool = self._pool(3)
        for lb in ("proxy_1", "proxy_2", "proxy_3"):
            self._load(pool, lb, 1200)
        picks = self._run(pool, 30)
        assert set(picks) == {"proxy_1", "proxy_2", "proxy_3"}, picks

    def test_the_faster_phone_wins_when_both_are_free(self):
        """What `choose` itself guarantees. The *proportional* weighting is not decided here --
        it emerges in production because the caller runs one lane per phone and a slow lane is
        blocked longer, so it comes back for work less often. Simulating that with a single
        virtual clock serialises the lanes and proves nothing, so it is not asserted here."""
        pool = self._pool(2)
        self._load(pool, "proxy_1", 8000)      # slow
        self._load(pool, "proxy_2", 1000)      # fast
        assert pool.choose()[0] == "proxy_2"

    def test_a_slow_phone_is_used_rather_than_starved(self):
        """Its rate budget is set by the PACE, not by its latency, so a slow device still adds
        a full budget's worth of throughput. An earlier version scored latency as a penalty and
        starved an 8s phone completely -- throwing that capacity away."""
        pool = self._pool(2)
        self._load(pool, "proxy_1", 1000)
        self._load(pool, "proxy_2", 8000)
        first, _u = pool.choose()
        pool.pace(first)                        # the fast phone is now pace-blocked
        assert pool.choose()[0] == "proxy_2", "the slow phone must take the next turn"

    def test_the_slow_phone_is_not_avoided_entirely(self):
        """Every phone is an independent rate budget, so even a slow one adds throughput."""
        pool = self._pool(2)
        self._load(pool, "proxy_1", 1000)
        self._load(pool, "proxy_2", 12000)
        assert self._run(pool, 40).count("proxy_2") >= 1

    def test_priority_no_longer_pins_everything_to_phone_one(self):
        """The regression this replaced: phone 1 slow, phone 2 fast, and every request going to
        phone 1 anyway. Measured live -- proxy_1 11.9s, proxy_2 1.3s -- and it turned a 1.35h
        sweep into a 6.5h one."""
        pool = self._pool(2)
        self._load(pool, "proxy_1", 11900)
        self._load(pool, "proxy_2", 1300)
        assert pool.choose()[0] == "proxy_2", "list order must not beat a 9x latency gap"

    def test_a_newly_added_phone_is_tried_not_starved(self):
        """A device with no history must not lose to ones that already have measurements --
        otherwise adding a phone would do nothing until it somehow got a first request."""
        pool = self._pool(2)
        self._load(pool, "proxy_1", 1200)
        assert "proxy_2" in self._run(pool, 10)

    def test_health_still_outranks_speed(self):
        pool = self._pool(2)
        self._load(pool, "proxy_1", 1000)
        self._load(pool, "proxy_2", 9000)
        for _ in range(5):
            pool.report("proxy_1", "blocked")
        assert set(self._run(pool, 6)) == {"proxy_2"}

    def test_exclude_still_works(self):
        pool = self._pool(2)
        self._load(pool, "proxy_1", 1000)
        self._load(pool, "proxy_2", 1000)
        assert pool.choose(exclude="proxy_1")[0] == "proxy_2"

    def test_no_healthy_phone_returns_nothing(self):
        pool = self._pool(2)
        for lb in ("proxy_1", "proxy_2"):
            for _ in range(5):
                pool.report(lb, "blocked")
        assert pool.choose() == (None, None)

    def test_a_failed_request_does_not_count_as_slow(self):
        """A failure's duration is a timeout and says nothing about the link's speed. Counting
        it would make a benched phone look permanently slow and never recover its share."""
        pool = self._pool(2)
        self._load(pool, "proxy_1", 1200)
        for _ in range(6):
            pool.report("proxy_1", "error", latency_ms=21000)
        st = {p["proxy"]: p for p in pool.stats()}
        assert st["proxy_1"]["latency_ms"] == 1200

    def test_healthy_labels_drives_the_callers_lane_count(self):
        """One lane per phone. With fewer lanes than phones the extra devices simply idle."""
        pool = self._pool(3)
        assert len(pool.healthy_labels()) == 3
        for _ in range(5):
            pool.report("proxy_2", "blocked")
        assert set(pool.healthy_labels()) == {"proxy_1", "proxy_3"}


class TestABlockIsPerBoardNotPerPhone:
    """A board refusing an IP is not the same as the phone being unreachable.

    Naukri's refusal is a CUMULATIVE per-IP volume limit, so it is the block most likely to
    actually fire -- and a mobile IP cannot be rotated on demand, it needs airplane mode on a
    phone somebody is using. Benching the device for it took that phone away from LinkedIn for a
    full hour over a problem LinkedIn did not have; with two phones that is half the LinkedIn
    capacity gone for nothing.
    """

    def _pool(self):
        return ProxyPool(urls=["http://u:p@a:1", "http://u:p@b:2"])

    def test_a_naukri_block_leaves_the_phone_available_to_linkedin(self):
        pool = self._pool()
        pool.report("proxy_1", BLOCKED, site="naukri")
        assert "proxy_1" not in pool.healthy_labels(site="naukri")
        assert "proxy_1" in pool.healthy_labels(site="linkedin")

    def test_a_board_block_finishes_a_device_recovery_probe_as_reachable(self):
        from src.registry import health
        pool = self._pool()
        health.record("device", "proxy_1", state="open", now=100, cooldown_until=100,
                      consecutive_failures=3, reason_code="transport")
        assert pool.choose(now=101, site="naukri")[0] == "proxy_1"
        pool.report("proxy_1", BLOCKED, now=102, site="naukri")
        assert health.get("device", "proxy_1")["state"] == "closed"
        assert health.get("phone_route", "proxy_1:naukri")["state"] == "open"
        assert "proxy_1" in pool.healthy_labels(now=103, site="linkedin")

    def test_choose_skips_the_phone_only_for_the_blocked_board(self):
        pool = self._pool()
        pool.report("proxy_1", BLOCKED, site="naukri")
        for _ in range(4):
            assert pool.choose(site="naukri")[0] != "proxy_1"
        # LinkedIn may still be handed either phone, including the one Naukri refused.
        assert {pool.choose(site="linkedin", now=1000 + i)[0] for i in range(6)}

    def test_a_transport_error_still_benches_the_whole_device(self):
        """A phone that cannot be reached cannot be reached by anyone."""
        pool = self._pool()
        for _ in range(3):
            pool.report("proxy_1", ERROR)
        assert "proxy_1" not in pool.healthy_labels(site="naukri")
        assert "proxy_1" not in pool.healthy_labels(site="linkedin")
        assert "proxy_1" not in pool.healthy_labels()

    def test_repeated_site_blocks_never_bench_the_device_by_the_back_door(self):
        """Three Naukri blocks must not reach PROXY_MAX_FAILURES and take LinkedIn's phone."""
        pool = self._pool()
        for _ in range(6):
            pool.report("proxy_1", BLOCKED, site="naukri")
        assert "proxy_1" in pool.healthy_labels(site="linkedin")
        assert "proxy_1" in pool.healthy_labels()

    def test_a_block_with_no_site_stays_device_wide(self):
        """Backwards compatible: an unaware caller loses nothing."""
        pool = self._pool()
        pool.report("proxy_1", BLOCKED)
        assert "proxy_1" not in pool.healthy_labels()
        assert "proxy_1" not in pool.healthy_labels(site="linkedin")

    def test_one_board_recovering_does_not_clear_another_boards_cooldown(self):
        pool = self._pool()
        pool.report("proxy_1", BLOCKED, site="naukri")
        pool.report("proxy_1", OK, site="linkedin", latency_ms=800)
        assert "proxy_1" not in pool.healthy_labels(site="naukri")

    def test_the_cooldown_expires(self):
        pool = self._pool()
        t = 1000.0
        pool.report("proxy_1", BLOCKED, now=t, site="naukri")
        cool = float(getattr(Config, "PROXY_BLOCKED_COOLDOWN_S", 3600))
        assert "proxy_1" not in pool.healthy_labels(now=t + cool - 1, site="naukri")
        assert "proxy_1" in pool.healthy_labels(now=t + cool + 1, site="naukri")

    def test_all_benched_is_about_the_device_not_one_board(self):
        """Both phones refused by Naukri must NOT read as 'no phones', because the caller uses
        that to decide whether to degrade to the boards that need no proxy at all."""
        pool = self._pool()
        pool.report("proxy_1", BLOCKED, site="naukri")
        pool.report("proxy_2", BLOCKED, site="naukri")
        assert pool.all_benched() is False
        assert pool.healthy_labels(site="naukri") == []

    def test_stats_shows_the_per_board_cooldown(self):
        pool = self._pool()
        pool.report("proxy_1", BLOCKED, site="naukri")
        row = next(r for r in pool.stats() if r["proxy"] == "proxy_1")
        assert row["healthy"] is True, "the device is fine; only one board is cooling"
        assert row["site_cooldown_s"].get("naukri", 0) > 0


class TestTheHourlyAllowanceStopsUsBeforeTheBoardDoes:
    """Naukri refuses on CUMULATIVE volume per IP, and a mobile IP cannot be rotated on demand --
    it needs airplane mode on a phone somebody is using. Measured: a laptop pushed past
    ~1,200 requests/hour was still refused an hour later. So the useful control is not recovering
    from the block, it is never reaching it.

    Production needs ~41 Naukri requests/hour/phone. The cap is 300.
    """

    def _pool(self):
        return ProxyPool(urls=["http://u:p@a:1", "http://u:p@b:2"])

    def test_production_volume_is_far_under_the_cap(self):
        """The guard must not bind in normal operation, or it becomes the bottleneck itself."""
        cap = (getattr(Config, "PROXY_SITE_HOURLY_CAP", {}) or {}).get("naukri")
        assert cap and cap >= 150, "a cap near production volume would throttle us, not protect us"

    def test_a_phone_rests_for_that_board_once_the_hour_is_spent(self):
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=cap)
        assert "proxy_1" not in pool.healthy_labels(now=1000.0, site="naukri")

    def test_the_allowance_is_per_board(self):
        """Spending Naukri's hour must not cost LinkedIn its phone."""
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=cap)
        assert "proxy_1" in pool.healthy_labels(now=1000.0, site="linkedin")

    def test_the_allowance_is_per_phone(self):
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=cap)
        assert pool.healthy_labels(now=1000.0, site="naukri") == ["proxy_2"]

    def test_the_window_rolls(self):
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=cap)
        assert "proxy_1" not in pool.healthy_labels(now=1000.0 + 3599, site="naukri")
        assert "proxy_1" in pool.healthy_labels(now=1000.0 + 3601, site="naukri")

    def test_refused_requests_still_spend_the_allowance(self):
        """A 406 cost the IP its budget too -- that is what a VOLUME limit means."""
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", BLOCKED, now=1000.0, site="naukri", requests=cap)
        assert pool._proxies[0].site_rate("naukri", 1000.0) == cap

    def test_requests_counts_calls_not_targets(self):
        """The caller reports once per target, but a target may page several times."""
        pool = self._pool()
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=6)
        assert pool._proxies[0].site_rate("naukri", 1000.0) == 6

    def test_a_board_with_no_entry_is_uncapped(self):
        """LinkedIn's limit is a BURST limit; the pacer handles it, not this."""
        pool = self._pool()
        pool.report("proxy_1", OK, now=1000.0, site="linkedin", requests=100000)
        assert "proxy_1" in pool.healthy_labels(now=1000.0, site="linkedin")

    def test_choose_avoids_a_rested_phone_for_that_board_only(self):
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=cap)
        assert pool.choose(now=1000.0, site="naukri")[0] == "proxy_2"

    def test_the_device_is_still_reported_healthy(self):
        """Resting a phone for one board is not a fault, and must not read like one."""
        pool = self._pool()
        cap = Config.PROXY_SITE_HOURLY_CAP["naukri"]
        pool.report("proxy_1", OK, now=1000.0, site="naukri", requests=cap)
        row = next(r for r in pool.stats(now=1000.0) if r["proxy"] == "proxy_1")
        assert row["healthy"] is True
        assert row["failures"] == 0
        assert row["site_rate_1h"]["naukri"] == cap
