"""SQLite listing memory (2026-09-30): the former Atlas `source_listings` + `seen_jobs`.

These pin the behaviour the move must keep (age laundering, gap episodes, detail skipping,
expiry that never resurrects an old row) and the two behaviours it deliberately changes:

  * slim rows for listings that were never stored, forgotten after 7 days unseen;
  * a listing whose first attempt did not finish (detail path, failed write) is still NEW. It
    used to become a "material_revision" of a job that did not exist and was never stored:
    849 LinkedIn / SmartRecruiters / Greenhouse / Workday listings on 2026-09-29 alone.
"""
import hashlib
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import mongomock
import pytest

from src.config import Config
from src.database.listing_memory import ListingMemory, _blob, _unblob
from src.pipeline.identity import derive
from src.pipeline.pipeline import ingest
from tests.conftest import set_listing_rows

NOW = datetime(2026, 9, 30, 6, 0, tzinfo=timezone.utc)
KEY = hashlib.sha256(b"lever.co:le:acme:1").hexdigest()


def _stub(key=KEY, fp="fp-a", *, fresh=True, eligible=True, **extra):
    stub = {
        "observation_key": key, "source": "lever.co", "source_listing_key": key,
        "identity_status": "resolved",
        "india_eligibility": "eligible" if eligible else "ineligible",
        "freshness_decision": "fresh" if fresh else "stale",
        "summary_fingerprint": fp, "delivery_identity": f"listing:{key}",
        "opening_id": None, "campaign_episode_id": None,
        "raw_title": "Backend Engineer", "raw_location": "Pune", "raw_url": "https://x/1",
    }
    stub.update(extra)
    return stub


def _processed(store, key=KEY, fp="fp-a", now=NOW, decision="new"):
    store.mark_processed([SimpleNamespace(source_listing_key=key, summary_fingerprint=fp,
                                          listing_decision=decision)], now=now)


@pytest.fixture
def store():
    return ListingMemory(":memory:")


# ------------------------------------------------------------------ encoding
def test_hex_keys_are_stored_as_32_bytes_and_round_trip():
    assert len(_blob(KEY)) == 32 and _unblob(_blob(KEY)) == KEY
    for text in ("lever:acme:1", "k1", "g" * 64, "A" * 64, "", "\x00" + "a" * 31):
        assert _unblob(_blob(text)) == text
    assert _blob(None) is None


def test_digests_starting_with_a_zero_byte_round_trip(store):
    """1 in 256 sha256 digests start with 0x00. The first encoding mistook them for text and
    crashed the whole classify batch (found replaying production rows, 2026-09-30)."""
    zero_key = "00" + "ab" * 31
    zero_fp = "00f7" + "cd" * 30
    assert _unblob(_blob(zero_key)) == zero_key and _unblob(_blob(zero_fp)) == zero_fp
    store.classify_listing_stubs([_stub(zero_key, zero_fp)], now=NOW)
    _processed(store, zero_key, zero_fp)
    assert store.classify_listing_stubs([_stub(zero_key, zero_fp)], now=NOW)[zero_key] == \
        "unchanged"
    assert store.row(zero_key)["processed_fp"] == zero_fp
    zero_hash = bytes.fromhex("00" + "ab" * 15)                 # archive hashes are raw bytes
    store.archive_remember([zero_hash], now=NOW)
    assert store.archive_unseen([zero_hash], now=NOW) == set()


# ------------------------------------------------------------------ slim rejected rows
def test_a_rejected_listing_keeps_only_a_slim_row_for_seven_days(store):
    assert store.classify_listing_stubs([_stub(fresh=False)], now=NOW)[KEY] == "stale"
    row = store.row(KEY)
    assert row["rejected"] == 1 and row["last_decision"] == "stale"
    assert row["material"] is None and row["delivery_identity"] is None
    assert row["expires"] == NOW + timedelta(days=Config.LISTING_UNPROCESSED_TTL_DAYS)


def test_age_laundering_a_stale_listing_that_turns_fresh_is_not_new(store):
    store.classify_listing_stubs([_stub(fresh=False)], now=NOW)
    later = NOW + timedelta(days=3)
    assert store.classify_listing_stubs([_stub()], now=later)[KEY] == "material_revision"


def test_a_rejected_listing_unseen_for_seven_days_is_forgotten(store):
    store.classify_listing_stubs([_stub(fresh=False)], now=NOW)
    later = NOW + timedelta(days=Config.LISTING_UNPROCESSED_TTL_DAYS)
    assert store.classify_listing_stubs([_stub()], now=later)[KEY] == "new"


