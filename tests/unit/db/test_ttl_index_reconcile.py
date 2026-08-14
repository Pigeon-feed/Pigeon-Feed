"""Changing a retention value must not stop the service booting.

`_create_indexes` runs unguarded inside `Database.__new__`. Mongo raises IndexOptionsConflict
(code 85) when an existing index NAME is recreated with a different `expireAfterSeconds`, so
with auto-generated names, editing `SEEN_TTL_DAYS` would have crashed the next boot -- and that
is a value someone is expected to tune. The same class of failure had already happened once for
real, on the partial embedding index.
"""
import mongomock
import pytest

from src.database.db import Database


@pytest.fixture
def coll():
    return mongomock.MongoClient()["t"]["c"]


def test_it_creates_the_index_when_absent(coll):
    Database._ensure_ttl(coll, "expireAt", "expireAt_ttl", 0)
    info = coll.index_information()
    assert "expireAt_ttl" in info
    assert info["expireAt_ttl"]["expireAfterSeconds"] == 0


def test_running_it_twice_is_a_no_op(coll):
    Database._ensure_ttl(coll, "last_seen", "last_seen_ttl", 60 * 86400)
    Database._ensure_ttl(coll, "last_seen", "last_seen_ttl", 60 * 86400)
    assert coll.index_information()["last_seen_ttl"]["expireAfterSeconds"] == 60 * 86400


def test_changing_the_retention_reconciles_instead_of_raising(coll):
    """The actual bug: 60 days -> 30 days used to be a startup crash."""
    Database._ensure_ttl(coll, "last_seen", "last_seen_ttl", 60 * 86400)
    Database._ensure_ttl(coll, "last_seen", "last_seen_ttl", 30 * 86400)   # must not raise
    assert coll.index_information()["last_seen_ttl"]["expireAfterSeconds"] == 30 * 86400


def test_the_legacy_auto_named_index_is_dropped(coll):
    """A cluster that predates the explicit names carries `last_seen_1`. Leaving it would run
    two TTLs on one field, and the shorter one wins -- silently deleting the ledger early."""
    coll.create_index([("last_seen", 1)], expireAfterSeconds=60 * 86400)
    assert "last_seen_1" in coll.index_information()

    Database._ensure_ttl(coll, "last_seen", "last_seen_ttl", 30 * 86400)

    info = coll.index_information()
    assert "last_seen_1" not in info
    assert info["last_seen_ttl"]["expireAfterSeconds"] == 30 * 86400


def test_a_failure_to_reconcile_never_raises(coll, mocker):
    """Booting matters more than the TTL being exactly right. A container that will not start
    is a worse outcome than a collection retaining data for the old window."""
    mocker.patch.object(type(coll), "create_index", side_effect=RuntimeError("no permission"))
    Database._ensure_ttl(coll, "expireAt", "expireAt_ttl", 0)     # must not raise


def test_index_information_failing_does_not_raise(coll, mocker):
    mocker.patch.object(type(coll), "index_information", side_effect=RuntimeError("down"))
    Database._ensure_ttl(coll, "expireAt", "expireAt_ttl", 0)     # must not raise


# ------------------------------------------------------------------ wired up for real
def test_the_two_real_ttls_exist_after_construction(mock_db):
    jobs = mock_db.jobs.index_information()
    seen = mock_db.seen_jobs.index_information()
    assert jobs["expireAt_ttl"]["expireAfterSeconds"] == 0
    assert seen["last_seen_ttl"]["expireAfterSeconds"] > 0


def test_the_hot_queries_are_indexed(mock_db):
    """Both of these ran as full collection scans. `detail_status` is polled 360 times a day."""
    info = mock_db.jobs.index_information()
    assert "detail_status_pending" in info
    assert "added_at_-1" in info
