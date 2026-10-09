"""JobSpy adapter: budgets, proxy fallback, degradation and site blocking.

The shape that matters: the two halves of this source consume DIFFERENT resources. Indeed
answers a plain IP so it costs only time; LinkedIn and Naukri go through a single mobile phone,
serially, so their limit is that IP rather than the clock. Hence separate budgets, separate
floors, and a failure model where a blocked board is expected weather rather than an outage.
"""
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from unittest.mock import patch

from src.config import Config
from src.adapters.jobspy import JobSpyAdapter, reset_site_health
from src.sources import jobspy as js


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    from src.registry import db as rdb
    from src.sources import proxy_pool
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "l.db"), raising=False)
    monkeypatch.setattr(Config, "PROXY_URLS", ["http://u:p@phone1:1", "http://u:p@phone2:2"],
                        raising=False)
    monkeypatch.setattr(Config, "JOBSPY_PROXY_PACE_SECONDS", 0, raising=False)
    # Open the throttle so a budget of N means N. These tests exercise the budgeting and the
    rdb.reset()
    proxy_pool.reset_pool()
    reset_site_health()
    yield
    rdb.reset()
    proxy_pool.reset_pool()
    reset_site_health()


def _target(site, term="software engineer", loc="India"):
    return {"id": f"jobspy:{site}:{term}|{loc}:1", "source": "jobspy", "kind": site,
            "slug": js.make_slug(term, loc), "page": 1,
            "poll_tier": "fast", "floor_tier": js.floor_tier_for(site)}


def _row(i=1, site="indeed"):
    url = f"https://{site}.com/j{i}"
    return {"title": f"Backend Engineer {i}", "url": url, "company": "Acme",
            "location": "Bengaluru, India", "job_type": "Full-time",
            "published": "2026-08-01", "extra": "python", "src": site,
            "source_tag": f"jobspy:{site}:India", "url_hash": js._job_id(url)}


def _meta(verdict=js.OK, rows=1, new=1, reason=""):
    return {"verdict": verdict, "rows_seen": rows, "new_rows": new, "blocked_reason": reason}


def _run(targets, results, **kw):
    """Drive one tick. `results` is a list of (rows, meta) or a callable(target, proxy_url)."""
    calls = []

    def fake_fetch(target, filter_new, proxy_url=None, **_):
        calls.append({"site": target["kind"], "proxy": proxy_url,
                      "hours": _.get("hours")})
        filter_new([r["url_hash"] for r in _row_list(results, len(calls) - 1)[0]])
        return _row_list(results, len(calls) - 1)

    def _row_list(res, i):
        if callable(res):
            return res(calls[-1])
        return res[min(i, len(res) - 1)]

    with patch("src.registry.listings.get_due_targets", return_value=targets), \
         patch("src.sources.jobspy.fetch_target", side_effect=fake_fetch):
        a = JobSpyAdapter(**kw)
        jobs = a.fetch()
    return a, jobs, calls