def test_a_processed_listing_seen_stale_keeps_its_full_row(store):
    store.classify_listing_stubs([_stub()], now=NOW)
    _processed(store)
    store.classify_listing_stubs([_stub(fresh=False)], now=NOW + timedelta(days=2))
    row = store.row(KEY)
    assert row["rejected"] == 0 and row["material"]
    assert row["expires"] == NOW + timedelta(days=2 + Config.SOURCE_LISTING_TTL_DAYS)


# ------------------------------------------------------------------ the unfinished-row fix
def test_detail_path_row_then_ingest_is_new_not_a_revision(store):
    """The 2026-09-29 production bug: filter_detail_candidates wrote the row first."""
    assert store.filter_detail_candidates(
        [{"source_listing_key": KEY, "raw_title": "Backend Engineer"}], now=NOW) == {KEY}
    assert store.classify_listing_stubs([_stub()], now=NOW)[KEY] == "new"


def test_a_failed_job_write_is_retried_as_new(store):
    assert store.classify_listing_stubs([_stub()], now=NOW)[KEY] == "new"
    # add_jobs failed: no mark_processed. The next poll must try again.
    assert store.classify_listing_stubs([_stub()], now=NOW + timedelta(hours=1))[KEY] == "new"


def test_pipeline_stores_a_detail_path_listing(mock_db):
    """End to end through ingest: the listing the detail path saw first is written."""
    from tests.unit.pipeline.test_listing_episode_delivery import _job
    raw = _job(published=NOW - timedelta(hours=1))
    key = derive(raw).source_listing_key
    mock_db.filter_detail_candidates([{"source_listing_key": key,
                                       "raw_title": raw.title}], now=NOW)
    stats = ingest([raw], db=mock_db, now=NOW, deliverable=False, retention_days=100)
    assert stats["written"] == 1
    assert mock_db.listings.row(key)["processed_at"] == NOW


# ------------------------------------------------------------------ unchanged behaviour
def test_unchanged_revision_and_gap_episode(store):
    store.classify_listing_stubs([_stub()], now=NOW)
    _processed(store)
    assert store.classify_listing_stubs([_stub()], now=NOW)[KEY] == "unchanged"
    assert store.classify_listing_stubs([_stub(fp="fp-b")], now=NOW)[KEY] == \
        "material_revision"
    back = NOW + timedelta(days=Config.LEDGER_GAP_DAYS, seconds=1)
    assert store.classify_listing_stubs([_stub()], now=back)[KEY] == "new_episode"
    assert (store.row(KEY)["pending_episode"] or "").startswith("episode:")


def test_expired_processed_row_is_not_resurrected(store):
    store.classify_listing_stubs([_stub()], now=NOW)
    _processed(store)
    gone = NOW + timedelta(days=Config.SOURCE_LISTING_TTL_DAYS)
    assert store.classify_listing_stubs([_stub()], now=gone)[KEY] == "new"
    row = store.row(KEY)
    assert row["processed_at"] is None and row["first_observed"] == gone


def test_sightings_extend_a_processed_row(store):
    store.classify_listing_stubs([_stub()], now=NOW)
    _processed(store)
    later = NOW + timedelta(days=50)
    store.classify_listing_stubs([_stub()], now=later)
    assert store.row(KEY)["expires"] == later + timedelta(days=Config.SOURCE_LISTING_TTL_DAYS)


def test_episode_claim_has_exactly_one_winner(store):
    store.classify_listing_stubs([_stub()], now=NOW)
    _processed(store)
    set_listing_rows(SimpleNamespace(listings=store), KEY, pending_episode="episode:x")
    wins, barrier = [], threading.Barrier(8)

    def claim():
        barrier.wait()
        wins.append(store.claim_episode(KEY, "episode:x", now=NOW))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert wins.count(True) == 1
    assert store.finalize_episode(KEY, "episode:x", "fp-c", now=NOW) is True
    assert store.finalize_episode(KEY, "episode:x", "fp-c", now=NOW) is False
    row = store.row(KEY)
    assert row["active_episode"] == "episode:x" and row["pending_episode"] is None
    assert row["episode_number"] == 2 and row["processed_fp"] == "fp-c"


