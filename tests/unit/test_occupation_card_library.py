import pytest

from src.database.occupation_card_library import OccupationCardLibrary
from src.pipeline.occupation_library_contract import card_hash, library_keys


def _job(units=None):
    return {
        "title": "Backend Engineer", "role_evidence_text": "Build APIs.\nOwn databases.",
        "role_evidence_units": units or ["Build APIs.", "Own databases."],
        "role_evidence_version": "role-evidence/v3", "source": "workday",
    }


def _card(primary="backend software engineer"):
    return {
        "schema_version": "role-neutral-occupation-card/v2",
        "primary_occupation": primary, "substantial_components": [],
        "supporting_functions": [], "specializations": ["Python"],
        "evidence_quality": "sufficient", "title_specificity": "explicit",
        "rationale": "The title and duties establish backend software work.",
    }


def test_permanent_library_exact_structural_and_conflict(tmp_path):
    library = OccupationCardLibrary(tmp_path / "cards.db")
    job = _job()
    keys = library_keys(job)
    card = _card()
    row = {"_id": "mongo-1", **keys, "input_snapshot": job, "card": card,
           "card_hash": card_hash(card), "provider": "groq", "model": "gpt"}
    assert library.import_rows([row])["inserted"] == ["mongo-1"]
    assert library.lookup(job)["resolution"] == "canonical_exact"
    reordered = _job(list(reversed(job["role_evidence_units"])))
    reordered["role_evidence_text"] = "Own databases.\nBuild APIs."
    assert library.lookup(reordered)["resolution"] == "structural_exact"

    conflict_card = _card("database administrator")
    conflict = {**row, "_id": "mongo-2", "card": conflict_card,
                "card_hash": card_hash(conflict_card)}
    assert library.import_rows([conflict])["conflict"] == ["mongo-2"]
    assert library.lookup(job)["card"]["primary_occupation"] == "backend software engineer"
    assert library.integrity_check() is True


def test_import_replay_key_validation_correction_and_backup_restore(tmp_path):
    library = OccupationCardLibrary(tmp_path / "cards.db")
    job = _job()
    keys = library_keys(job)
    card = _card()
    row = {"_id": "mongo-1", **keys, "input_snapshot": job, "card": card,
           "card_hash": card_hash(card), "provider": "groq", "model": "gpt"}
    assert library.import_rows([row])["inserted"] == ["mongo-1"]
    assert library.import_rows([row])["same"] == ["mongo-1"]

    corrupt = {**row, "_id": "mongo-bad", "library_key": "not-the-recomputed-key"}
    assert library.import_rows([corrupt])["invalid"] == ["mongo-bad"]

    backup = tmp_path / "backup" / "cards.db"
    library.backup(backup)
    assert library.quarantine(keys["library_key"], reason="reviewed semantic defect") is True
    assert library.lookup(job) is None
    replacement = _card("backend application developer")
    library.supersede(keys["library_key"], replacement, reason="founder correction")
    assert library.lookup(job)["card"]["primary_occupation"] == "backend application developer"

    library.restore(backup)
    assert library.lookup(job)["card"]["primary_occupation"] == "backend software engineer"


def test_mongo_bridge_replays_after_sqlite_commit_before_ack(
        tmp_path, mock_db, monkeypatch):
    from src.database import occupation_card_library as module
    from src.database import db as database_module

    library = OccupationCardLibrary(tmp_path / "cards.db")
    monkeypatch.setattr(module, "_LIBRARY", library)
    monkeypatch.setattr(database_module, "Database", lambda: mock_db)
    job = _job()
    keys = library_keys(job)
    card = _card()
    row = {"_id": "mongo-bridge", **keys, "input_snapshot": job, "card": card,
           "card_hash": card_hash(card), "provider": "groq", "model": "gpt",
           "status": "done", "library_sync": {"status": "pending"}}
    collection = mock_db.db["matcher_occupation_cards"]
    collection.insert_one(row)
    real_update_many = collection.update_many
    monkeypatch.setattr(collection, "update_many",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            RuntimeError("mongo acknowledgement unavailable")))

    with pytest.raises(RuntimeError, match="acknowledgement unavailable"):
        module.sync_pending_from_mongo()
    assert library.lookup(job)["card"]["primary_occupation"] == "backend software engineer"
    assert collection.find_one({"_id": "mongo-bridge"})["library_sync"]["status"] == "pending"

    monkeypatch.setattr(collection, "update_many", real_update_many)
    assert module.sync_pending_from_mongo() is True
    assert collection.find_one({"_id": "mongo-bridge"})["library_sync"]["status"] == "acknowledged"


def test_backup_publishes_library_size_and_backup_time(tmp_path, monkeypatch):
    """Section F: library size and last backup must be visible (backup age = time() - ts)."""
    import time
    from prometheus_client import REGISTRY
    from src.database import occupation_card_library as module
    Config = module.Config        # the object the module reads (another test may reload config)
    monkeypatch.setattr(Config, "OCCUPATION_CARD_LIBRARY_BACKUP_PATH",
                        str(tmp_path / "backup.db"), raising=False)
    monkeypatch.setattr(Config, "OCCUPATION_CARD_LIBRARY_MIN_FREE_MB", 1, raising=False)
    monkeypatch.setattr(module, "_LIBRARY", OccupationCardLibrary(tmp_path / "cards.db"))
    started = time.time()
    assert module.verify_and_backup() is True
    assert (tmp_path / "backup.db").is_file()
    assert REGISTRY.get_sample_value("feed_occupation_library_bytes") > 0
    assert REGISTRY.get_sample_value(
        "feed_occupation_library_last_backup_timestamp_seconds") >= started


# The bot computes card_hash in common.job_occupation_card; this value is that function's output
# for the card below (computed 2026-09-29). Production rejected 1,880 of 1,880 bot cards because
# the feed hashed a differently formatted JSON string.
_BOT_CARD = {
    "primary_occupation": "full-stack software engineer",
    "substantial_components": ["frontend software engineer"],
    "supporting_functions": ["unit testing"], "specializations": ["React", "Node.js"],
    "evidence_quality": "sufficient", "title_specificity": "explicit",
    "rationale": "The title and duties establish multi-tier product engineering.",
}
_BOT_CARD_HASH = "1019bb4788f074d2c6b693e186506a4b2adcd27a96a0fb66311738320c7dc35c"


def test_card_hash_matches_the_bot_byte_for_byte():
    assert card_hash(_BOT_CARD) == _BOT_CARD_HASH


def test_a_card_written_by_the_bot_is_imported(tmp_path):
    library = OccupationCardLibrary(tmp_path / "cards.db")
    job = _job()
    row = {"_id": "bot-card", **library_keys(job), "input_snapshot": job, "card": _BOT_CARD,
           "card_hash": _BOT_CARD_HASH, "provider": "groq", "model": "gpt"}
    assert library.import_rows([row])["inserted"] == ["bot-card"]
    assert library.lookup(job)["card_hash"] == _BOT_CARD_HASH
