import pytest
from datetime import datetime, timezone
from src.database.schemas import JobSchema
from tests.fixtures.conftest import find_one_and_update, mock_db
from unittest.mock import MagicMock



def test_job_locking_logic(mock_db):
    # 1. Add a dummy job to our fake DB
    job = JobSchema(
        id="test_id_123",
        title="Software Engineer",
        job_url="https://test.com/job1",
        source_url="https://rss.com/1",
        source="test_source",
        published_time=datetime.now(timezone.utc),
        status="pending"
    )

    mock_db.jobs.find_one_and_update = MagicMock(
        side_effect=[
            job.model_dump() | {"status": "processing"},
            None
        ]
    )
    mock_db.add_jobs([job])

    # 2. Try to lock the job
    locked_job = mock_db.lock_specific_job("test_id_123")
    assert locked_job is not None
    assert locked_job.status == "processing"

    # 3. Try to lock it again (should fail because status is no longer 'pending')
    second_lock = mock_db.lock_specific_job("test_id_123")
    assert second_lock is None