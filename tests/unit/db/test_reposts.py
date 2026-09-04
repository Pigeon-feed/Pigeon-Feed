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


def _job(dedup_key, source="greenhouse.io", published=...):
    kw = {} if published is ... else {"published_time": published}
    return make_job(_id=dedup_key, dedup_key=dedup_key, source=source, **kw)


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


class TestDatelessDoesNotBlockDeliverable:
    """`dedup_key` is company+title, deliberately cross-board, so the same posting from a
    dateless platform (tk, hb — they publish no posting date at all) and from a dated one share
    a key. Measured 2026-09-04: with a plain last_seen check the dateless row claimed the key
    and the SAME job arriving from LinkedIn a day later WITH a date was dropped as a repost.

    That made a corpus-only platform actively COST deliveries rather than merely not make them,
    which is the whole reason these tests exist. The rescue is deliberately narrow — the three
    tests after the first one are what keep it narrow.
    """

    def test_a_dated_row_survives_a_dateless_claim(self, mock_db):
        mock_db.dedup_and_ledger([_job("k1", source="hire.trakstar.com", published=None)],
                                 now=NOW)
        survivors, reposts = mock_db.dedup_and_ledger(
            [_job("k1", source="linkedin.com", published=NOW + timedelta(days=1))],
            now=NOW + timedelta(days=1))
        assert len(survivors) == 1 and reposts == 0

    def test_the_override_happens_once_not_every_run(self, mock_db):
        """`dateless` is rewritten on every record, not $setOnInsert — otherwise the key stays
        flagged and EVERY later dated copy overrides it, delivering the same job repeatedly."""
        mock_db.dedup_and_ledger([_job("k1", source="hire.trakstar.com", published=None)],
                                 now=NOW)
        mock_db.dedup_and_ledger([_job("k1", source="linkedin.com",
                                       published=NOW + timedelta(days=1))],
                                 now=NOW + timedelta(days=1))
        survivors, reposts = mock_db.dedup_and_ledger(
            [_job("k1", source="naukri.com", published=NOW + timedelta(days=2))],
            now=NOW + timedelta(days=2))
        assert survivors == [] and reposts == 1

    def test_a_dated_row_still_suppresses_a_later_dateless_one(self, mock_db):
        """Nothing is lost by dropping it — it could never have been delivered."""
        mock_db.dedup_and_ledger([_job("k1", source="linkedin.com", published=NOW)], now=NOW)
        survivors, reposts = mock_db.dedup_and_ledger(
            [_job("k1", source="hire.trakstar.com", published=None)],
            now=NOW + timedelta(days=1))
        assert survivors == [] and reposts == 1

    def test_two_dateless_rows_still_dedup(self, mock_db):
        """The reason the entry is RECORDED for a dateless row rather than skipped: ingest
        embeds SURVIVORS, not inserts, so a dateless board with no ledger entry would
        re-survive and re-embed its whole board on every poll."""
        mock_db.dedup_and_ledger([_job("k1", source="hire.trakstar.com", published=None)],
                                 now=NOW)
        survivors, reposts = mock_db.dedup_and_ledger(
            [_job("k1", source="hirebridge.com", published=None)],
            now=NOW + timedelta(days=1))
        assert survivors == [] and reposts == 1

    def test_the_flag_is_recorded_on_the_ledger(self, mock_db):
        mock_db.dedup_and_ledger([_job("k1", source="hire.trakstar.com", published=None)],
                                 now=NOW)
        assert mock_db.seen_jobs.find_one({"_id": "k1"})["dateless"] is True
        mock_db.dedup_and_ledger([_job("k1", source="linkedin.com", published=NOW)],
                                 now=NOW + timedelta(days=1))
        assert mock_db.seen_jobs.find_one({"_id": "k1"})["dateless"] is False


def test_empty_is_noop(mock_db):
    assert mock_db.dedup_and_ledger([], now=NOW) == ([], 0)