# ------------------------------------------------------------------ housekeeping
def test_purge_deletes_only_expired_rows_in_both_tables(store):
    store.classify_listing_stubs([_stub(fresh=False)], now=NOW)          # expires in 7 days
    store.classify_listing_stubs([_stub("k-live")], now=NOW)
    _processed(store, "k-live")                                          # expires in 60 days
    store.archive_remember([b"h" * 16], now=NOW)                         # expires in 14 days
    assert store.purge_expired(now=NOW + timedelta(days=8)) == 1
    assert store.row(KEY) is None and store.row("k-live") is not None
    assert store.stats()["archive_rows"] == 1
    assert store.purge_expired(now=NOW + timedelta(days=Config.ARCHIVE_DEDUP_DAYS)) == 1
    assert store.stats()["archive_rows"] == 0
    assert store.archive_unseen([b"h" * 16], now=NOW) == {b"h" * 16}


def test_purge_works_in_small_batches(store):
    for n in range(25):
        store.classify_listing_stubs([_stub(f"k{n}", fresh=False)], now=NOW)
    assert store.purge_expired(now=NOW + timedelta(days=8), batch=4) == 25
    assert store.count() == 0


def test_archive_hashes_are_unseen_until_remembered(store):
    """The check is read-only: a row is remembered only AFTER its archive write succeeded, so a
    failed write is offered again instead of being skipped."""
    one, two = b"1" * 16, b"2" * 16
    assert store.archive_unseen([one, two, one], now=NOW) == {one, two}
    assert store.archive_unseen([one, two], now=NOW) == {one, two}
    store.archive_remember([one], now=NOW)
    assert store.archive_unseen([one, two], now=NOW) == {two}
    assert store.archive_unseen([], now=NOW) == set()


def test_an_archive_hash_is_forgotten_after_the_dedup_window(store):
    """After ARCHIVE_DEDUP_DAYS the same content is stored again. A hash seen again inside the
    window does NOT extend it: only a real archive write calls archive_remember."""
    one = b"1" * 16
    store.archive_remember([one], now=NOW)
    last_day = NOW + timedelta(days=Config.ARCHIVE_DEDUP_DAYS) - timedelta(minutes=1)
    assert store.archive_unseen([one], now=last_day) == set()
    assert store.archive_unseen([one], now=last_day + timedelta(minutes=2)) == {one}


def test_the_archive_check_handles_more_hashes_than_one_query_holds(store):
    hashes = [n.to_bytes(16, "big") for n in range(2500)]
    store.archive_remember(hashes[:2000], now=NOW)
    assert store.archive_unseen(hashes, now=NOW) == set(hashes[2000:])


