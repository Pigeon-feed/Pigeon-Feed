"""Orchestrator: registry gating, per-source pipeline run, and failure isolation."""
from unittest.mock import MagicMock

from src import orchestrator
from src.orchestrator import SourceSpec, run_source, run_all, enabled_sources


class _FakeAdapter:
    source_scoped = True
    needs_enrichment = False

    def __init__(self, raws=None, exc=None):
        self._raws = raws or []
        self._exc = exc

    def fetch(self):
        if self._exc:
            raise self._exc
        return self._raws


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
    assert orchestrator.pipeline.ingest.call_args.kwargs["source_scoped"] is True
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


def test_enabled_sources_respects_config(mocker):
    for spec in orchestrator.SOURCES:
        mocker.patch.object(orchestrator.Config, spec.enabled_flag, False, create=True)
    mocker.patch.object(orchestrator.Config, "NICHE_ENABLED", True, create=True)

    assert [s.name for s in enabled_sources()] == ["niche"]


def test_registry_has_every_source():
    # "naukri" was removed 2026-08-08: it stopped being a headed-browser source of its own and
    # moved inside the JobSpy tier, which already serves it alongside Indeed and LinkedIn.
    # "oracle" was added 2026-08-29 -- Oracle Recruiting Cloud is a (host, site) board, which
    # is the Workday shape, so it is its own registry kind rather than an ATS fetcher.
    assert {s.name for s in orchestrator.SOURCES} == {
        "ats", "jobspy", "niche", "workday", "oracle", "wellfound"}


def test_every_source_is_off_by_default():
    """Guardrail #1. A new source that ships enabled is a real incident, not a style nit --
    a fresh boot must fetch and deliver nothing until a flag is deliberately flipped."""
    from src.config import Config
    for spec in orchestrator.SOURCES:
        assert getattr(Config, spec.enabled_flag) is False, spec.enabled_flag
        assert getattr(Config, spec.deliver_flag) is False, spec.deliver_flag


def test_source_tick_offsets_are_unique():
    """`offset_seconds` exists so two sources never fire on the same second. A duplicate
    silently recreates the synchronised burst the small-tick redesign removed."""
    offsets = [s.offset_seconds for s in orchestrator.SOURCES]
    assert len(set(offsets)) == len(offsets), offsets


def test_run_all_runs_only_enabled(mocker):
    for spec in orchestrator.SOURCES:
        mocker.patch.object(orchestrator.Config, spec.enabled_flag, False, create=True)
    mocker.patch.object(orchestrator.Config, "WELLFOUND_ENABLED", True, create=True)
    mocker.patch.object(orchestrator, "run_source", return_value={"written": 1})

    results = run_all(db=MagicMock())

    assert list(results.keys()) == ["wellfound"]
