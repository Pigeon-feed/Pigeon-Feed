"""seen_jobs ledger — gap-aware repost dedup via db.dedup_and_ledger (mongomock).

A key seen again WITHIN LEDGER_GAP_DAYS is a continuous repost -> dropped; seen again after a
longer gap is a new hiring cycle -> re-delivered as fresh (framework §9.5).

`NOW` MUST BE RELATIVE TO THE WALL CLOCK. It was `datetime(2026, 7, 1)` and that made this file
a TIME BOMB: `seen_jobs` carries a TTL index on `last_seen` set to `SEEN_TTL_DAYS` (60), and
mongomock applies TTL expiry on read. So every ledger row these tests wrote was born already
expired once real time passed 2026-08-30 -- written, reported as upserted, and then invisible to
the very next `find`. Three tests started failing on that date with nothing having changed in
the code, and the symptom (`update_one` returning `upserted_id` while `count_documents` stayed
0) points nowhere near the cause.

Production was never affected: there `last_seen` is `datetime.now()`, so a row is never stale at
the moment it is written. Verified 2026-09-04 against prod -- 113,868 ledger rows, 48,764 of
them with `repost_count > 1`, i.e. the ledger has been dropping reposts exactly as designed.

Anchor to `now()` and offset FORWARD only, so no row this file writes can be older than the TTL.
"""
from datetime import datetime, timezone, timedelta
from tests.conftest import make_job
from src.config import Config

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _job(dedup_key, source="greenhouse.io", *, published_time=NOW, delivered=False):
    return make_job(
        _id=dedup_key, dedup_key=dedup_key, source=source,
        published_time=published_time, delivered=delivered,
    )


def test_first_sighting_survives(mock_db):
    survivors, reposts = mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    assert len(survivors) == 1 and reposts == 0


def test_recent_repost_dropped(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    # 5 days later (within the 45-day source-activity gap) -> continuous repost -> dropped
    survivors, reposts = mock_db.dedup_and_ledger([
        _job("k1", published_time=NOW + timedelta(days=5))
    ], now=NOW + timedelta(days=5))
    assert survivors == [] and reposts == 1


def test_new_cycle_after_gap_survives(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    # 46 days later (> 45-day gap) -> new cycle -> survivor (fresh, not demoted)
    survivors, reposts = mock_db.dedup_and_ledger([
        _job("k1", published_time=NOW + timedelta(days=46))
    ], now=NOW + timedelta(days=46))
    assert len(survivors) == 1 and reposts == 0


def test_new_cycle_starts_only_after_strict_45_day_boundary(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    later = NOW + timedelta(days=45, seconds=1)
    survivors, reposts = mock_db.dedup_and_ledger([
        _job("k1", published_time=later)
    ], now=later)
    assert len(survivors) == 1 and reposts == 0


def test_gap_boundary_at_45_days_is_recent(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    # exactly at the boundary: last_seen == cutoff -> still "recent" -> dropped
    survivors, reposts = mock_db.dedup_and_ledger([
        _job("k1", published_time=NOW + timedelta(days=45))
    ], now=NOW + timedelta(days=45))
    assert reposts == 1 and survivors == []


def test_cleanup_ttl_has_headroom_beyond_delivery_gap():
    assert Config.LEDGER_GAP_DAYS == 45
    assert Config.SEEN_TTL_DAYS > Config.LEDGER_GAP_DAYS


def test_ledger_records_appearances_and_advances_last_seen(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    mock_db.dedup_and_ledger([
        _job("k1", published_time=NOW + timedelta(days=46))
    ], now=NOW + timedelta(days=46))
    entry = mock_db.seen_jobs.find_one({"_id": "k1"})
    assert entry["repost_count"] == 2
    ls = entry["last_seen"]
    if ls.tzinfo is None:
        ls = ls.replace(tzinfo=timezone.utc)
    assert ls == NOW + timedelta(days=46)


def test_stale_ats_observation_does_not_suppress_later_fresh_aggregator(mock_db):
    stale = _job(
        "same-opening", "greenhouse.io", published_time=NOW - timedelta(days=3)
    )
    survivors, reposts = mock_db.dedup_and_ledger([stale], now=NOW)
    assert len(survivors) == 1 and reposts == 0
    ledger = mock_db.seen_jobs.find_one({"_id": "same-opening"})
    assert ledger.get("last_delivery_eligible_at") is None

    later = NOW + timedelta(hours=2)
    fresh_aggregator = _job(
        "same-opening", "linkedin.com", published_time=later - timedelta(hours=1)
    )
    survivors, reposts = mock_db.dedup_and_ledger([fresh_aggregator], now=later)
    assert len(survivors) == 1 and reposts == 0
    ledger = mock_db.seen_jobs.find_one({"_id": "same-opening"})
    assert ledger.get("last_delivery_eligible_at") is not None


def test_stale_ats_cannot_beat_fresh_aggregator_within_same_batch(mock_db):
    stale_ats = _job(
        "same-opening", "lever.co", published_time=NOW - timedelta(days=4)
    )
    fresh_aggregator = _job(
        "same-opening", "indeed.com", published_time=NOW - timedelta(hours=1)
    )
    survivors, reposts = mock_db.dedup_and_ledger(
        [stale_ats, fresh_aggregator], now=NOW
    )
    assert len(survivors) == 1 and reposts == 0
    assert survivors[0].source == "indeed.com"


def test_ingest_only_sighting_does_not_suppress_deliverable_copy(mock_db):
    mock_db.dedup_and_ledger([_job("k1", delivered=True)], now=NOW)
    later = NOW + timedelta(hours=1)
    survivors, reposts = mock_db.dedup_and_ledger([
        _job("k1", "linkedin.com", published_time=later, delivered=False)
    ], now=later)
    assert len(survivors) == 1 and reposts == 0


def test_empty_is_noop(mock_db):
    assert mock_db.dedup_and_ledger([], now=NOW) == ([], 0)


def test_ledger_can_be_deferred_until_job_write_commits(mock_db):
    survivors, reposts = mock_db.dedup_and_ledger([_job("k1")], now=NOW, record=False)
    assert len(survivors) == 1 and reposts == 0
    assert mock_db.seen_jobs.find_one({"_id": "k1"}) is None

    mock_db.record_seen_jobs(survivors, now=NOW)
    assert mock_db.seen_jobs.find_one({"_id": "k1"}) is not None


def test_source_listing_memory_expires_after_the_repost_gap():
    """source_listings had no expiry (2026-09-29: ~114 MB/day on a 512 MB tier). The rows are read
    up to LEDGER_GAP_DAYS, so the expiry must stay above it."""
    import mongomock
    from unittest.mock import patch
    from src.database.db import Database
    Database._instance = None
    with patch("src.database.db.MongoClient", mongomock.MongoClient):
        db = Database()
    ttl = db.db["source_listings"].index_information()["source_listings_ttl"]
    assert ttl["expireAfterSeconds"] == Config.SOURCE_LISTING_TTL_DAYS * 86400 == 60 * 86400
    assert Config.SOURCE_LISTING_TTL_DAYS > Config.LEDGER_GAP_DAYS