def test_the_old_archive_table_is_dropped_on_open(tmp_path):
    """archive_seen (listing key -> fingerprint) was replaced by archive_hashes on 2026-10-02."""
    import sqlite3
    path = tmp_path / "listings.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE archive_seen (key BLOB PRIMARY KEY, fp BLOB, expires INTEGER)")
    old.execute("INSERT INTO archive_seen VALUES (x'01', x'02', 1)")
    old.commit()
    old.close()
    opened = ListingMemory(path)
    tables = {row[0] for row in opened._conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "archive_seen" not in tables and "archive_hashes" in tables
    opened._conn.close()


def test_the_file_survives_a_reopen_and_backs_up(tmp_path):
    path = tmp_path / "listings.db"
    first = ListingMemory(path)
    first.classify_listing_stubs([_stub()], now=NOW)
    _processed(first)
    first._conn.close()
    again = ListingMemory(path)
    assert again.classify_listing_stubs([_stub()], now=NOW)[KEY] == "unchanged"
    copy = again.backup_to(tmp_path / "backup" / "copy.db")
    with sqlite3.connect(copy) as conn:
        assert conn.execute("SELECT COUNT(*) FROM listing_memory").fetchone()[0] == 1
    again._conn.close()


# ------------------------------------------------------------------ one-time import
def _mongo():
    db = mongomock.MongoClient()["content_pipeline"]
    return db["source_listings"], db["seen_jobs"]


def test_import_copies_processed_rejected_and_unfinished_rows(store):
    listings, seen = _mongo()
    processed_key = KEY
    rejected_key = hashlib.sha256(b"rejected").hexdigest()
    victim_key = hashlib.sha256(b"victim").hexdigest()
    old_key = hashlib.sha256(b"old").hexdigest()
    listings.insert_many([
        {"source_listing_key": processed_key, "source": "lever.co",
         "first_observed_at": NOW - timedelta(days=1), "last_observed_at": NOW,
         "last_processed_at": NOW, "last_processing_fingerprint": "f" * 64,
         "last_decision": "unchanged", "raw_title": "Backend Engineer",
         "delivery_identity": f"listing:{processed_key}", "revision_history": [{"x": 1}]},
        {"source_listing_key": rejected_key, "last_observed_at": NOW,
         "last_decision": "stale"},
        # The 849: never processed, but not rejected either -> must come back as new.
        {"source_listing_key": victim_key, "last_observed_at": NOW,
         "last_decision": "material_revision"},
        {"source_listing_key": old_key, "last_observed_at": NOW - timedelta(days=30),
         "last_decision": "stale"},                                     # already past 7 days
    ])
    seen.insert_many([
        {"_id": processed_key, "last_delivery_eligible_at": NOW - timedelta(hours=2)},
        {"_id": "4f7afddb63e6733fafa61c34713645a2",                    # legacy fuzzy key
         "last_delivery_eligible_at": NOW},
    ])
    assert store.import_from_mongo(listings, seen, now=NOW, pause_s=0) == 3
    assert store.classify_listing_stubs([_stub(processed_key, "f" * 64)], now=NOW)[
        processed_key] == "unchanged"
    assert store.classify_listing_stubs([_stub(rejected_key)], now=NOW)[rejected_key] == \
        "material_revision"
    assert store.classify_listing_stubs([_stub(victim_key)], now=NOW)[victim_key] == "new"
    assert store.row(old_key) is None
    assert store.delivery_eligible_at([processed_key], now=NOW)[processed_key] == \
        NOW - timedelta(hours=2)
    assert store.count() == 3
    # Done once: a second call is a no-op even if Mongo still has rows.
    assert store.import_from_mongo(listings, seen, now=NOW, pause_s=0) == 0


def test_import_never_overwrites_a_live_row(store):
    listings, seen = _mongo()
    store.classify_listing_stubs([_stub()], now=NOW)
    _processed(store, fp="fp-live")
    listings.insert_one({"source_listing_key": KEY, "last_observed_at": NOW,
                         "last_decision": "stale"})
    store.import_from_mongo(listings, seen, now=NOW, pause_s=0)
    assert store.row(KEY)["processed_fp"] == "fp-live"


def test_database_import_thread_is_fail_open(mock_db, mocker):
    mocker.patch.object(mock_db.listings, "import_from_mongo",
                        side_effect=RuntimeError("atlas down"))
    thread = mock_db.start_listing_memory_import()
    thread.join(timeout=10)
    assert not thread.is_alive()
    mock_db.listings.set_meta("mongo_import_done", "yes")
    assert mock_db.start_listing_memory_import() is None



# ------------------------------------------------------------------ measurement (2026-10-01)
def test_store_operations_are_timed():
    from src import metrics
    store = ListingMemory(":memory:")
    counter = metrics.sqlite_ops.labels(store="listing_memory", op="classify")
    before = counter._value.get()
    store.classify_listing_stubs([_stub()], now=NOW)
    assert counter._value.get() == before + 1


# ------------------------------------------------------------------ WAL size limit
def test_the_wal_file_is_cut_back_to_the_size_limit_after_a_checkpoint(tmp_path, monkeypatch):
    """The WAL file keeps the largest size it ever reached. With journal_size_limit SQLite cuts
    it back after one of its own checkpoints. Nothing forces a checkpoint: the purge does not
    (it would hold the ingest lock, and wait for the daily backup's read for up to 30 s)."""
    limit = 32 * 1024
    monkeypatch.setattr("src.database.listing_memory.WAL_SIZE_LIMIT_BYTES", limit)
    store = ListingMemory(tmp_path / "listings.db")
    assert store._conn.execute("PRAGMA journal_size_limit").fetchone()[0] == limit
    store.classify_listing_stubs([_stub(f"k{n}", fresh=False) for n in range(2000)], now=NOW)
    wal = tmp_path / "listings.db-wal"
    grown = wal.stat().st_size
    assert grown > limit                                 # the writes are in the WAL
    store.purge_expired(now=NOW)
    assert wal.stat().st_size == grown                   # the purge leaves the WAL alone
    store._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")      # what SQLite does by itself
    store.classify_listing_stubs([_stub("one-more", fresh=False)], now=NOW)
    assert wal.stat().st_size <= limit                   # cut back on the next write
    assert store.count() == 2001                         # nothing lost
    store._conn.close()
