"""Orchestrator circuit-breaker wiring (Phase 3): cooldown skip + trip-alert."""
from unittest.mock import MagicMock

from src.orchestrator import run_source, SourceSpec


def _spec(fetch_side_effect=None, factory_probe=None):
    def factory():
        if factory_probe is not None:
            factory_probe.append(1)
        adapter = MagicMock()
        adapter.fetch = MagicMock(side_effect=fetch_side_effect) if fetch_side_effect else MagicMock(return_value=[])
        adapter.source_scoped = False
        adapter.needs_enrichment = False
        return adapter
    return SourceSpec("ats", lambda _b=None: factory(), tick_minutes=2, batch=80,
                      offset_seconds=0, enabled_flag="ATS_INGESTER_ENABLED",
                      deliver_flag="ATS_DELIVER")


def test_skips_fetch_when_in_cooldown():
    db = MagicMock()
    db.is_source_in_cooldown.return_value = True
    probe = []
    assert run_source(_spec(factory_probe=probe), db=db) is None
    assert probe == []                              # adapter never built -> no wasted fetch
    db.is_source_in_cooldown.assert_called_once_with("ats")


def test_alerts_on_breaker_trip(monkeypatch):
    db = MagicMock()
    db.is_source_in_cooldown.return_value = False
    db.record_source_health.return_value = {"consecutive_failures": 3, "disabled_until": None, "tripped": True}
    alerts = []
    monkeypatch.setattr("src.orchestrator.try_admin_alert", lambda fn: alerts.append(fn))
    assert run_source(_spec(fetch_side_effect=RuntimeError("blocked")), db=db) is None
    assert len(alerts) == 1                         # breaker tripped -> one admin alert


def test_no_alert_when_not_tripped(monkeypatch):
    db = MagicMock()
    db.is_source_in_cooldown.return_value = False
    db.record_source_health.return_value = {"consecutive_failures": 1, "disabled_until": None, "tripped": False}
    alerts = []
    monkeypatch.setattr("src.orchestrator.try_admin_alert", lambda fn: alerts.append(fn))
    run_source(_spec(fetch_side_effect=RuntimeError("x")), db=db)
    assert alerts == []                             # single failure -> no alert yet
