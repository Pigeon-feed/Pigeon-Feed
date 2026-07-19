"""Unit tests for the SQLite board registry (temp-file DB + mongomock catalog)."""
import time
from datetime import datetime, timezone, timedelta

import mongomock
import pytest

from src.config import Config
from src.registry import db as rdb
from src.registry import boards


@pytest.fixture
def reg(tmp_path, monkeypatch):
    """Point the registry at a fresh temp SQLite file per test."""
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"))
    rdb.reset()
    yield
    rdb.reset()


def _catalog(docs):
    col = mongomock.MongoClient()["content_pipeline"]["ats_boards"]
    if docs:
        col.insert_many(docs)
    return col


def _ats_doc(_id, has_india=True, is_active=True, checked_days_ago=1):
    return {"_id": _id, "ats": _id.split(":")[0], "slug": _id.split(":")[1],
            "company_name": _id.split(":")[1].title(), "board_url": f"https://x/{_id}",
            "total_count": 10, "india_count": 3 if has_india else 0, "has_india": has_india,
            "is_blocked": False, "is_active": is_active,
            "last_checked_at": datetime.now(timezone.utc) - timedelta(days=checked_days_ago)}


# ---------------------------------------------------------------- bootstrap
def test_bootstrap_populates_when_empty(reg):
    col = _catalog([_ats_doc("gh:stripe"), _ats_doc("lv:acme", has_india=False),
                    _ats_doc("as:dead", is_active=False)])
    n = boards.bootstrap_from_mongo("ats", col)
    assert n == 3
    assert boards.count_boards("ats") == 3


def test_bootstrap_is_idempotent_and_never_clobbers(reg):
    col = _catalog([_ats_doc("gh:stripe")])
    assert boards.bootstrap_from_mongo("ats", col) == 1
    # a later catalog with MORE boards must NOT re-seed (would clobber polling state)
    col.insert_one(_ats_doc("lv:new"))
    assert boards.bootstrap_from_mongo("ats", col) == 0
    assert boards.count_boards("ats") == 1


def test_bootstrap_maps_polling_state(reg):
    col = _catalog([_ats_doc("gh:stripe", has_india=True, checked_days_ago=3),
                    _ats_doc("lv:acme", has_india=False)])
    boards.bootstrap_from_mongo("ats", col)
    conn = rdb.connect()
    stripe = dict(conn.execute("SELECT * FROM ats_boards WHERE id='gh:stripe'").fetchone())
    assert stripe["has_india"] == 1
    assert stripe["last_india_seen"] is not None      # seeded from last_checked_at
    assert stripe["poll_tier"] == "new"               # bootstrap seeds probation; the first scrape sets the HPS queue
    assert stripe["source"] == "migrated"
    acme = dict(conn.execute("SELECT * FROM ats_boards WHERE id='lv:acme'").fetchone())
    assert acme["last_india_seen"] is None            # no India in the catalog
    assert acme["poll_tier"] == "dormant"             # Mongo saw no India -> rare re-check, not probation


def test_bootstrap_empty_catalog_noop(reg):
    assert boards.bootstrap_from_mongo("ats", _catalog([])) == 0


# ---------------------------------------------------------------- due-board reads
def test_get_due_respects_now_cap_and_order(reg):
    boards.bootstrap_from_mongo("ats", _catalog(
        [_ats_doc("gh:a"), _ats_doc("gh:b"), _ats_doc("gh:c")]))
    # bootstrap schedules first poll within the tier window (future); advance now past it
    future = int(time.time()) + 400 * 3600
    due = boards.get_due_boards("ats", limit=2, now=future)
    assert len(due) == 2                                          # cap honored
    nps = [b["next_poll_at"] for b in boards.get_due_boards("ats", limit=10, now=future)]
    assert nps == sorted(nps)                                     # soonest-due first


def test_inactive_boards_not_returned(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("as:dead", is_active=False)]))
    future = int(time.time()) + 400 * 3600
    assert boards.get_due_boards("ats", limit=10, now=future) == []