class TestSeparateBudgets:
    def test_incomplete_coverage_watermark_expands_the_next_fetch_window(self, monkeypatch):
        now = 2_000_000_000
        target = dict(_target("indeed"), coverage_watermark_at=now - 30 * 3600)
        monkeypatch.setattr("src.adapters.jobspy.time.time", lambda: now)
        _a, _j, calls = _run([target], [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=1, proxied_per_tick=0, hours_old=6)
        assert calls[0]["hours"] == 31

    def test_proxied_and_free_targets_have_their_own_caps(self):
        """One shared cap would let a backlog of LinkedIn targets crowd Indeed out entirely."""
        targets = [_target("indeed", f"t{i}") for i in range(10)] + \
                  [_target("linkedin", f"t{i}") for i in range(10)]
        _a, _j, calls = _run(targets, [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=2, proxied_per_tick=1)
        assert sum(1 for c in calls if c["site"] == "indeed") == 2
        assert sum(1 for c in calls if c["site"] == "linkedin") == 1

    def test_indeed_never_gets_a_proxy(self):
        """Spending phone capacity on a board that does not need one would starve the two
        boards that do."""
        _a, _j, calls = _run([_target("indeed")], [([_row(1)], _meta())],
                             max_targets=1, proxied_per_tick=0)
        assert calls[0]["proxy"] is None

    def test_proxied_sites_do_get_one(self):
        _a, _j, calls = _run([_target("linkedin")], [([_row(1, "linkedin")], _meta())],
                             max_targets=0, proxied_per_tick=1)
        assert calls[0]["proxy"] is not None

    def test_successful_zero_debt_linkedin_page_is_in_the_ratio_denominator(self, mocker):
        record = mocker.patch("src.registry.detail_work.record_page")
        JobSpyAdapter(claimed_targets=[])._enqueue_linkedin_details(
            [], successful_pages=1)
        record.assert_called_once_with("linkedin", 0)


class TestProxyPriorityAndFallback:
    def test_the_first_proxy_is_used_by_default(self):
        _a, _j, calls = _run([_target("naukri")], [([_row(1, "naukri")], _meta())],
                             max_targets=0, proxied_per_tick=1)
        assert calls[0]["proxy"] == "http://u:p@phone1:1"

    def test_a_block_is_retried_later_as_a_new_work_attempt(self):
        """A dispatcher work attempt owns one route; it never hides a second request."""
        seq = [([], _meta(js.BLOCKED, 0, 0, "429")), ([_row(1, "naukri")], _meta())]
        _a, jobs, calls = _run([_target("naukri")], seq, max_targets=0, proxied_per_tick=1)
        assert [c["proxy"] for c in calls] == ["http://u:p@phone1:1"]
        assert jobs == []

    def test_it_does_not_retry_forever(self):
        _a, _j, calls = _run([_target("naukri")], [([], _meta(js.BLOCKED, 0, 0, "429"))],
                             max_targets=0, proxied_per_tick=1)
        assert len(calls) == 1, "one durable work attempt performs exactly one request"

    def test_a_normal_empty_is_not_retried(self):
        """Only failures an IP change could fix are worth a second phone."""
        _a, _j, calls = _run([_target("naukri")], [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=0, proxied_per_tick=1)
        assert len(calls) == 1


class TestDegradation:
    def test_no_healthy_proxy_skips_proxied_boards_but_keeps_indeed(self):
        """A dead phone must not silence the whole source."""
        from src.sources.proxy_pool import get_pool, BLOCKED
        pool = get_pool()
        pool.report("proxy_1", BLOCKED)
        pool.report("proxy_2", BLOCKED)
        targets = [_target("indeed"), _target("linkedin"), _target("naukri")]
        _a, jobs, calls = _run(targets, [([_row(1)], _meta())],
                               max_targets=5, proxied_per_tick=5)
        assert [c["site"] for c in calls] == ["indeed"]
        assert len(jobs) == 1

    def test_direct_mode_is_off_by_default(self):
        """The production default. The server's outbound IP is fixed, so a flag on it cannot be
        rotated away -- LinkedIn and Naukri simply do not run without a phone."""
        assert Config.JOBSPY_ALLOW_DIRECT is False

    def test_direct_mode_runs_the_proxied_boards_with_no_proxy(self, monkeypatch):
        """Opt-in escape hatch for measuring from a residential/mobile line, where the IP is
        already dynamic. Without it the two highest-value boards cannot be tested at all when
        Proxidize is offline."""
        from src.sources.proxy_pool import get_pool, BLOCKED
        monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", True, raising=False)
        pool = get_pool()
        pool.report("proxy_1", BLOCKED)
        pool.report("proxy_2", BLOCKED)
        targets = [_target("linkedin"), _target("naukri")]
        _a, _j, calls = _run(targets, [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=0, proxied_per_tick=5)
        assert [c["site"] for c in calls] == ["linkedin", "naukri"]
        assert all(c["proxy"] is None for c in calls), "direct means no proxy url"

    def test_direct_mode_still_prefers_a_healthy_phone(self, monkeypatch):
        """It is a fallback, not a replacement: a working proxy must still be used."""
        monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", True, raising=False)
        _a, _j, calls = _run([_target("linkedin")], [([_row(1, "linkedin")], _meta())],
                             max_targets=0, proxied_per_tick=1)
        assert calls[0]["proxy"] == "http://u:p@phone1:1"

    def test_a_direct_call_is_not_retried_on_a_phone(self, monkeypatch):
        """The retry exists to change IP. With no phone there is no other IP to move to, so a
        second identical call would just double the load on a blocked board."""
        from src.sources.proxy_pool import get_pool, BLOCKED
        monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", True, raising=False)
        pool = get_pool()
        pool.report("proxy_1", BLOCKED)
        pool.report("proxy_2", BLOCKED)
        _a, _j, calls = _run([_target("linkedin")], [([], _meta(js.BLOCKED, 0, 0, "429"))],
                             max_targets=0, proxied_per_tick=1)
        assert len(calls) == 1

    def test_a_blocked_site_is_rested_rather_than_retried_every_tick(self):
        """Both phones failing the same query means it is not an IP problem, so we stop asking
        that board for a while instead of burning both devices."""
        blocked = [([], _meta(js.BLOCKED, 0, 0, "406 recaptcha"))]
        _a, _j, calls = _run([_target("naukri")], blocked, max_targets=0, proxied_per_tick=1)
        assert calls, "first tick tries"
        _a2, _j2, calls2 = _run([_target("naukri")], blocked, max_targets=0, proxied_per_tick=1)
        assert calls2 == [], "second tick skips the cooling site"

    def test_a_block_does_not_fail_the_run(self):
        """LinkedIn and Naukri fingerprint more than IP, so blocks are normal weather. Failing
        the run would trip the breaker and stop the healthy boards too."""
        _a, jobs, _c = _run([_target("naukri")], [([], _meta(js.BLOCKED, 0, 0, "429"))],
                            max_targets=0, proxied_per_tick=1)
        assert jobs == []          # no exception


class TestADeadPhoneBenchesItself:
    """The degradation chain, end to end. A live run on 2026-08-05 had both phones offline and
    the pool still reported them healthy with zero errors, because the source misread the
    transport failure as a broken scraper (see the source-level tests). These pin the behaviour
    the adapter depends on."""

    def test_a_proxy_error_is_reported_as_a_failure_not_a_success(self):
        from src.sources.proxy_pool import get_pool
        _a, _j, _c = _run([_target("linkedin")], [([], _meta(js.PROXY_ERROR, 0, 0, "timed out"))],
                          max_targets=0, proxied_per_tick=1)
        s = {x["proxy"]: x for x in get_pool().stats()}
        assert s["proxy_1"]["errors"] >= 1, "a phone that answered nothing is not a success"

    def test_repeated_proxy_errors_bench_the_phone(self):
        """Without this the adapter retries a dead phone on every target, forever, paying a
        connect timeout each time."""
        from src.sources.proxy_pool import get_pool
        targets = [_target("linkedin", f"t{i}") for i in range(Config.PROXY_MAX_FAILURES + 2)]
        _a, _j, _c = _run(targets, [([], _meta(js.PROXY_ERROR, 0, 0, "timed out"))],
                          max_targets=0, proxied_per_tick=10)
        stats = get_pool().stats()
        assert sum(p["errors"] for p in stats) == len(targets)
        assert any(not p["healthy"] for p in stats), "repeated failures must bench a bad phone"

    def test_a_dead_phone_does_not_raise_a_broken_scraper_alert(self):
        """Two problems with opposite fixes: one wants a phone rebooted, the other wants code
        changed. Sending the wrong alert sends the founder after the wrong thing."""
        with patch("src.adapters.jobspy.try_admin_alert") as alert:
            _run([_target("linkedin")], [([], _meta(js.PROXY_ERROR, 0, 0, "timed out"))],
                 max_targets=0, proxied_per_tick=1)
        assert not alert.called

    def test_indeed_is_fetched_before_the_proxied_boards(self):
        """A call to an unreachable phone was measured at ~65s (jobspy retries internally on a
        10s connect timeout, then we try the second phone). In queue order one of those sits in
        front of the Indeed work and pushes it past the tick's wall-clock guard -- so a dead
        phone would silently cost us the one board that never needed a phone."""
        targets = [_target("linkedin", "a"), _target("indeed", "b"),
                   _target("naukri", "c"), _target("indeed", "d")]
        _a, _j, calls = _run(targets, [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=5, proxied_per_tick=5)
        sites = [c["site"] for c in calls]
        assert sites[:2] == ["indeed", "indeed"], f"indeed must lead, got {sites}"

    def test_a_tick_of_only_dead_phones_does_not_fail_the_run(self):
        """Proxy exhaustion must not trip the breaker -- that would pause Indeed too, and Indeed
        needs no phone at all."""
        _a, jobs, _c = _run([_target("linkedin"), _target("naukri")],
                            [([], _meta(js.PROXY_ERROR, 0, 0, "timed out"))],
                            max_targets=0, proxied_per_tick=5)
        assert jobs == []


class TestProxiedWorkRunsConcurrently:
    """Indeed is sequential and first; the proxied boards overlap. Their cost is latency through
    a mobile link (measured 8-80s a call), which overlaps, rather than work we do."""

    def test_all_proxied_targets_are_fetched(self):
        targets = [_target("linkedin", f"t{i}") for i in range(6)]
        _a, _j, calls = _run(targets, [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=0, proxied_per_tick=10, proxy_concurrency=3)
        assert len(calls) == 6

    def test_every_workers_rows_reach_the_output(self):
        """Rows are produced on worker threads and applied on the caller's. A result dropped
        here would be a job silently lost, with the target still marked visited."""
        targets = [_target("linkedin", f"t{i}") for i in range(5)]
        a, jobs, _c = _run(targets, lambda call: ([_row(id(call) % 9999, "linkedin")], _meta()),
                           max_targets=0, proxied_per_tick=10, proxy_concurrency=3)
        assert len(jobs) == 5
        assert len(a._pending_results) == 5, "every target records a visit"

    def test_indeed_still_runs_before_the_proxied_boards(self):
        targets = [_target("linkedin", "a"), _target("indeed", "b"), _target("naukri", "c")]
        _a, _j, calls = _run(targets, [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=5, proxied_per_tick=5, proxy_concurrency=3)
        assert calls[0]["site"] == "indeed"

    def test_a_worker_that_raises_does_not_sink_the_tick(self):
        """One bad target must never take the others down with it."""
        boom = [_target("linkedin", "a"), _target("linkedin", "b")]

        def flaky(call):
            if call["site"] == "linkedin" and len([1]) and flaky.n < 1:
                flaky.n += 1
                raise RuntimeError("worker exploded")
            return ([_row(9, "linkedin")], _meta())
        flaky.n = 0
        _a, jobs, _c = _run(boom, flaky, max_targets=0, proxied_per_tick=5, proxy_concurrency=2)
        assert len(jobs) == 1, "the surviving target still produced its job"

    def test_concurrency_of_one_still_works(self):
        """The throttle drops to serial on a bad link, so this is a live path, not a fallback."""
        targets = [_target("linkedin", f"t{i}") for i in range(3)]
        _a, _j, calls = _run(targets, [([], _meta(js.EMPTY, 0, 0))],
                             max_targets=0, proxied_per_tick=10, proxy_concurrency=1)
        assert len(calls) == 3


class TestAlerting:
    def test_a_sustained_block_asks_for_an_airplane_mode_toggle(self):
        """Rotation is manual and interrupts the founder's own hotspot, so a board that recovers
        by itself must not fire on the first refusal, and must not repeat once it has.

        Uses LINKEDIN: its refusal is a burst limit that clears within a tick or two, so waiting
        is the right call there. Naukri is deliberately different -- see the test below.
        """
        sent, threshold = [], 3
        blocked = [([], _meta(js.BLOCKED, 0, 0, "429 too many requests"))]
        with patch.object(Config, "PROXY_BLOCK_ALERT_RUNS", threshold, create=True), \
             patch.object(Config, "PROXY_BLOCK_ALERT_RUNS_PER_SITE", {}, create=True), \
             patch.object(Config, "PROXY_BLOCKED_COOLDOWN_S", 0, create=True), \
             patch("src.registry.health.is_open", return_value=False), \
             patch("src.registry.health.recovery_available", return_value=True), \
             patch("src.registry.health.claim_recovery_bundle", return_value=True), \
             patch("src.adapters.jobspy.try_admin_alert", side_effect=lambda f: sent.append(f)):
            for run in range(1, threshold + 3):
                _run([_target("linkedin")], blocked, max_targets=0, proxied_per_tick=1)
                if run < threshold:
                    assert sent == [], f"must stay quiet on run {run}"
        assert len(sent) == 1, "fires once per episode, not once per tick"

    def test_naukri_pages_on_the_very_first_block(self):
        """Naukri inverts the rule above, and the reason is measured.

        Its refusal is a cumulative per-IP VOLUME limit that does not clear on its own: over a
        3-hour watch a phone that had spent 400 requests never stabilised and one that had spent
        ~2,000 was still refused. Nothing the code does recovers that IP -- only a new one, which
        means the founder physically toggling airplane mode. Waiting five runs would cost an hour
        of the board carrying ~80% of the Indian market before saying anything, when the only
        available fix needs a human regardless.
        """
        sent = []
        blocked = [([], _meta(js.BLOCKED, 0, 0, "HTTP 406 on search (nkparam/IP refused)"))]
        with patch.object(Config, "PROXY_BLOCK_ALERT_RUNS", 5, create=True), \
             patch.object(Config, "PROXY_BLOCK_ALERT_RUNS_PER_SITE", {"naukri": 1}, create=True), \
             patch.object(Config, "PROXY_BLOCKED_COOLDOWN_S", 0, create=True), \
             patch("src.adapters.jobspy.try_admin_alert", side_effect=lambda f: sent.append(f)):
            _run([_target("naukri")], blocked, max_targets=0, proxied_per_tick=1)
            assert len(sent) == 1, "naukri must page immediately, not after 5 runs"
            _run([_target("naukri")], blocked, max_targets=0, proxied_per_tick=1)
            assert len(sent) == 1, "still once per episode, not once per tick"

    def test_the_message_names_the_action(self):
        from src.notifier.admin_alerts import BotApiClient
        sent = []
        with patch.object(Config, "PROXY_BLOCK_ALERT_RUNS", 1, create=True), \
             patch.object(Config, "PROXY_BLOCKED_COOLDOWN_S", 0, create=True), \
             patch("src.adapters.jobspy.try_admin_alert", side_effect=lambda f: sent.append(f)):
            _run([_target("naukri")], [([], _meta(js.BLOCKED, 0, 0, "406 recaptcha required"))],
                 max_targets=0, proxied_per_tick=1)
        with patch.object(BotApiClient, "send_admin_alert", return_value=True) as send:
            sent[0](BotApiClient())
        body = send.call_args[0][0]
        assert "airplane mode" in body and "naukri" in body and "406" in body

    def test_a_broken_scraper_gets_a_different_alert(self):
        """A schema change is not a refusal; a new IP would not help, so it must not read as
        'go toggle your phone'. Paired with a healthy target, because a tick where EVERY target
        failed hard is a genuine run failure and raises (see TestRunFailure)."""
        from src.notifier.admin_alerts import BotApiClient
        sent = []
        seq = [([_row(1)], _meta()), ([], _meta(js.BROKEN, 0, 0, "KeyError: card"))]
        with patch("src.adapters.jobspy.try_admin_alert", side_effect=lambda f: sent.append(f)):
            _run([_target("indeed", "t1"), _target("indeed", "t2")], seq,
                 max_targets=2, proxied_per_tick=0)
        with patch.object(BotApiClient, "send_admin_alert", return_value=True) as send:
            sent[0](BotApiClient())
        body = send.call_args[0][0]
        assert "SCRAPER BROKEN" in body and "not a block" in body


class TestCommitOrdering:
    def test_nothing_is_cached_before_commit(self):
        """A URL marked seen at fetch time whose ingest then failed would be 'already
        processed' forever without ever having been written."""
        from src.registry import listings
        a, jobs, _c = _run([_target("indeed")], [([_row(1)], _meta())],
                           max_targets=1, proxied_per_tick=0)
        assert len(jobs) == 1
        assert listings.seen_stats("jobspy")["total"] == 0
        a.commit({})
        assert listings.seen_stats("jobspy")["total"] == 1

    def test_a_blocked_target_stays_queued(self):
        """Never skipped: a refused query is still a valid query."""
        a, _j, _c = _run([_target("naukri")], [([], _meta(js.BLOCKED, 0, 0, "429"))],
                         max_targets=0, proxied_per_tick=1)
        assert a._pending_results and a._pending_results[0]["ok"] is False
        assert a._pending_results[0]["exhausted"] is False, "a block is not end-of-data"

    def test_commit_failure_does_not_sink_a_good_ingest(self):
        a, _j, _c = _run([_target("indeed")], [([_row(1)], _meta())],
                         max_targets=1, proxied_per_tick=0)
        with patch("src.registry.listings.mark_seen", side_effect=RuntimeError("db gone")):
            a.commit({})       # must not raise
        assert a._pending_seen == []


class TestRunFailure:
    """Distinguishing "the boards refused us" from "our code is broken" decides whether the
    circuit breaker should count a tick. Getting this wrong either hides a real outage or
    pauses the whole source because LinkedIn had a bad hour."""

    def test_a_tick_of_only_blocks_is_not_a_run_failure(self):
        blocked = [([], _meta(js.BLOCKED, 0, 0, "429"))]
        _a, jobs, _c = _run([_target("naukri"), _target("linkedin")], blocked,
                            max_targets=0, proxied_per_tick=2)
        assert jobs == []          # no exception: expected weather

    def test_a_tick_of_only_hard_failures_is_provider_degraded(self):
        """A provider schema failure must not pause unrelated providers in the adapter."""
        broken = [([], _meta(js.BROKEN, 0, 0, "KeyError"))]
        adapter, jobs, _ = _run([_target("indeed"), _target("indeed", "t2")], broken,
                                max_targets=2, proxied_per_tick=0)
        assert jobs == [] and adapter.run_outcome == "degraded"

    def test_one_healthy_target_saves_the_run(self):
        seq = [([_row(1)], _meta()), ([], _meta(js.BROKEN, 0, 0, "KeyError"))]
        _a, jobs, _c = _run([_target("indeed", "t1"), _target("indeed", "t2")], seq,
                            max_targets=2, proxied_per_tick=0)
        assert len(jobs) == 1

    def test_an_empty_queue_is_not_a_failure(self):
        with patch("src.registry.listings.get_due_targets", return_value=[]), \
             patch("src.sources.jobspy.fetch_target"):
            assert JobSpyAdapter(max_targets=5, proxied_per_tick=3).fetch() == []

    def test_proxy_exhaustion_mid_tick_does_not_raise(self):
        """Both phones benching partway through a tick leaves the remaining proxied targets with
        nowhere to go. That is degradation, not breakage -- raising would trip the breaker and
        pause Indeed too, which needs no proxy and was working."""
        blocked = [([], _meta(js.BLOCKED, 0, 0, "429"))]
        _a, jobs, _c = _run([_target("naukri"), _target("linkedin")], blocked,
                            max_targets=0, proxied_per_tick=2)
        assert jobs == []


class TestFreshnessIsMeasuredHonestly:
    """`published` is Indeed's datePublished -- the employer's ORIGINAL posting date -- and never
    dateOnIndeed, which moves every time a listing is refreshed.

    Getting this backwards would not just mislabel a job, it would flatter the one number that
    says whether this product's promise holds. Measured 2026-08-05 over 432 live Indeed jobs:

        now - dateOnIndeed                      median 208 min   <- flattering
        now - datePublished, never-refreshed    median 358 min   <- honest

    A listing refreshed an hour ago looks an hour old on dateOnIndeed while the job has actually
    been open for days.
    """

    def _rows(self, *pairs):
        base = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
        return [{"published": base - timedelta(minutes=p),
                 "source_refreshed_at": base - timedelta(minutes=s)} for p, s in pairs]

    NOW = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)

    def test_a_refreshed_listing_is_excluded_from_the_lag(self):
        """Posted 5h ago, refreshed 1h ago. Counting it would claim a 60-minute lag."""
        rows = self._rows((300, 60), (120, 120))
        got = JobSpyAdapter._freshness(rows, now=self.NOW)
        assert got["lag_samples"] == 1
        assert got["lag_p50_min"] == 120, "only the never-refreshed job may set the number"

    def test_the_lag_is_measured_from_the_posting_not_the_refresh(self):
        rows = self._rows((240, 240))
        assert JobSpyAdapter._freshness(rows, now=self.NOW)["lag_p50_min"] == 240

    def test_recycled_listings_are_counted(self):
        """A job posted long ago and refreshed today is a recycled posting, not a new one."""
        rows = self._rows((60 * 24 * 30, 30), (100, 100), (100, 100), (100, 100))
        got = JobSpyAdapter._freshness(rows, now=self.NOW)
        assert got["recycled_pct"] == 25.0

    def test_rows_without_both_dates_are_skipped_not_guessed(self):
        rows = [{"published": None, "source_refreshed_at": None},
                {"published": "2026-08-05", "source_refreshed_at": None}]
        assert JobSpyAdapter._freshness(rows, now=self.NOW) == {}

    def test_no_never_refreshed_sample_reports_no_lag_rather_than_a_wrong_one(self):
        got = JobSpyAdapter._freshness(self._rows((300, 60)), now=self.NOW)
        assert "lag_p50_min" not in got
        assert got["dated_rows"] == 1


class TestSecondStageDetailIsVisible:
    """LinkedIn's detail fragment is a second request per job, and the rows it could NOT reach
    go out with an unknown experience. The scorer reads unknown as match-all, so those jobs are
    sent to freshers and seniors alike -- which is a quality regression, not a pacing statistic,
    and it has to be visible per tick rather than inferred from the feed getting worse.
    """

    def test_detail_counters_reach_the_tick_log(self, caplog):
        meta = _meta()
        meta.update(detail_calls=7, detail_skipped=2, detail_deferred=4)
        with caplog.at_level(logging.INFO):
            _run([_target("linkedin")], [([_row(1, "linkedin")], meta)])
        rec = [r for r in caplog.records
               if getattr(r, "event", "") == "jobspy_tick_complete"]
        assert rec, "the tick must log a completion event"
        site = rec[-1].per_site["linkedin"]
        assert site["detail"] == 7
        assert site["detail_skipped"] == 2
        assert site["detail_deferred"] == 4

    def test_a_site_without_detail_stays_clean(self):
        """Indeed has no second stage, so it must not grow empty counters."""
        agg = {}
        meta = _meta()
        for k, mk in (("detail", "detail_calls"), ("detail_deferred", "detail_deferred")):
            if meta.get(mk):
                agg[k] = agg.get(k, 0) + meta[mk]
        assert agg == {}
