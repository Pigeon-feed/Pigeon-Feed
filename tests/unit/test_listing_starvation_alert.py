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


def _run_ticks(n, rows_seen, new_rows, threshold=5):
    """Drive the starvation check directly `n` times and capture any admin alerts."""
    from src.registry import listings
    sent = []
    a = NicheAdapter()
    with patch.object(Config, "NICHE_ZERO_NEW_ALERT_TICKS", threshold, create=True), \
         patch("src.adapters.niche.try_admin_alert", side_effect=lambda fn: sent.append(fn)):
        for _ in range(n):
            a._check_starvation(listings, rows_seen, new_rows)
    return sent


class TestFiresOnARealStreak:
    def test_alert_fires_once_the_streak_is_reached(self):
        assert len(_run_ticks(5, rows_seen=50, new_rows=0, threshold=5)) == 1

    def test_it_fires_exactly_once_not_every_tick_after(self):
        """`== threshold`, not `>=`. A wedged cache would otherwise page the admin every two
        minutes forever."""
        assert len(_run_ticks(20, rows_seen=50, new_rows=0, threshold=5)) == 1

    def test_the_message_names_the_suspect(self):
        from src.notifier.admin_alerts import BotApiClient
        sent = _run_ticks(5, rows_seen=50, new_rows=0, threshold=5)
        with patch.object(BotApiClient, "send_admin_alert", return_value=True) as send:
            sent[0](BotApiClient())
        body = send.call_args[0][0]
        assert "seen-URL cache" in body, "the operator needs to know where to look"
        assert "seen_listings" in body and "feed_listing_rows_new_total" in body


class TestStaysSilentOtherwise:
    def test_a_short_quiet_spell_does_not_alert(self):
        """Reading listings and finding nothing new is normal for a tick and expected for
        several at a two-minute pace."""
        assert _run_ticks(4, rows_seen=50, new_rows=0, threshold=5) == []

    def test_finding_anything_new_resets_the_streak(self):
        from src.registry import listings
        sent = []
        a = NicheAdapter()
        with patch.object(Config, "NICHE_ZERO_NEW_ALERT_TICKS", 5, create=True), \
             patch("src.adapters.niche.try_admin_alert", side_effect=lambda fn: sent.append(fn)):
            for _ in range(4):
                a._check_starvation(listings, 50, 0)
            a._check_starvation(listings, 50, 3)      # one productive tick
            for _ in range(4):
                a._check_starvation(listings, 50, 0)
        assert sent == []

    def test_ticks_that_read_nothing_are_not_evidence(self):
        """An empty queue or a dead network is a DIFFERENT failure with its own alarms — this
        alert is specifically 'we are reading pages and they are all known'."""
        assert _run_ticks(20, rows_seen=0, new_rows=0, threshold=5) == []


class TestAlertIsBestEffort:
    def test_a_failing_alert_never_breaks_the_tick(self):
        """try_admin_alert swallows its own failures; pin that the adapter relies on it and
        does not add a raise of its own."""
        from src.registry import listings
        a = NicheAdapter()
        with patch.object(Config, "NICHE_ZERO_NEW_ALERT_TICKS", 1, create=True), \
             patch("src.adapters.niche.try_admin_alert", return_value=False):
            a._check_starvation(listings, 50, 0)      # must not raise
