"""The failure-pacing policy: how long a target sleeps, and WHY that has to depend on the why.

Both schedulers used to answer "how long does a failed poll wait?" from a single boolean. On
2026-08-29 that cost two days of Indeed: python-jobspy raised a ten-second `ReadTimeout`, the
source called it BROKEN, and the listing queue then parked every affected target for 48 hours.
Indeed recovered in minutes; the feed came back on our timer.

These tests pin the two halves of the fix — the vocabulary, and the curve each outcome gets.
"""
import os
import tempfile

import pytest

from src.config import Config
from src.registry import pacing as P

HOUR = 3600
DAY = 24 * HOUR


class TestTheVocabularyIsClosed:
    def test_a_healthy_empty_is_not_a_failure(self):
        """A board that answered "nothing new" is working. Pacing it as a failure would demote
        every quiet target on every quiet night."""
        assert P.outcome_for_verdict("empty") == P.OK
        assert P.outcome_for_verdict("ok") == P.OK

    def test_every_source_verdict_maps_somewhere(self):
        for verdict in ("ok", "empty", "blocked", "proxy_error", "broken"):
            assert P.outcome_for_verdict(verdict) in P.OUTCOMES

    def test_an_unknown_failure_is_forgiven_not_punished(self):
        """The default matters. Mistaking a real shape change for a blip costs a few wasted
        requests a day; mistaking a blip for a shape change is what took Indeed down."""
        assert P.outcome_for_verdict("something_new_we_have_not_seen") == P.TRANSPORT
        assert P.normalize(None, ok=False) == P.TRANSPORT
        assert P.normalize(None, ok=True) == P.OK

    def test_an_explicit_outcome_beats_the_boolean(self):
        assert P.normalize(P.BROKEN, ok=False) == P.BROKEN
        assert P.normalize(P.BLOCKED, ok=None) == P.BLOCKED


class TestTheCurve:
    def _b(self, outcome, failures, base=HOUR):
        return P.failure_backoff(outcome, failures, base_seconds=base,
                                 floor_seconds=DAY, max_seconds=3 * DAY)

    def test_the_first_failure_costs_exactly_one_normal_cycle(self):
        """Not double one. An hourly target that missed once is still an hourly target."""
        assert self._b(P.TRANSPORT, 1) == HOUR
        assert self._b(P.BLOCKED, 1) == HOUR

    def test_repeated_failures_walk_out_to_the_floor_and_stop(self):
        waits = [self._b(P.TRANSPORT, f) for f in range(1, 12)]
        assert waits == sorted(waits), "must be monotonic"
        assert max(waits) == DAY, "transport may never sleep past the daily sweep"
        assert waits[-1] == DAY

    def test_only_a_shape_change_may_pass_the_daily_floor(self):
        """BROKEN is the one outcome that alerts a human and will not fix itself, so it is the
        one allowed to sleep. Everything else is clamped by the daily-sweep promise."""
        assert self._b(P.BROKEN, 1) == DAY
        assert self._b(P.BROKEN, 9) == 3 * DAY
        for outcome in (P.TRANSPORT, P.BLOCKED):
            assert self._b(outcome, 99) <= DAY

    def test_a_slow_target_is_not_punished_for_being_slow(self):
        """The base is the target's OWN cadence. Computing it from the floor instead is the
        exact bug: a 1h target's first failure was scheduled 48h out."""
        assert self._b(P.TRANSPORT, 1, base=HOUR) == HOUR
        assert self._b(P.TRANSPORT, 1, base=8 * HOUR) == 8 * HOUR

    def test_a_huge_failure_count_does_not_build_a_giant_integer(self):
        """`2 ** failures` with an uncapped exponent is real work on a 1 GB box."""
        assert self._b(P.TRANSPORT, 10 ** 6) == DAY
        assert self._b(P.BROKEN, 10 ** 6) == 3 * DAY

    def test_a_missing_failure_count_still_paces(self):
        assert P.failure_backoff(P.TRANSPORT, 0, base_seconds=HOUR, floor_seconds=DAY,
                                 max_seconds=3 * DAY) == HOUR
        assert P.failure_backoff(P.TRANSPORT, None, base_seconds=HOUR, floor_seconds=DAY,
                                 max_seconds=3 * DAY) == HOUR


class TestTheWholeChainKeepsTheDistinction:
    """Source verdict -> adapter -> queue. Each hop preserved the distinction on its own before
    the incident; the chain did not, because the adapter collapsed it to a bool in the middle.
    """

    @pytest.fixture(autouse=True)
    def _temp_registry(self, monkeypatch):
        from src.registry import db as rdb
        path = os.path.join(tempfile.mkdtemp(), "pacing.db")
        monkeypatch.setattr(Config, "REGISTRY_DB_PATH", path, raising=False)
        rdb.reset()
        yield
        rdb.reset()

    def _park(self, verdict, now=1_700_000_000):
        from src.registry import listings
        from src.sources import jobspy as js

        class ReadTimeout(Exception):
            pass

        def scrape(**kw):
            raise ReadTimeout("HTTPSConnectionPool(host='apis.indeed.com', port=443): "
                              "Read timed out. (read timeout=10)")

        listings.seed_targets([{"source": "jobspy", "kind": "indeed",
                                "slug": "software engineer|India", "page": 1,
                                "floor_tier": "floor", "poll_tier": "hot"}], now=now)
        target = listings.get_due_targets(1, now=now + 10 ** 6)[0]
        if verdict is None:
            _rows, meta = js.fetch_target(target, lambda hs: set(hs), scrape=scrape)
            verdict = meta["verdict"]
        listings.record_target_results(
            [{"target": target, "outcome": P.outcome_for_verdict(verdict),
              "rows_seen": 0, "new_rows": 0, "exhausted": False}], now=now)
        after = listings.get_due_targets(5, now=now + 10 ** 7)[0]
        return verdict, (after["next_poll_at"] - now) / 3600.0, after

    def test_an_indeed_read_timeout_costs_one_hour_not_two_days(self):
        verdict, hours, row = self._park(None)
        from src.sources import jobspy as js
        assert verdict == js.PROXY_ERROR, "the source must not call a timeout BROKEN"
        assert hours <= 1.1, f"parked {hours:.1f}h — the incident, reproduced"
        assert row["is_active"] == 1
        assert row["last_status"] == P.TRANSPORT, "the queue records WHY, for the dashboard"

    def test_a_real_shape_change_still_sleeps(self):
        _v, hours, row = self._park("broken")
        assert hours >= 20, "a shape change that alerts a human may sleep"
        assert row["last_status"] == P.BROKEN
