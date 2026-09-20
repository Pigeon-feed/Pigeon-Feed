from src.config import Config
from src.registry import db as rdb
from src.registry import source_catalogs


def _registry(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"), raising=False)
    rdb.reset()
    rdb.connect()


def test_catalog_adoption_is_complete_and_last_known_good(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    adopted = source_catalogs.adopt("roles", ["b", "a", "a"], minimum=2, version="v1", now=10)
    assert adopted["values"] == ["a", "b"]
    assert source_catalogs.load("roles") == adopted


def test_wellfound_page_range_grows_immediately_but_shrinks_only_after_two_complete_runs(
        tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    assert source_catalogs.note_wellfound_complete_page_count(100, now=1)["known"] == 100
    first = source_catalogs.note_wellfound_complete_page_count(98, now=2)
    assert first["known"] == 100 and first["shrink_confirmations"] == 1
    second = source_catalogs.note_wellfound_complete_page_count(98, now=3)
    assert second["known"] == 98 and source_catalogs.wellfound_page_count() == 98
    assert source_catalogs.note_wellfound_complete_page_count(101, now=4)["known"] == 101
