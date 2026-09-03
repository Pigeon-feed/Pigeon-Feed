"""seen_jobs ledger — gap-aware repost dedup via db.dedup_and_ledger (mongomock).

A key seen again WITHIN LEDGER_GAP_DAYS is a continuous repost -> dropped; seen again after a
longer gap is a new hiring cycle -> re-delivered as fresh (framework §9.5).
"""
from datetime import datetime, timezone, timedelta
from tests.conftest import make_job

# ANCHORED TO REAL TIME, NOT A LITERAL DATE -- this was `datetime(2026, 7, 1)` and it became a
# time bomb. `seen_jobs` carries a TTL index on `last_seen` of SEEN_TTL_DAYS (60), mongomock
# enforces it, and every one of these tests writes a ledger row stamped NOW. So the suite
# passed until real time drifted 60 days past the literal, at which point the row these tests
# write is already expired when they read it back: the ledger looks empty, no repost is ever
# detected, and three tests fail with a plain assertion error that says nothing about dates.
#
# Measured: green on 2026-08-29 (59 days past the literal), red on 2026-09-03 (64 days).
#
# The tests reason about RELATIVE offsets (+5d, +21d, +30d), so the anchor only ever needed to
# be recent. Keep it that way -- any literal date here re-arms the bomb.
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _job(dedup_key, source="greenhouse.io"):
    return make_job(_id=dedup_key, dedup_key=dedup_key, source=source)


def test_first_sighting_survives(mock_db):
    survivors, reposts = mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    assert len(survivors) == 1 and reposts == 0


def test_recent_repost_dropped(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    # 5 days later (within the 21-day gap) -> continuous repost -> dropped
    survivors, reposts = mock_db.dedup_and_ledger([_job("k1")], now=NOW + timedelta(days=5))
    assert survivors == [] and reposts == 1


def test_new_cycle_after_gap_survives(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    # 30 days later (> 21-day gap) -> new cycle -> survivor (fresh, not demoted)
    survivors, reposts = mock_db.dedup_and_ledger([_job("k1")], now=NOW + timedelta(days=30))
    assert len(survivors) == 1 and reposts == 0


def test_gap_boundary_at_21_days_is_recent(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    # exactly at the boundary: last_seen == cutoff -> still "recent" -> dropped
    survivors, reposts = mock_db.dedup_and_ledger([_job("k1")], now=NOW + timedelta(days=21))
    assert reposts == 1 and survivors == []


def test_ledger_records_appearances_and_advances_last_seen(mock_db):
    mock_db.dedup_and_ledger([_job("k1")], now=NOW)
    mock_db.dedup_and_ledger([_job("k1")], now=NOW + timedelta(days=30))
    entry = mock_db.seen_jobs.find_one({"_id": "k1"})
    assert entry["repost_count"] == 2
    ls = entry["last_seen"]
    if ls.tzinfo is None:
        ls = ls.replace(tzinfo=timezone.utc)
    assert ls == NOW + timedelta(days=30)


def test_empty_is_noop(mock_db):
    assert mock_db.dedup_and_ledger([], now=NOW) == ([], 0)
