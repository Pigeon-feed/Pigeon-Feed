"""Orchestrator: registry gating, per-source pipeline run, and failure isolation."""
from unittest.mock import MagicMock

from src import orchestrator
from src.orchestrator import SourceSpec, run_source, run_all, enabled_sources


class _FakeAdapter:
    needs_enrichment = False

    def __init__(self, raws=None, exc=None):
        self._raws = raws or []
        self._exc = exc

    def fetch(self):
        if self._exc:
            raise self._exc
        return self._raws


class _DegradedAdapter(_FakeAdapter):
    run_outcome = "degraded"


def _spec(adapter, name="test", flag="X", deliver_flag="Y", batch=None):
    # factory takes the per-tick batch, so there is one place that says how much work a tick does
    return SourceSpec(name=name, factory=lambda b: adapter, tick_minutes=2, batch=batch,
                      offset_seconds=0, enabled_flag=flag, deliver_flag=deliver_flag)


def test_run_source_runs_pipeline_and_records_ok(mocker):
    db = MagicMock()
    db.is_source_in_cooldown.return_value = False   # breaker closed (Phase 3)
    mocker.patch.object(orchestrator.pipeline, "ingest",
                        return_value={"written": 3, "candidates": 3, "dropped": {}})
    spec = _spec(_FakeAdapter(raws=[1, 2, 3]))

    stats = run_source(spec, db=db)

    assert stats["written"] == 3
    orchestrator.pipeline.ingest.assert_called_once()
    # pipeline got the adapter's flags
    assert orchestrator.pipeline.ingest.call_args.kwargs["needs_enrichment"] is False
    assert "deliverable" in orchestrator.pipeline.ingest.call_args.kwargs
    db.record_source_health.assert_called_once()
    assert db.record_source_health.call_args.kwargs["ok"] is True


def test_run_source_isolates_failure(mocker):
    db = MagicMock()
    db.is_source_in_cooldown.return_value = False
    db.record_source_health.return_value = {"tripped": False}   # not tripped -> no alert
    spec = _spec(_FakeAdapter(exc=RuntimeError("boom")))

    result = run_source(spec, db=db)   # must NOT raise

    assert result is None
    db.record_source_health.assert_called_once()
    assert db.record_source_health.call_args.kwargs["ok"] is False


def test_run_source_records_provider_degradation_without_adapter_failure(mocker):
    db = MagicMock()
    db.is_source_in_cooldown.return_value = False
    mocker.patch.object(orchestrator.pipeline, "ingest",
                        return_value={"written": 1, "candidates": 1, "dropped": {}})
    stats = run_source(_spec(_DegradedAdapter(raws=[1])), db=db)
    assert stats["written"] == 1
    assert db.record_source_health.call_args.kwargs == {
        "ok": True, "outcome": "degraded", "counts": stats,
        **orchestrator._breaker_kwargs(),
    }


def test_enabled_sources_respects_config(mocker):
    for spec in orchestrator.SOURCES:
        mocker.patch.object(orchestrator.Config, spec.enabled_flag, False, create=True)
    mocker.patch.object(orchestrator.Config, "NICHE_ENABLED", True, create=True)

    assert [s.name for s in enabled_sources()] == ["niche"]


def test_legacy_registry_has_only_dispatcher_rollback_sources():
    # "naukri" was removed 2026-08-08: it stopped being a headed-browser source of its own and
    # moved inside the JobSpy tier, which already serves it alongside Indeed and LinkedIn.
    # Wellfound is no longer a whole-source three-hour job. Its bounded page work exists only
    # in the continuous dispatcher, so putting it here would create a duplicate fetch path.
    assert {s.name for s in orchestrator.SOURCES} == {"ats", "jobspy", "niche", "workday"}


def test_run_all_does_not_revive_dispatcher_only_wellfound(mocker):
    for spec in orchestrator.SOURCES:
        mocker.patch.object(orchestrator.Config, spec.enabled_flag, False, create=True)
    mocker.patch.object(orchestrator.Config, "WELLFOUND_ENABLED", True, create=True)
    mocker.patch.object(orchestrator, "run_source", return_value={"written": 1})

    results = run_all(db=MagicMock())

    assert results == {}
