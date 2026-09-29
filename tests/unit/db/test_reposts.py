"""Repost clock -- gap-aware repost dedup via db.dedup_and_ledger.

A key seen again WITHIN LEDGER_GAP_DAYS is a continuous repost -> dropped; seen again after a
longer gap is a new hiring cycle -> re-delivered as fresh (framework §9.5).

The clock used to be the Atlas `seen_jobs` collection. Since 2026-09-30 it is one column on the
SQLite listing-memory row (`delivery_eligible_at`), because `seen_jobs` had become keyed by the
same source_listing_key and this was the only field anything read.

`NOW` stays relative to the wall clock out of caution (a mongomock TTL once made this file a
time bomb). The SQLite store compares against the `now` it is given, not the wall clock.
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
    assert Config.SOURCE_LISTING_TTL_DAYS > Config.LEDGER_GAP_DAYS


def _clock(db, key, now):
    return db.listings.delivery_eligible_at([key], now=now).get(key)


def test_ledger_advances_the_delivery_clock(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    assert _clock(mock_db, "k1", NOW) == NOW
    later = NOW + timedelta(days=46)
    mock_db.dedup_and_ledger([_job("k1", published_time=later)], now=later)
    assert _clock(mock_db, "k1", later) == later


def test_stale_ats_observation_does_not_suppress_later_fresh_aggregator(mock_db):
    stale = _job(
        "same-opening", "greenhouse.io", published_time=NOW - timedelta(days=3)
    )
    survivors, reposts = mock_db.dedup_and_ledger([stale], now=NOW)
    assert len(survivors) == 1 and reposts == 0
    assert _clock(mock_db, "same-opening", NOW) is None

    later = NOW + timedelta(hours=2)
    fresh_aggregator = _job(
        "same-opening", "linkedin.com", published_time=later - timedelta(hours=1)
    )
    survivors, reposts = mock_db.dedup_and_ledger([fresh_aggregator], now=later)
    assert len(survivors) == 1 and reposts == 0
    assert _clock(mock_db, "same-opening", later) == later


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
    assert _clock(mock_db, "k1", NOW) is None

    mock_db.record_seen_jobs(survivors, now=NOW)
    assert _clock(mock_db, "k1", NOW) == NOW


def test_delivery_clock_is_forgotten_after_the_listing_ttl(mock_db):
    """The clock lives on the listing row, which a processed listing keeps for
    SOURCE_LISTING_TTL_DAYS after it was last seen -- above the 45-day gap it is read up to."""
    mock_db.record_seen_jobs([_job("k1")], now=NOW)
    inside = NOW + timedelta(days=Config.SOURCE_LISTING_TTL_DAYS) - timedelta(seconds=1)
    after = NOW + timedelta(days=Config.SOURCE_LISTING_TTL_DAYS)
    assert _clock(mock_db, "k1", inside) == NOW
    assert _clock(mock_db, "k1", after) is None
    assert Config.SOURCE_LISTING_TTL_DAYS > Config.LEDGER_GAP_DAYS


def test_ledger_write_failure_is_best_effort(mock_db, mocker):
    """A failed clock write must not fail the pipeline (it can cost one duplicate, not a job)."""
    mocker.patch.object(mock_db.listings, "record_delivery_eligible",
                        side_effect=RuntimeError("disk full"))
    mock_db.record_seen_jobs([_job("k1")], now=NOW)
