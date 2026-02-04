import pytest
import mongomock
from src.database.db import Database

@pytest.fixture
def mock_db(mocker):
    """Fakes the MongoDB connection so we don't need a real DB running."""
    # We patch the MongoClient to use mongomock instead of real Pymongo
    mocker.patch("pymongo.MongoClient", mongomock.MongoClient)
    return Database()

def find_one_and_update(filter, update, return_document=None):
    job_id = filter["_id"]
    status = filter["status"]

    job = mock_db._jobs[job_id]

    if job.status != status:
        return None

    job.status = update["$set"]["status"]
    job.processing_started_at = update["$set"]["processing_started_at"]

    return job.model_dump()
