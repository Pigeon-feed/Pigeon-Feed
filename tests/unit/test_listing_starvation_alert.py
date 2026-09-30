"""Starvation watch: does the admin alert fire when the listing tier stops producing?

This alert exists because the seen-URL cache has exactly one failure mode that is invisible
from every other angle. If it wrongly answers "already processed", then:

  * every fetch still returns 200, so no exception is raised;
  * `record_source_health` records ok=True, so the circuit breaker never trips;
  * `source_zero_fetch` stays quiet, because rows genuinely ARE being fetched.

The only symptom is that the feed silently stops producing jobs — which reads exactly like a
quiet day. So the streak is tracked in SQLite across ticks, and these tests pin both halves:
it must fire on a real streak, and it must stay silent on the ordinary quiet ones. A
monitoring rule that never fires is worse than none, and one that fires constantly is worse
still — it trains you to ignore it.
"""
import os
import tempfile
from unittest.mock import patch

import pytest

from src.config import Config
from src.adapters.niche import NicheAdapter


@pytest.fixture(autouse=True)
def _temp_registry(monkeypatch):
    from src.registry import db as rdb
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "l.db"), raising=False)
    rdb.reset()
    yield
    rdb.reset()


T0 = 1_780_000_000


def _run(pages, *, hours_apart=0.0, rows_seen=50, new_rows=0, threshold=6, start=T0):
    """Drive the starvation check for `pages` pages spread `hours_apart` apart; return alerts."""
    from src.registry import listings
    sent = []
    a = NicheAdapter()
    with patch.object(Config, "NICHE_ZERO_NEW_ALERT_HOURS", threshold, create=True),          patch("src.adapters.niche.try_admin_alert", side_effect=lambda fn: sent.append(fn)):
        for i in range(pages):
            with patch("src.registry.listings._now",
                       return_value=int(start + i * hours_apart * 3600)):
                a._check_starvation(listings, rows_seen, new_rows)
    return sent


class TestFiresOnARealStarvation:
    def test_alert_fires_after_the_time_threshold(self):
        # clock starts at page 1; page 8 is 7 h later
        assert len(_run(8, hours_apart=1.0)) == 1

    def test_it_fires_exactly_once_per_episode(self):
        assert len(_run(40, hours_apart=1.0)) == 1

    def test_the_message_names_the_suspect_and_real_hours(self):
        from src.notifier.admin_alerts import BotApiClient
        sent = _run(8, hours_apart=1.0)
        with patch.object(BotApiClient, "send_admin_alert", return_value=True) as send:
            sent[0](BotApiClient())
        body = send.call_args[0][0]
        assert "seen-URL cache" in body, "the operator needs to know where to look"
        assert "seen_listings" in body and "feed_listing_rows_new_total" in body
        assert "6.0h" in body


class TestStaysSilentOtherwise:
    def test_many_deep_pages_in_a_short_time_do_not_alert(self):
        """2026-09-30 false alarm: 120 already-seen deep pages of one scan, minutes apart."""
        assert _run(500, hours_apart=0.01) == []

    def test_finding_anything_new_restarts_the_clock_and_rearms(self):
        from src.registry import listings
        sent = []
        a = NicheAdapter()
        def page(hour, new):
            with patch("src.registry.listings._now", return_value=int(T0 + hour * 3600)):
                a._check_starvation(listings, 50, new)
        with patch.object(Config, "NICHE_ZERO_NEW_ALERT_HOURS", 6, create=True),              patch("src.adapters.niche.try_admin_alert", side_effect=lambda fn: sent.append(fn)):
            page(0, 0)
            page(5, 3)            # productive page: clock restarts at hour 5
            page(10, 0)           # 5 h quiet -> silent
            assert sent == []
            page(11.5, 0)         # 6.5 h quiet -> alert
            assert len(sent) == 1
            page(12, 2)           # new rows re-arm the alert
            page(19, 0)
            assert len(sent) == 2

    def test_pages_that_read_nothing_are_not_evidence(self):
        """An empty queue or a dead network is a DIFFERENT failure with its own alarms — this
        alert is specifically 'we are reading pages and they are all known'."""
        assert _run(20, hours_apart=1.0, rows_seen=0) == []


class TestAlertIsBestEffort:
    def test_a_failing_alert_never_breaks_the_tick(self):
        from src.registry import listings
        a = NicheAdapter()
        with patch.object(Config, "NICHE_ZERO_NEW_ALERT_HOURS", 0, create=True),              patch("src.adapters.niche.try_admin_alert", return_value=False):
            a._check_starvation(listings, 50, 0)      # must not raise
            a._check_starvation(listings, 50, 0)
