"""Delivery worker + bot client: polls fresh processed+undelivered jobs, posts once,
marks delivered, gated by DELIVERY_ENABLED."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from src.delivery import worker, bot_client
from src.delivery.worker import deliver_pending
from src.delivery.bot_client import BotClient, job_payload

NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)


def _fake_db(docs):
    db = MagicMock()
    db.jobs.find.return_value.sort.return_value.limit.return_value = docs
    return db


def _or_groups(q):
    """Every `$or` clause list in the filter, top level or nested under `$and`.

    The filter carries TWO independent OR groups now (freshness, and the detail grace), which a
    single "$or" key cannot express -- the second would silently replace the first. These tests
    are about what the query MEANS, so they find the group wherever it sits.
    """
    groups = []
    if "$or" in q:
        groups.append(q["$or"])
    for clause in q.get("$and", []):
        if "$or" in clause:
            groups.append(clause["$or"])
    return groups


def _group_with(q, key):
    """The OR group whose clauses mention `key`."""
    for g in _or_groups(q):
        if any(key in c for c in g):
            return g
    raise AssertionError(f"no $or group mentions {key!r}: {q}")


def test_job_payload_maps_fields():
    p = job_payload({"_id": "j1", "title": "SE", "job_url": "u", "company": "Acme",
                     "category": "software", "tech_stack_must_have": ["python"],
                     "published_time": NOW, "staffing_shell": True})
    assert p["id"] == "j1"
    assert p["title"] == "SE"
    assert p["tech_stack_must_have"] == ["python"]
    assert p["tech_stack_good_to_have"] == []
    # The payload is JSON on the wire, so `_dt_to_str` serialises every datetime (commit
    # 11c7622). This assertion still expected the raw object and had been failing since -- but
    # the suite could not reach it: every test using `mock_db` blocked on a real DNS lookup and
    # the run was killed at about 4%. Fixed 2026-08-14, which is what surfaced this.
    assert p["published_time"] == NOW.isoformat()
    assert p["staffing_shell"] is True


def test_a_naive_published_time_still_serialises():
    """The two delivery paths hand this function datetimes of different kinds: the instant push
    passes the aware object the adapter built, while the retry sweep passes what pymongo read
    back, which is NAIVE because the client is not `tz_aware`. Both must produce a string."""
    naive = datetime(2026, 7, 1)
    p = job_payload({"_id": "j1", "published_time": naive})
    assert p["published_time"] == "2026-07-01T00:00:00"
    assert isinstance(p["published_time"], str)


def test_a_missing_published_time_stays_none():
    assert job_payload({"_id": "j1"})["published_time"] is None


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
    assert any("$gte" in c["published_time"] for c in _group_with(filt, "published_time"))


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
        clauses = _group_with(q, "detail_status")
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
        assert any("first_seen" in c and "$lte" in c["first_seen"]
                   for c in _group_with(q, "first_seen")), \
            "there must be an escape clause on age, or an unenriched job is stuck forever"

    def test_a_job_that_never_owed_anything_is_unaffected(self, mocker):
        """Every other source sets no detail_status at all. Those docs must still deliver, so
        the clause has to tolerate a MISSING field, not just a non-pending one."""
        q = self._query(mocker)
        assert {"first_seen": {"$exists": False}} in _group_with(q, "first_seen")

    def test_the_freshness_and_quality_gates_are_untouched(self, mocker):
        q = self._query(mocker)
        assert q["status"] == "processed"
        assert q["delivered"] == {"$ne": True}
        assert q["quality_tier"] == {"$ne": "low_signal"}
        assert _group_with(q, "published_time"), "the freshness gate must still be there"


# ---------------------------------------------------------------- round-robin across sources
class TestTheRetrySweepInterleavesSources:
    """Oldest-first alone let ONE source own every batch. A real run was 200/200 naukri, and
    Internshala (1,289 jobs), Unstop (522) and SmartRecruiters (143) had delivered exactly zero
    jobs between them -- not because they were filtered, but because they were never reached."""

    def test_one_sources_backlog_cannot_fill_the_batch(self):
        from src.delivery.worker import _round_robin_by_source
        pool = ([{"_id": f"n{i}", "source": "naukri.com"} for i in range(100)]
                + [{"_id": f"i{i}", "source": "internshala.com"} for i in range(10)]
                + [{"_id": f"u{i}", "source": "unstop.com"} for i in range(10)])
        out = _round_robin_by_source(pool, limit=12)
        sources = {d["source"] for d in out}
        assert sources == {"naukri.com", "internshala.com", "unstop.com"}
        assert len(out) == 12

    def test_freshness_order_is_kept_within_a_source(self):
        """The interleave must not reorder a source's own oldest-first ordering -- a job about
        to age past the 24h cutoff is still the one to send first."""
        from src.delivery.worker import _round_robin_by_source
        pool = [{"_id": f"n{i}", "source": "naukri.com"} for i in range(5)]
        out = _round_robin_by_source(pool, limit=5)
        assert [d["_id"] for d in out] == ["n0", "n1", "n2", "n3", "n4"]

    def test_a_single_source_still_fills_the_batch(self):
        """Interleaving must not COST throughput when there is only one source with work."""
        from src.delivery.worker import _round_robin_by_source
        pool = [{"_id": f"n{i}", "source": "naukri.com"} for i in range(50)]
        assert len(_round_robin_by_source(pool, limit=20)) == 20

    def test_it_never_exceeds_the_limit(self):
        from src.delivery.worker import _round_robin_by_source
        pool = [{"_id": f"x{i}", "source": f"s{i % 7}"} for i in range(100)]
        assert len(_round_robin_by_source(pool, limit=13)) == 13

    def test_an_empty_pool_is_not_an_error(self):
        from src.delivery.worker import _round_robin_by_source
        assert _round_robin_by_source([], limit=10) == []

    def test_a_missing_source_does_not_crash_the_interleave(self):
        from src.delivery.worker import _round_robin_by_source
        pool = [{"_id": "a"}, {"_id": "b", "source": "x.com"}]
        assert len(_round_robin_by_source(pool, limit=5)) == 2


# ------------------------------------------------- freshness vs the precision of the timestamp
class TestARoundedDateGetsTheBenefitOfItsOwnUncertainty:
    """Rounding a posting time to the start of a day can only move it BACKWARDS.

    Indeed stamps `datePublished` at midnight US-Eastern on 63% of its rows (measured over 380
    live jobs, 2026-09-05); Workable and Zoho Recruit publish a bare `YYYY-MM-DD`. So a job
    posted at 18:00 arrives claiming 00:00 and reads eighteen hours older than it is, and a flat
    hour count then drops jobs that are genuinely inside the window. Measured over 7 days of
    production, 12.1% of Indeed rows were already past the cutoff when we wrote them and 21% of
    those sat in the 24-48h band where rounding is the entire explanation -- ~22 real jobs a day.

    These run the REAL query against mongomock, so they assert what it matches, not how it looks.
    """

    def _delivered(self, mock_db, docs, now=NOW, max_age_hours=24):
        from src.database.schemas import JobSchema
        for d in docs:
            mock_db.jobs.insert_one(JobSchema(**d).model_dump(by_alias=True))
        client = MagicMock()
        client.post_job_alert.return_value = True
        deliver_pending(db=mock_db, client=client, now=now, max_age_hours=max_age_hours,
                        pace_seconds=0)
        return {c.args[0]["id"] for c in client.post_job_alert.call_args_list}

    def _job(self, jid, hours_old, prec):
        return dict(_id=jid, title="SE", job_url=f"https://x/{jid}", source_url="s",
                    source="indeed.com", category="software engineering and development",
                    status="processed", delivered=False,
                    published_time=NOW - timedelta(hours=hours_old),
                    published_precision=prec)

    def test_a_rounded_date_just_past_the_cutoff_is_still_delivered(self, mock_db):
        out = self._delivered(mock_db, [self._job("rounded", 30, "day")])
        assert out == {"rounded"}, \
            "30h by a midnight stamp can be 6h in truth -- dropping it loses a live job"

    def test_an_exact_timestamp_past_the_cutoff_is_still_dropped(self, mock_db):
        """The window buys back the ROUNDING, not the staleness. A source that told us the
        real minute gets no benefit of the doubt, because there is no doubt."""
        out = self._delivered(mock_db, [self._job("exact", 30, "exact")])
        assert out == set()

    def test_an_hour_precision_row_is_not_widened(self, mock_db):
        """Deliberate scope: measured over 7 days, the hour-precision sources lose nothing to
        the gate (LinkedIn: zero rows dropped as stale), so widening for them changes no
        outcome. One number in precision.WINDOW_SECONDS if that ever stops being true."""
        out = self._delivered(mock_db, [self._job("hourly", 30, "hour")])
        assert out == set()

    def test_a_rounded_date_past_its_OWN_window_is_dropped(self, mock_db):
        """Rounding can hide at most 24h. Past 48h the job really is old."""
        out = self._delivered(mock_db, [self._job("ancient", 50, "day")])
        assert out == set()

    def test_a_legacy_row_with_no_precision_behaves_exactly_as_before(self, mock_db):
        """Every document written before this field existed must keep the old gate. Silently
        widening the whole back catalogue would push days of stale jobs on the next tick."""
        fresh = dict(self._job("legacy-fresh", 2, None)); fresh.pop("published_precision")
        old = dict(self._job("legacy-old", 30, None)); old.pop("published_precision")
        out = self._delivered(mock_db, [fresh, old])
        assert out == {"legacy-fresh"}

    def test_the_grace_period_still_applies_on_top(self, mock_db):
        """Two independent OR groups. A second `$or` key would have replaced the first and
        silently deleted one of these gates -- which is why they are $and-ed explicitly."""
        owed = dict(self._job("owed", 2, "exact"), detail_status="pending", first_seen=NOW)
        out = self._delivered(mock_db, [owed])
        assert out == set(), "a row still owed its JD must wait out the grace"