# ---------------------------------------------------------------- result writes
def test_record_results_updates_state(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:stripe", has_india=False)]))
    future = int(time.time()) + 400 * 3600
    board = boards.get_due_boards("ats", limit=1, now=future)[0]
    written = boards.record_board_results(
        "ats", [{"board": board, "india_count": 5, "total": 12, "ok": True}], now=future)
    assert written == 1
    row = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='gh:stripe'").fetchone())
    assert row["poll_tier"] == "slow"                            # HPS 2 (velocity 1, no prior hiring window) -> slow
    assert row["last_india_seen"] == future
    assert row["india_count"] == 5
    assert row["next_poll_at"] > future                          # rescheduled forward


def test_record_results_empty_is_noop(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:stripe")]))
    assert boards.record_board_results("ats", [], now=int(time.time())) == 0


# ---------------------------------------------------------------- BigQuery upsert
def test_upsert_seed_inserts_new_and_preserves_existing(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:stripe", checked_days_ago=3)]))
    before = dict(rdb.connect().execute(
        "SELECT poll_tier, last_india_seen FROM ats_boards WHERE id='gh:stripe'").fetchone())
    res = boards.upsert_seed("ats", [
        {"id": "gh:stripe", "ats": "greenhouse", "slug": "stripe", "company_name": "Stripe Inc"},
        {"id": "lv:brandnew", "ats": "lever", "slug": "brandnew", "has_india": True},
    ])
    assert res == {"new": 1, "updated": 1}
    after = dict(rdb.connect().execute(
        "SELECT poll_tier, last_india_seen, company_name, source FROM ats_boards WHERE id='gh:stripe'").fetchone())
    assert after["poll_tier"] == before["poll_tier"]             # polling state preserved
    assert after["last_india_seen"] == before["last_india_seen"]
    assert after["company_name"] == "Stripe Inc"                 # identity refreshed
    assert after["source"] == "bigquery"
    new = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='lv:brandnew'").fetchone())
    assert new["poll_tier"] == "new" and new["is_active"] == 1


def test_upsert_seed_reactivates_dead_board(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("as:dead", is_active=False)]))
    boards.upsert_seed("ats", [{"id": "as:dead", "ats": "ashby", "slug": "dead"}])
    row = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='as:dead'").fetchone())
    assert row["is_active"] == 1
    assert row["consecutive_failures"] == 0


# ---------------------------------------------------------------- reconcile (auto Mongo -> SQLite sync)
def test_reconcile_noop_when_catalog_unchanged(reg):
    col = _catalog([_ats_doc("gh:a"), _ats_doc("gh:b")])
    boards.bootstrap_from_mongo("ats", col)            # sets the baseline fingerprint
    res = boards.reconcile_from_mongo("ats", col)      # nothing changed -> cheap no-op
    assert res["changed"] is False
    assert res["added"] == 0 and res["retired"] == 0


def test_reconcile_adds_new_boards_as_probation(reg):
    col = _catalog([_ats_doc("gh:a")])
    boards.bootstrap_from_mongo("ats", col)
    col.insert_one(_ats_doc("lv:brandnew", has_india=False))   # BigQuery-style new discovery
    res = boards.reconcile_from_mongo("ats", col)
    assert res["changed"] is True and res["added"] == 1
    assert boards.count_boards("ats") == 2
    row = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='lv:brandnew'").fetchone())
    assert row["poll_tier"] == "new"     # a freshly discovered board is probed, not dormant
    assert row["is_active"] == 1


def test_reconcile_retires_dropped_boards(reg):
    col = _catalog([_ats_doc("gh:a"), _ats_doc("gh:b"), _ats_doc("gh:c")])
    boards.bootstrap_from_mongo("ats", col)
    col.delete_one({"_id": "gh:c"})       # company left the ATS -> gone from the catalog
    res = boards.reconcile_from_mongo("ats", col)
    assert res["changed"] is True and res["retired"] == 1
    row = dict(rdb.connect().execute(
        "SELECT is_active, last_status FROM ats_boards WHERE id='gh:c'").fetchone())
    assert row["is_active"] == 0 and row["last_status"] == "retired"


def test_reconcile_guards_against_truncated_catalog(reg):
    col = _catalog([_ats_doc(f"gh:{i}") for i in range(10)])
    boards.bootstrap_from_mongo("ats", col)
    col.delete_many({"_id": {"$ne": "gh:0"}})   # a half-written import: only 1 of 10 remain
    res = boards.reconcile_from_mongo("ats", col)
    assert res["retired"] == 0                  # guard refuses to nuke the registry
    active = rdb.connect().execute("SELECT COUNT(*) FROM ats_boards WHERE is_active=1").fetchone()[0]
    assert active == 10


# ---------------------------------------------------------------- misc
def test_unknown_kind_raises(reg):
    with pytest.raises(ValueError):
        boards.count_boards("nonsense")
