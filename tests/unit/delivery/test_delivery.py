"""Delivery worker + bot client: polls fresh processed+undelivered jobs, posts once,
marks delivered, gated by DELIVERY_ENABLED."""
from datetime import datetime, timezone
from unittest.mock import MagicMock

from src.delivery import worker, bot_client
from src.delivery.worker import deliver_pending
from src.delivery.bot_client import BotClient, job_payload

NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)


def _fake_db(docs):
    db = MagicMock()
    db.jobs.find.return_value.sort.return_value.limit.return_value = docs
    return db


def test_job_payload_maps_fields():
    p = job_payload({"_id": "j1", "title": "SE", "job_url": "u", "company": "Acme",
                     "category": "software", "tech_stack_must_have": ["python"]})
    assert p["id"] == "j1"
    assert p["title"] == "SE"
    assert p["tech_stack_must_have"] == ["python"]
    assert p["tech_stack_good_to_have"] == []


def test_delivers_and_marks_delivered(mocker):
    mocker.patch.object(worker.time, "sleep")
    db = _fake_db([{"_id": "j1", "title": "SE", "job_url": "u", "published_time": NOW}])
    client = MagicMock()
    client.post_job_alert.return_value = True

    stats = deliver_pending(db=db, client=client, now=NOW, max_age_hours=24)

    assert stats["delivered"] == 1
    # delivered_at is what makes first_seen->delivered latency measurable; without it the only
    # timing signal is published_time->now, which is board-polling lag, not our speed.
    db.jobs.update_one.assert_called_once_with(
        {"_id": "j1"}, {"$set": {"delivered": True, "delivered_at": NOW}})


def test_queue_depth_counts_whole_backlog_not_the_batch(mocker):
    """The gauge must not be len(docs): that saturates at DELIVERY_MAX_PER_RUN, so the one
    number meant to reveal a backlog could never report one."""
    mocker.patch.object(worker.time, "sleep")
    docs = [{"_id": f"j{i}", "title": "SE", "job_url": "u", "published_time": NOW}
            for i in range(3)]
    db = _fake_db(docs)
    db.jobs.count_documents.return_value = 4321
    client = MagicMock()
    client.post_job_alert.return_value = True

    deliver_pending(db=db, client=client, now=NOW, max_deliver=3, max_age_hours=24)

    from src import metrics
    from prometheus_client import REGISTRY
    assert REGISTRY.get_sample_value("feed_delivery_queue_depth") == 4321
    # and it counts the SAME predicate the batch query used
    assert db.jobs.count_documents.call_args.args[0] == db.jobs.find.call_args.args[0]


def test_queue_depth_falls_back_when_count_fails(mocker):
    mocker.patch.object(worker.time, "sleep")
    db = _fake_db([{"_id": "j1", "title": "SE", "job_url": "u", "published_time": NOW}])
    db.jobs.count_documents.side_effect = RuntimeError("mongo down")
    client = MagicMock()
    client.post_job_alert.return_value = True

    stats = deliver_pending(db=db, client=client, now=NOW, max_age_hours=24)

    assert stats["delivered"] == 1          # a counting failure must not stop delivery


def test_failed_post_not_marked(mocker):
    mocker.patch.object(worker.time, "sleep")
    db = _fake_db([{"_id": "j1", "title": "SE", "job_url": "u", "published_time": NOW}])
    client = MagicMock()
    client.post_job_alert.return_value = False

    stats = deliver_pending(db=db, client=client, now=NOW)

    assert stats["failed"] == 1
    db.jobs.update_one.assert_not_called()


def test_query_targets_fresh_processed_undelivered(mocker):
    mocker.patch.object(worker.time, "sleep")
    db = _fake_db([])
    deliver_pending(db=db, client=MagicMock(), now=NOW, max_age_hours=24)
    filt = db.jobs.find.call_args.args[0]
    assert filt["status"] == "processed"
    assert filt["delivered"] == {"$ne": True}
    assert "$gte" in filt["published_time"]


def test_run_delivery_gated_off(mocker):
    mocker.patch.object(worker.Config, "DELIVERY_ENABLED", False, create=True)
    spy = mocker.patch.object(worker, "deliver_pending")
    worker.run_delivery()
    spy.assert_not_called()


def test_run_delivery_runs_when_enabled(mocker):
    mocker.patch.object(worker.Config, "DELIVERY_ENABLED", True, create=True)
    spy = mocker.patch.object(worker, "deliver_pending")
    worker.run_delivery()
    spy.assert_called_once()


def test_bot_client_no_url_returns_false(mocker):
    mocker.patch.object(bot_client.Config, "BOT_SERVICE_URL", None, create=True)
    assert BotClient().post_job_alert({"id": "x"}) is False


class TestAJobStillOwedItsDescriptionWaitsBriefly:
    """A LinkedIn row whose job description a fetch tick could not reach has an UNKNOWN
    experience, and the bot's scorer reads unknown as MATCH-ALL -- so sending it immediately
    means a fresher and a ten-year engineer both receive it, and one opens something out of
    their league.

    The enrichment sweep runs every few minutes, so the wait is short. It is a GRACE PERIOD, not
    a gate: past it the job goes anyway, because being early is this source's whole value.
    """

    def _query(self, mocker, now=NOW):
        """Run a delivery and hand back the Mongo filter it built."""
        db = _fake_db([])
        mocker.patch.object(worker.time, "sleep")
        deliver_pending(db=db, client=MagicMock(), now=now, max_age_hours=24)
        return db.jobs.find.call_args[0][0]

    def test_pending_rows_are_excluded_until_the_grace_expires(self, mocker):
        from src.config import Config
        q = self._query(mocker)
        clauses = q["$or"]
        assert {"detail_status": {"$ne": "pending"}} in clauses, \
            "a row still owed its JD must not be delivered as match-all straight away"
        cut = next(c["first_seen"]["$lte"] for c in clauses if "first_seen" in c
                   and "$lte" in c["first_seen"])
        assert (NOW - cut).total_seconds() == Config.DELIVER_DETAIL_GRACE_MINUTES * 60, \
            "grace must be the configured window"

    def test_the_grace_is_not_a_gate(self, mocker):
        """Past the window the job is delivered anyway. Slightly worse targeting beats never
        sending it at all."""
        q = self._query(mocker)
        assert any("first_seen" in c and "$lte" in c["first_seen"] for c in q["$or"]), \
            "there must be an escape clause on age, or an unenriched job is stuck forever"

    def test_a_job_that_never_owed_anything_is_unaffected(self, mocker):
        """Every other source sets no detail_status at all. Those docs must still deliver, so
        the clause has to tolerate a MISSING field, not just a non-pending one."""
        q = self._query(mocker)
        assert {"first_seen": {"$exists": False}} in q["$or"]

    def test_the_freshness_and_quality_gates_are_untouched(self, mocker):
        q = self._query(mocker)
        assert q["status"] == "processed"
        assert q["delivered"] == {"$ne": True}
        assert q["quality_tier"] == {"$ne": "low_signal"}
        assert "published_time" in q
