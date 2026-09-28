"""The push path: ingest hands a batch over, a thread POSTs it.

Delivery was a 15-minute poll, so a job written one second after a tick waited the full quarter
hour. These pin the two properties that make removing that wait safe:

  1. **The source tick never waits on the bot.** A POST is remote and unbounded; this runs on
     one of 5 shared blocking-pool workers, and holding one for minutes stalls ingestion.
  2. **Nothing is lost when the push fails.** The rows stay `delivered=false` in Mongo, which is
     what the retry sweep reads. The push is an optimisation over the sweep, not a replacement,
     and that is precisely what lets it be lossy-but-fast without breaking R6.
"""
import time
from datetime import datetime, timedelta, timezone

import pytest

from src.delivery import pusher as pusher_mod
from src.delivery.bot_client import job_payload
from src.delivery.pusher import DeliveryPusher

NOW = datetime(2026, 8, 11, tzinfo=timezone.utc)


class _FakeClient:
    def __init__(self, ok=True, body=None, delay=0.0):
        self.ok, self.body, self.delay = ok, body, delay
        self.batches = []

    def post_job_alerts(self, payloads, timeout=60):
        self.batches.append(list(payloads))
        if self.delay:
            time.sleep(self.delay)
        return self.ok, self.body


class _FakeJobs:
    def __init__(self):
        self.updates = []

    def update_many(self, flt, upd):
        self.updates.append((flt, upd))


class _FakeDB:
    def __init__(self):
        self.jobs = _FakeJobs()


def _doc(i="j1"):
    return {"_id": i, "title": f"Job {i}", "job_url": f"http://x/{i}",
            "category": "software engineering and development",
            "published_time": NOW, "source": "greenhouse.io"}


