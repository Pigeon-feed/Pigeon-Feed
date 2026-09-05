"""seen_jobs ledger — gap-aware repost dedup via db.dedup_and_ledger (mongomock).

A key seen again WITHIN LEDGER_GAP_DAYS is a continuous repost -> dropped; seen again after a
longer gap is a new hiring cycle -> re-delivered as fresh (framework §9.5).
"""
from datetime import datetime, timezone, timedelta
from tests.conftest import make_job

# ANCHORED TO TODAY, not hardcoded, and that is load-bearing.
#
# `seen_jobs` carries a real TTL index on `last_seen` (SEEN_TTL_DAYS = 60), and mongomock
# honours it. A fixed date is therefore a time bomb: these tests passed when they were written
# and began failing the day real-world time moved past that date + 60 days, because the ledger
# entry was evicted the instant it was written and the second call read an empty ledger. Three
# of them had been red since 2026-08-30 for exactly that reason, saying nothing about the code.
#
# Every offset below is into the FUTURE from this anchor, so nothing under test can age out.
NOW = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)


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
