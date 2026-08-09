"""No test may send a real alert.

This exists because the suite DID. `try_admin_alert` builds a real `BotApiClient`, which POSTs
to `Config.BOT_SERVICE_URL` -- and in development that is `http://localhost:8000`, the bot service
the founder actually runs. So every `pytest tests/unit` run pushed the suite's deliberately-broken
fixtures straight to a real Telegram channel:

    SCRAPER BROKEN: linkedin   RuntimeError: worker exploded
    SCRAPER BROKEN: indeed     KeyError

Both strings come from `tests/unit/adapters/test_jobspy_adapter.py`, and both were read as a live
incident. The damage is not the noise: an alert channel carrying fake alerts is one you learn to
ignore, and the next genuine "scraper broken" gets scrolled past.

The guard is an autouse fixture in tests/conftest.py so it cannot be forgotten. These tests fail
if it is ever removed.
"""
from src.notifier.admin_alerts import BotApiClient, try_admin_alert


class TestTheGuardIsOn:
    def test_the_send_path_is_blocked(self, _no_outbound_alerts):
        """`_send_request` is the single point where every alert leaves the process."""
        ok = BotApiClient()._send_request("alerts", {"message": "hello"})
        assert ok is False
        assert _no_outbound_alerts == [{"endpoint": "alerts", "payload": {"message": "hello"}}]

    def test_a_scraper_broken_alert_is_built_but_never_sent(self, _no_outbound_alerts):
        """The formatting and the decision to alert still run -- only the wire is cut, so a test
        that checks WHAT we would say still means something."""
        try_admin_alert(lambda c: c.send_scraper_broken_alert("linkedin", "RuntimeError: boom"))
        assert len(_no_outbound_alerts) == 1
        body = str(_no_outbound_alerts[0]["payload"])
        assert "SCRAPER BROKEN" in body and "linkedin" in body

    def test_a_block_alert_is_built_but_never_sent(self, _no_outbound_alerts):
        try_admin_alert(lambda c: c.send_site_blocked_alert(
            "naukri", 5, "HTTP 406", [{"proxy": "proxy_1", "healthy": False, "blocks": 3}]))
        assert len(_no_outbound_alerts) == 1
        assert "naukri" in str(_no_outbound_alerts[0]["payload"])

    def test_try_admin_alert_still_reports_failure_rather_than_raising(self):
        """Blocked or not, alerting is best-effort and must never break the run that triggered it."""
        assert try_admin_alert(lambda c: c.send_scraper_broken_alert("x", "y")) is False

    def test_the_guard_is_autouse(self, _no_outbound_alerts):
        """A test that never asks for the fixture must still be protected. If this ever fails,
        someone dropped `autouse=True` and the suite is talking to Telegram again."""
        import inspect

        from tests import conftest
        src = inspect.getsource(conftest._no_outbound_alerts.__wrapped__
                                if hasattr(conftest._no_outbound_alerts, "__wrapped__")
                                else conftest._no_outbound_alerts)
        assert "_blocked" in src
        marker = getattr(conftest._no_outbound_alerts, "_fixture_function_marker", None)
        assert marker is not None and marker.autouse is True