def _drain(p, timeout=3.0):
    """Wait for the pusher thread to finish the queue."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if p.qsize() == 0:
            time.sleep(0.15)          # let the in-flight batch finish
            if p.qsize() == 0:
                return True
        time.sleep(0.02)
    return False


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    from src.config import Config
    monkeypatch.setattr(Config, "DELIVERY_ENABLED", True, raising=False)
    yield
    pusher_mod.set_pusher(None)


class TestSubmitDoesNotBlockTheSourceTick:
    def test_submit_returns_immediately_even_when_the_bot_is_slow(self):
        """THE reason this is a thread and not an inline call. A 1-second bot must not add a
        second to the tick that produced the jobs."""
        client = _FakeClient(delay=1.0)
        p = DeliveryPusher(client=client, db=_FakeDB())
        p.start()
        try:
            t0 = time.perf_counter()
            assert p.submit([_doc()]) is True
            assert time.perf_counter() - t0 < 0.1, "submit blocked on the POST"
        finally:
            p.stop()

    def test_submit_is_a_no_op_when_delivery_is_disabled(self, monkeypatch):
        from src.config import Config
        monkeypatch.setattr(Config, "DELIVERY_ENABLED", False, raising=False)
        p = DeliveryPusher(client=_FakeClient(), db=_FakeDB())
        assert p.submit([_doc()]) is False
        assert p.qsize() == 0

    def test_an_empty_batch_is_a_no_op(self):
        p = DeliveryPusher(client=_FakeClient(), db=_FakeDB())
        assert p.submit([]) is False


class TestTheBatchReachesTheBotAsOneRequest:
    def test_one_post_for_the_whole_batch(self):
        """Not one POST per job. The bot ran ~19 Mongo round trips PER JOB, so 901 jobs was
        ~17,000 round trips on its event loop."""
        client = _FakeClient(body={
            "intake_protocol": 2,
            "accepted_ids": [f"j{i}" for i in range(50)],
            "accepted_async": 50,
            "matching_status": "queued_async",
            "deferred_ids": [],
            "matched": 3,
            "enqueued": 3,
            "failed": 0,
        })
        p = DeliveryPusher(client=client, db=_FakeDB())
        p.start()
        try:
            p.submit([_doc(f"j{i}") for i in range(50)])
            assert _drain(p)
        finally:
            p.stop()
        assert len(client.batches) == 1
        assert len(client.batches[0]) == 50
        assert p.stats() == {
            "batches": 1,
            "posted": 50,
            "accepted": 50,
            "accepted_async": 50,
            "deferred": 0,
            "matched": 3,
            "enqueued": 3,
            "bot_failed": 0,
            "not_accepted": 0,
        }

    def test_delivered_is_flipped_only_on_a_confirmed_200(self):
        db = _FakeDB()
        p = DeliveryPusher(client=_FakeClient(ok=True, body={
            "intake_protocol": 2, "accepted_ids": ["a", "b"],
            "deferred_ids": [],
        }), db=db)
        p.start()
        try:
            p.submit([_doc("a"), _doc("b")])
            assert _drain(p)
        finally:
            p.stop()
        assert len(db.jobs.updates) == 1
        flt, upd = db.jobs.updates[0]
        assert set(flt["_id"]["$in"]) == {"a", "b"}
        assert upd["$set"]["delivered"] is True

    def test_a_deferred_job_stays_undelivered_for_the_retry_sweep(self):
        db = _FakeDB()
        p = DeliveryPusher(client=_FakeClient(ok=True, body={
            "intake_protocol": 2,
            "accepted_ids": ["a"],
            "deferred_ids": ["b"],
            "failed_ids": [],
        }), db=db)
        p.start()
        try:
            p.submit([_doc("a"), _doc("b")])
            assert _drain(p)
        finally:
            p.stop()
        assert len(db.jobs.updates) == 1
        assert db.jobs.updates[0][0]["_id"]["$in"] == ["a"]
        assert p.stats()["accepted"] == 1
        assert p.stats()["deferred"] == 1
        assert p.stats()["not_accepted"] == 1

    def test_a_legacy_200_without_explicit_accepted_ids_fails_closed(self):
        """A deploy-order mismatch may delay jobs, but it must never lose them."""
        db = _FakeDB()
        p = DeliveryPusher(client=_FakeClient(ok=True, body={
            "accepted": 2, "matched": 0, "failed_ids": [],
        }), db=db)
        p.start()
        try:
            p.submit([_doc("a"), _doc("b")])
            assert _drain(p)
        finally:
            p.stop()
        assert db.jobs.updates == []
        assert p.stats()["accepted"] == 0
        assert p.stats()["not_accepted"] == 2

    def test_a_failed_post_leaves_the_rows_undelivered(self):
        """The retry sweep reads `delivered=false`. Flipping it on a failure would lose those
        jobs permanently -- exactly what R6 forbids."""
        db = _FakeDB()
        p = DeliveryPusher(client=_FakeClient(ok=False), db=db)
        p.start()
        try:
            p.submit([_doc("a")])
            assert _drain(p)
        finally:
            p.stop()
        assert db.jobs.updates == [], "delivered was flipped despite the POST failing"
        assert p.stats()["not_accepted"] == 1

    def test_a_client_that_raises_does_not_kill_the_thread(self):
        class _Boom:
            def __init__(self):
                self.calls = 0

            def post_job_alerts(self, payloads, timeout=60):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("connection reset")
                return True, None

        client = _Boom()
        p = DeliveryPusher(client=client, db=_FakeDB())
        p.start()
        try:
            p.submit([_doc("a")])
            time.sleep(0.3)
            p.submit([_doc("b")])
            assert _drain(p)
        finally:
            p.stop()
        assert client.calls == 2, "the thread died on the first failure"


class TestTheQueueIsBounded:
    def test_a_full_queue_drops_the_batch_rather_than_growing(self):
        """If the bot is down and the feed keeps ingesting, an unbounded queue turns a delivery
        outage into a feed OOM. Dropping here is safe BECAUSE the rows are still
        `delivered=false` in Mongo -- the sweep is the backstop."""
        p = DeliveryPusher(client=_FakeClient(), db=_FakeDB())   # thread NOT started
        accepted = sum(1 for _ in range(200) if p.submit([_doc()]))
        assert accepted == pusher_mod._MAX_QUEUED_BATCHES
        assert p.qsize() == pusher_mod._MAX_QUEUED_BATCHES


class TestThePayloadCarriesWhatTheBotNeeded:
    def test_the_retired_local_vector_is_not_transported(self):
        from bson.binary import Binary, BinaryVectorDtype
        vec = Binary.from_vector([0.1] * 384, BinaryVectorDtype.FLOAT32)
        out = job_payload({**_doc(), "embedding": vec})
        assert "embedding_b64" not in out

    def test_source_and_quality_tier_are_included(self):
        out = job_payload({**_doc(), "quality_tier": "verified_ats"})
        assert out["source"] == "greenhouse.io"
        assert out["quality_tier"] == "verified_ats"

    def test_a_job_with_no_vector_still_produces_a_payload(self):
        out = job_payload(_doc())
        assert "embedding_b64" not in out
        assert out["id"] == "j1"

    def test_an_unencodable_vector_does_not_lose_the_job(self):
        """A job without its vector still matches on experience and location. Losing the whole
        delivery over an encoding problem would be far worse."""
        out = job_payload({**_doc(), "embedding": object()})
        assert out["id"] == "j1"
        assert "embedding_b64" not in out


class TestLargeBatchesAreSplit:
    """Section F replay 2026-09-28: a 900-job POST took 85 s, past the 60 s client timeout, so an
    accepted batch was counted as failed and re-sent. Each POST now carries at most
    DELIVERY_POST_BATCH_SIZE jobs."""

    def test_a_large_batch_is_posted_in_chunks_of_the_configured_size(self, monkeypatch):
        from src.config import Config
        assert Config.DELIVERY_POST_BATCH_SIZE == 100
        monkeypatch.setattr(Config, "DELIVERY_POST_BATCH_SIZE", 40, raising=False)
        ids = [f"j{i}" for i in range(95)]
        client = _FakeClient(ok=True, body={"intake_protocol": 2, "accepted_ids": ids})
        db = _FakeDB()
        p = DeliveryPusher(client=client, db=db)
        p.start()
        try:
            assert p.submit([_doc(i) for i in ids])
            assert _drain(p)
        finally:
            p.stop()
        assert [len(batch) for batch in client.batches] == [40, 40, 15]
        assert [payload["id"] for batch in client.batches for payload in batch] == ids
        assert p.stats()["accepted"] == 95 and p.stats()["batches"] == 3

    def test_one_failed_chunk_does_not_stop_the_others(self, monkeypatch):
        from src.config import Config
        monkeypatch.setattr(Config, "DELIVERY_POST_BATCH_SIZE", 2, raising=False)

        class _FlakyClient(_FakeClient):
            def post_job_alerts(self, payloads, timeout=60):
                self.batches.append(list(payloads))
                if len(self.batches) == 1:
                    raise RuntimeError("connection reset")
                return True, {"intake_protocol": 2,
                              "accepted_ids": [payload["id"] for payload in payloads]}
        client = _FlakyClient()
        p = DeliveryPusher(client=client, db=_FakeDB())
        p.start()
        try:
            assert p.submit([_doc(f"j{i}") for i in range(5)])
            assert _drain(p)
        finally:
            p.stop()
        assert len(client.batches) == 3
        assert p.stats()["accepted"] == 3 and p.stats()["not_accepted"] == 2
