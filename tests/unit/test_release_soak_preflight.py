import pytest

from tools import release_soak_preflight


def test_preflight_refuses_non_development_mode(monkeypatch):
    monkeypatch.delenv("DEVELOPMENT_MODE", raising=False)
    with pytest.raises(RuntimeError, match="DEVELOPMENT_MODE"):
        release_soak_preflight.run()


def test_preflight_forces_catalog_and_parses_representative_residual(monkeypatch):
    monkeypatch.setenv("DEVELOPMENT_MODE", "1")
    from src.config import Config
    from src import maintenance
    from src.registry import source_catalogs
    from src.sources import wellfound

    monkeypatch.setattr(Config, "WELLFOUND_ENABLED", True)
    monkeypatch.setattr(maintenance, "run_wellfound_catalog_refresh", lambda: True)
    monkeypatch.setattr(source_catalogs, "load", lambda name: {
        "values": ["software-engineer", *[f"role-{i}" for i in range(399)]],
        "version": "current",
    })

    class Scope:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(maintenance, "_catalog_request_scope", lambda *args: Scope())
    session = type("Session", (), {"close": lambda self: None})()
    monkeypatch.setattr(wellfound, "_session", lambda: session)
    monkeypatch.setattr(wellfound, "fetch_target", lambda session, target, filter_new: (
        [{"id": "job"}], {"ok": True, "rows_seen": 1, "page_count": 2}))

    result = release_soak_preflight.run()
    assert result["catalog_count"] == 400
    assert result["representative_slug"] == "software-engineer"
    assert result["residual_rows_seen"] == 1
