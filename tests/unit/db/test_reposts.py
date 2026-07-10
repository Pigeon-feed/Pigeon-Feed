"""record_reposts (Phase 2 2a.4): bump repost_count on existing dedup_key docs and
demote frequently-reposted (evergreen/pipeline = age-laundering) jobs to low_signal.
Against mongomock (real $inc / $set behaviour)."""
from tests.conftest import make_job
from src.pipeline.quality import REPOST_DEMOTE_THRESHOLD


def _insert(db, _id, dedup_key, quality_tier="verified_ats", repost_count=0):
    db.jobs.insert_one(make_job(
        _id=_id, dedup_key=dedup_key, quality_tier=quality_tier,
        repost_count=repost_count).model_dump(by_alias=True))


def test_increments_repost_count(mock_db):
    _insert(mock_db, "a", "k1")
    assert mock_db.record_reposts(["k1"]) == 1
    assert mock_db.jobs.find_one({"_id": "a"})["repost_count"] == 1


def test_demotes_at_threshold(mock_db):
    _insert(mock_db, "a", "k1", quality_tier="verified_ats",
            repost_count=REPOST_DEMOTE_THRESHOLD - 1)
    mock_db.record_reposts(["k1"])                       # crosses the threshold
    doc = mock_db.jobs.find_one({"_id": "a"})
    assert doc["repost_count"] == REPOST_DEMOTE_THRESHOLD
    assert doc["quality_tier"] == "low_signal"


def test_below_threshold_keeps_tier(mock_db):
    _insert(mock_db, "a", "k1", quality_tier="verified_ats", repost_count=0)
    mock_db.record_reposts(["k1"])
    assert mock_db.jobs.find_one({"_id": "a"})["quality_tier"] == "verified_ats"


def test_ghost_not_upgraded_or_touched(mock_db):
    # a likely_ghost job that reposts a lot stays likely_ghost (not "demoted" to low_signal)
    _insert(mock_db, "a", "k1", quality_tier="likely_ghost", repost_count=10)
    mock_db.record_reposts(["k1"])
    assert mock_db.jobs.find_one({"_id": "a"})["quality_tier"] == "likely_ghost"


def test_empty_is_noop(mock_db):
    assert mock_db.record_reposts([]) == 0
    assert mock_db.record_reposts(None) == 0
