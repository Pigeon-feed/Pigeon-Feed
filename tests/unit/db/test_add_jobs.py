"""`db.add_jobs` against a real query engine (mongomock), not a hand-written fake.

This file could not exist before. pymongo 4.10+ passes a `sort` kwarg on every `UpdateOne`
that mongomock's bulk builder rejects, so `add_jobs` raised `TypeError` under mongomock and
every test that needed it substituted a fake DB instead -- see the note in
tests/unit/pipeline/test_embed_inline.py. The result was that the SINGLE WRITER's actual write
path was only ever exercised against stubs that recorded what they were handed and asserted
nothing about what Mongo would really do with it. tests/conftest.py now teaches mongomock the
kwarg, which is what makes these assertions possible.

What is worth pinning here is the `$setOnInsert` contract, because two separate behaviours the
pipeline depends on fall out of it: a re-ingested job must NOT be overwritten, and the count
returned must be INSERTS rather than rows submitted.
"""
from datetime import datetime, timezone

from tests.conftest import make_job


def _job(jid, **kw):
    return make_job(_id=jid, job_url=f"https://example.com/{jid}", **kw)


class TestInsert:
    def test_new_jobs_are_written_and_counted(self, mock_db):
        n = mock_db.add_jobs([_job("a"), _job("b")])
        assert n == 2
        assert mock_db.jobs.count_documents({}) == 2

    def test_empty_batch_is_a_noop(self, mock_db):
        assert mock_db.add_jobs([]) == 0
        assert mock_db.jobs.count_documents({}) == 0

    def test_batches_larger_than_the_batch_size_all_land(self, mock_db):
        """add_jobs chunks at 100; a job in the second chunk must not be lost."""
        n = mock_db.add_jobs([_job(f"j{i}") for i in range(250)])
        assert n == 250
        assert mock_db.jobs.count_documents({}) == 250


class TestSetOnInsertContract:
    """`$setOnInsert` is what makes re-ingesting the same posting free and non-destructive.
    Both halves of that matter, and neither was covered."""

    def test_reingesting_the_same_id_writes_nothing(self, mock_db):
        mock_db.add_jobs([_job("a")])
        again = mock_db.add_jobs([_job("a")])
        assert again == 0, "an _id already present is not a write"
        assert mock_db.jobs.count_documents({}) == 1

    def test_reingesting_does_not_overwrite_the_stored_row(self, mock_db):
        """The row already in Mongo may have been embedded, delivered or status-advanced since
        it was written. `$setOnInsert` is what stops a re-fetch resetting any of that."""
        mock_db.add_jobs([_job("a", title="Original Title")])
        mock_db.jobs.update_one({"_id": "a"}, {"$set": {"status": "processed",
                                                        "delivered": True}})
        mock_db.add_jobs([_job("a", title="Rewritten Title")])
        stored = mock_db.jobs.find_one({"_id": "a"})
        assert stored["title"] == "Original Title"
        assert stored["status"] == "processed" and stored["delivered"] is True

    def test_the_count_is_inserts_not_rows_submitted(self, mock_db):
        """Measured on a real ATS run: 278 survivors, 216 inserts -- the "jobs written" panel
        read 29% high when the caller counted survivors instead of this return value."""
        mock_db.add_jobs([_job("a"), _job("b")])
        n = mock_db.add_jobs([_job("a"), _job("b"), _job("c")])
        assert n == 1


class TestPerPlatformAttribution:
    """ONLY the total is asserted here, deliberately.

    `add_jobs` attributes inserts by reading `upserted_ids`, whose keys are the OPERATION's
    index within its batch -- that is what real MongoDB returns and what makes the attribution
    correct. mongomock keys the same dict by a sequential counter of upserts instead
    (operations a,b,c where only b and c insert: real pymongo gives `{1:'b', 2:'c'}`,
    mongomock gives `{0:'b', 1:'c'}`), so the per-SOURCE split cannot be verified against this
    double at all.

    The total still can, and it is the regression that actually cost something: the caller used
    to derive this breakdown from the survivor list, which over-counts because `$setOnInsert`
    is a no-op for an `_id` already present. Measured on one real ATS run, 278 survivors vs 216
    inserts -- the "jobs written" panel read 29% high.

    Do NOT make `add_jobs` match mongomock's indexing to turn this into a per-source assertion.
    That would be correcting production code to satisfy a stub, and it would silently
    mis-attribute every batch against real Mongo.
    """

    def test_attribution_counts_inserts_not_rows_submitted(self, mock_db):
        mock_db.add_jobs([_job("a", source="greenhouse.io")])

        per_platform = {}
        mock_db.add_jobs([_job("a", source="greenhouse.io"),      # already there -> no write
                          _job("b", source="lever.co"),
                          _job("c", source="lever.co")],
                         per_platform=per_platform)
        assert sum(per_platform.values()) == 2, "the already-present row is not a write"

    def test_attribution_spans_a_batch_boundary(self, mock_db):
        """add_jobs chunks at 100 and `upserted_ids` restarts per chunk, so a reader that
        forgets the chunking loses everything past the first 100."""
        per_platform = {}
        jobs = ([_job(f"g{i}", source="greenhouse.io") for i in range(60)]
                + [_job(f"l{i}", source="lever.co") for i in range(60)])
        n = mock_db.add_jobs(jobs, per_platform=per_platform)
        assert n == 120
        assert sum(per_platform.values()) == 120


class TestGuards:
    def test_a_job_without_an_id_is_skipped_not_fatal(self, mock_db):
        """add_jobs only builds an operation when `_id` is truthy; the rest of the batch
        must still land."""
        good, bad = _job("a"), _job("")
        n = mock_db.add_jobs([bad, good])
        assert n == 1
        assert mock_db.jobs.find_one({"_id": "a"}) is not None

    def test_stored_row_keeps_its_ttl_field(self, mock_db):
        """`expireAt` drives the 10-day retention TTL; losing it on write means the row never
        expires and the M0 storage projection is wrong."""
        mock_db.add_jobs([_job("a")])
        stored = mock_db.jobs.find_one({"_id": "a"})
        assert isinstance(stored.get("expireAt"), datetime)
