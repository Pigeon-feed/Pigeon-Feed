"""Job locking logic against an in-memory (mongomock) Database — verifies the
atomic claim: a pending job locks once, a second lock attempt returns None.

Inserts via the raw collection (mongomock's bulk_write rejects pymongo's `sort`
kwarg); the behaviour under test is lock_specific_job's find_one_and_update.
"""
from tests.conftest import make_job


def test_job_locking_logic(mock_db):
    mock_db.jobs.insert_one(make_job(_id="test_id_123", status="pending").model_dump(by_alias=True))

    # First lock succeeds: pending -> processing
    locked = mock_db.lock_specific_job("test_id_123")
    assert locked is not None
    assert locked.status == "processing"

    # Second lock fails: no longer pending
    second = mock_db.lock_specific_job("test_id_123")
    assert second is None
