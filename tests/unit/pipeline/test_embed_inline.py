"""Embedding happens ON the ingest path, before the Mongo write.

Until 2026-08-09 a job was written with `embedding_status: pending` and a sweep gave it a vector
up to 3 minutes later. Nothing ordered that sweep before delivery, so a job could be pushed to
the bot with no vector and be scored with the semantic signal -- 40% of the match score --
silently absent. Embedding inline makes the ordering structural instead of a race.

Two properties matter and are easy to break:

  1. A written row already carries its vector. (The whole point.)
  2. An embedding failure NEVER costs us the job. That was the original reason the sweep was
     decoupled, and it must survive the move. A failed row is written `pending` and repaired by
     the retry sweep -- losing a vector is recoverable, losing the job is not.

The autouse `_fake_embedder` fixture in tests/conftest.py keeps the real ONNX model out of the
unit suite; these tests override it where they need a specific behaviour.
"""
from datetime import datetime, timezone

from src.adapters.base import RawJob
from src.database.schemas import JobSchema
from src.pipeline import embed
from src.pipeline import pipeline


def _Raw(url, title, company="Acme", source="lever.co"):
    """The REAL RawJob, not a stand-in — a hand-rolled stub would drift from the shape
    `pipeline.ingest` actually reads and these tests would stop proving anything."""
    return RawJob(title=title, url=url, company=company, location="Bangalore",
                  published=datetime.now(timezone.utc), source=source,
                  source_tag=f"test:{source}")


class _FakeDB:
    """Records exactly what `add_jobs` was handed. Same approach as test_pipeline.py --
    mongomock cannot serve `add_jobs` (its bulk builder rejects pymongo's `sort` kwarg), and
    capturing the schemas is what these tests need anyway: the question is what the row LOOKED
    LIKE at the moment it was handed to the writer."""

    def __init__(self):
        self.added = []

    def add_jobs(self, schemas):
        # snapshot the state AT WRITE TIME -- the objects are mutable and a later change
        # would otherwise be invisible to an assertion made after ingest returns
        self.added = [(s, s.embedding_status, s.embedding) for s in schemas]
        return len(schemas)

    def dedup_and_ledger(self, schemas, now=None, gap_days=None):
        return list(schemas), 0


def _schema(**kw):
    data = dict(_id="j1", title="Backend Engineer", job_url="https://x.test/1",
                source_url="https://x.test/1", source="lever.co",
                category="software engineering and development", status="processed")
    data.update(kw)
    return JobSchema(**data)


class TestTheRowIsEmbeddedBeforeItIsWritten:
    def test_the_row_handed_to_the_writer_already_carries_its_vector(self):
        """Ordering, not just the end state. Asserting on the state captured AT WRITE TIME is
        what makes this a test of ordering: if embedding moved back after the write, the row
        would reach the writer `pending` and this fails."""
        db = _FakeDB()
        stats = pipeline.ingest([_Raw("https://x.test/a", "Backend Engineer")],
                                source_scoped=False, db=db)
        assert stats["written"] == 1
        assert stats["embedded"] == 1
        assert stats["embed_failed"] == 0

        _s, status_at_write, vec_at_write = db.added[0]
        assert status_at_write == "done", "row reached the writer still pending"
        assert vec_at_write is not None, "row reached the writer with no vector"

    def test_two_different_jobs_get_two_different_vectors(self):
        db = _FakeDB()
        pipeline.ingest([_Raw("https://x.test/c", "Backend Engineer"),
                         _Raw("https://x.test/d", "Security Analyst")],
                        source_scoped=False, db=db)
        vecs = [v for _s, _st, v in db.added]
        assert len(vecs) == 2
        assert vecs[0] != vecs[1]


class TestAFailureNeverCostsTheJob:
    """There is no sweep behind this any more, so the two rules matter more, not less:
    the job still ships, and the failure is never quiet."""

    def test_the_job_is_still_written_when_embedding_raises(self, mocker):
        alert = mocker.patch.object(embed, "_alert_embedding_failed")

        def explode(_texts):
            raise RuntimeError("onnx is unhappy")

        embed.set_embedder(explode)
        db = _FakeDB()
        stats = pipeline.ingest([_Raw("https://x.test/e", "Backend Engineer")],
                                source_scoped=False, db=db)

        assert stats["written"] == 1, "an embedding failure must not lose the job"
        assert stats["embedded"] == 0
        assert stats["embed_failed"] == 1
        _s, status_at_write, vec_at_write = db.added[0]
        assert vec_at_write is None
        assert status_at_write == "failed", (
            "must be 'failed', not 'pending' -- nothing is coming to retry it, and a status "
            "that promises a retry is how a silent hole reads as a queue")
        alert.assert_called_once_with(1, model_down=False)

    def test_it_retries_once_before_giving_up(self, mocker):
        """A transient failure costs ~20 ms to survive. Worth doing; a sweep is not."""
        mocker.patch.object(embed, "_alert_embedding_failed")
        calls = {"n": 0}

        def flaky(texts):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return [[0.25] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(flaky)
        s = _schema()
        assert embed.embed_schemas_inline([s]) == {"embedded": 1, "failed": 0}
        assert calls["n"] == 2
        assert s.embedding_status == "done"

    def test_it_does_not_retry_forever(self, mocker):
        mocker.patch.object(embed, "_alert_embedding_failed")
        calls = {"n": 0}

        def always_bad(_texts):
            calls["n"] += 1
            raise RuntimeError("persistent")

        embed.set_embedder(always_bad)
        assert embed.embed_schemas_inline([_schema()]) == {"embedded": 0, "failed": 1}
        assert calls["n"] == 2, "exactly one retry, not a loop on the ingest path"


class TestOneBadRowCostsOneVector:
    """THE reason embedding is a per-row loop.

    It used to hand the whole tick to the model in one call, so a raise on row 500 of 901 threw
    away the 499 vectors already computed, the retry hit the same row again, and all 901 shipped
    with none. Every other stage of the pipeline already isolates per row -- classify counts a
    malformed row and continues, the write uses `ordered=False` -- and embedding was the only
    one that did not.
    """

    def test_a_poison_row_does_not_take_the_batch_with_it(self, mocker):
        mocker.patch.object(embed, "_alert_embedding_failed")
        rows = [_schema(_id=f"j{i}", title=f"Engineer {i}") for i in range(10)]
        rows[4].title = "POISON"

        def selective(texts):
            if "POISON" in texts[0]:
                raise RuntimeError("this one row breaks the tokenizer")
            return [[0.3] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(selective)
        res = embed.embed_schemas_inline(rows)

        assert res == {"embedded": 9, "failed": 1}
        assert rows[4].embedding_status == "failed" and rows[4].embedding is None
        assert all(r.embedding_status == "done" and r.embedding is not None
                   for i, r in enumerate(rows) if i != 4)

    def test_the_rows_AFTER_the_poison_row_still_get_vectors(self, mocker):
        """The specific regression: the old code discarded everything, but the subtler bug
        would be stopping at the first failure. Row 5..9 come after row 4 and must survive."""
        mocker.patch.object(embed, "_alert_embedding_failed")
        rows = [_schema(_id=f"j{i}", title=f"Engineer {i}") for i in range(10)]
        rows[0].title = "POISON"

        def selective(texts):
            if "POISON" in texts[0]:
                raise RuntimeError("bad")
            return [[0.3] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(selective)
        embed.embed_schemas_inline(rows)
        assert all(r.embedding_status == "done" for r in rows[1:])

    def test_a_dead_model_stops_the_loop_instead_of_grinding_through_it(self, mocker):
        """Per-row isolation must not turn a quality problem into an availability one. A model
        that is down would otherwise cost 2 doomed calls x every row, holding a pool worker."""
        mocker.patch.object(embed, "_alert_embedding_failed")
        calls = {"n": 0}

        def dead(_texts):
            calls["n"] += 1
            raise RuntimeError("model is gone")

        embed.set_embedder(dead)
        rows = [_schema(_id=f"j{i}", title=f"Engineer {i}") for i in range(200)]
        res = embed.embed_schemas_inline(rows)

        assert res == {"embedded": 0, "failed": 200}, "every row is still accounted for"
        assert all(r.embedding_status == "failed" for r in rows)
        # 3 consecutive failing rows x 2 attempts, then it gives up on the remaining 197
        assert calls["n"] == embed._MAX_CONSECUTIVE_FAILURES * 2
        assert calls["n"] < 10, "must not attempt all 200 rows"

    def test_a_good_row_resets_the_consecutive_counter(self, mocker):
        """Scattered bad rows are not a dead model. Two bad, one good, two bad must NOT trip
        the give-up threshold, or a slightly dirty source would lose its whole tick."""
        mocker.patch.object(embed, "_alert_embedding_failed")
        rows = [_schema(_id=f"j{i}", title=t) for i, t in enumerate(
            ["POISON", "POISON", "Good One", "POISON", "POISON", "Good Two"])]

        def selective(texts):
            if "POISON" in texts[0]:
                raise RuntimeError("bad")
            return [[0.3] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(selective)
        res = embed.embed_schemas_inline(rows)
        assert res == {"embedded": 2, "failed": 4}
        assert rows[5].embedding_status == "done", "the last row was reached, so it never gave up"

    def test_the_alert_says_WHICH_failure_it_was(self, mocker):
        """A poison row is a data problem to look at later. A dead model means every job from
        now on ships without a semantic signal. The responses differ, so the alert must too."""
        seen = []
        mocker.patch.object(embed, "_alert_embedding_failed",
                            side_effect=lambda rows, model_down=False: seen.append(model_down))

        def dead(_texts):
            raise RuntimeError("gone")

        embed.set_embedder(dead)
        embed.embed_schemas_inline([_schema(_id=f"j{i}") for i in range(5)])
        assert seen == [True], "a total failure must be flagged as model_down"

        seen.clear()
        rows = [_schema(_id=f"k{i}", title=f"Engineer {i}") for i in range(5)]
        rows[2].title = "POISON"

        def selective(texts):
            if "POISON" in texts[0]:
                raise RuntimeError("bad")
            return [[0.3] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(selective)
        embed.embed_schemas_inline(rows)
        assert seen == [False], "an isolated row must NOT be reported as the model being down"

    def test_a_failure_is_alerted_not_swallowed(self, mocker):
        """With no sweep, this alert is the ONLY signal that a job has no vector."""
        sent = []
        mocker.patch("src.notifier.admin_alerts.try_admin_alert",
                     side_effect=lambda fn: sent.append(fn) or True)

        def explode(_texts):
            raise RuntimeError("boom")

        embed.set_embedder(explode)
        embed.embed_schemas_inline([_schema(), _schema(_id="j2")])
        assert len(sent) == 1, "one alert per failing batch, not one per row"

    def test_the_alert_failing_does_not_break_ingest(self, mocker):
        mocker.patch("src.notifier.admin_alerts.try_admin_alert",
                     side_effect=RuntimeError("telegram down"))

        def explode(_texts):
            raise RuntimeError("boom")

        embed.set_embedder(explode)
        # must not raise
        assert embed.embed_schemas_inline([_schema()]) == {"embedded": 0, "failed": 1}


class TestTheFailureModesAreDesignedOut:
    """With no sweep, "unlikely to fail" is not good enough -- the failure has to be made
    structurally hard. These are the three measures that replaced the retry sweep."""

    def test_oversized_text_is_truncated_before_the_tokenizer(self):
        """`job_summary` is source-controlled and unbounded. Without a ceiling, one board
        returning an HTML page in that field makes a single row cost arbitrary time and memory
        on the ingest path."""
        seen = {}

        def capture(texts):
            seen["texts"] = list(texts)
            return [[0.0] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(capture)
        embed.embed_texts(["x" * 50_000])
        assert len(seen["texts"][0]) == embed.MAX_EMBED_CHARS

    def test_the_ceiling_is_past_the_models_own_context(self):
        """Truncating must not change a vector we would otherwise have produced. bge-small
        stops at 512 tokens (~2000 chars) by itself, so the cut only removes text the model
        was always going to discard."""
        assert embed.MAX_EMBED_CHARS >= 2000

    def test_preload_reports_success_and_never_raises(self):
        embed.set_embedder(lambda texts: [[0.1] * embed.EMBED_DIM for _ in texts])
        assert embed.preload() is True

    def test_preload_reports_failure_instead_of_crashing_the_boot(self):
        """A feed that cannot embed must still fetch and deliver."""
        def explode(_texts):
            raise RuntimeError("no model on disk and no network")

        embed.set_embedder(explode)
        assert embed.preload() is False

    def test_preload_catches_a_wrong_dimension(self):
        """A model that loads but returns the wrong width is worse than one that fails --
        the cosine against a 384-dim user vector would still produce a number."""
        embed.set_embedder(lambda texts: [[0.1] * 99 for _ in texts])
        assert embed.preload() is False


class TestTheSweepIsGone:
    def test_there_is_no_sweep_function_left(self):
        """Removed 2026-08-10. It repaired the DATA after the only moment the vector could have
        changed the OUTCOME: the bot reads the vector when it scores, which happens once, on the
        push. A vector written later reaches nobody. Re-adding it would restore the appearance
        of a safety net without the substance."""
        assert not hasattr(embed, "embed_pending_jobs")

    def test_nothing_schedules_one(self):
        import pathlib
        main_py = pathlib.Path(__file__).resolve().parents[3] / "main.py"
        src = main_py.read_text(encoding="utf-8")
        assert "run_embed_sweep" not in src
        assert "embed_sweep_job" not in src


class TestInlineAndSweepAgreeOnTheText:
    """If the two paths embedded different text, the same job would land in a different place
    in the vector space depending on which path happened to reach it. That is silent."""

    def test_a_schema_and_its_mongo_dict_produce_the_same_text(self):
        s = _schema(company="Acme", location="Bangalore", job_summary="Build APIs.")
        as_dict = {"title": s.title, "company": s.company, "category": s.category,
                   "location": s.location, "job_summary": s.job_summary}
        assert embed.job_embed_text(s) == embed.job_embed_text(as_dict)
        assert embed.job_embed_text(s)          # and it is not empty

    def test_a_row_with_no_text_is_not_embedded_at_all(self):
        """An empty string would otherwise get whatever vector the model returns for "" --
        a real-looking vector that means nothing, on every empty row, all identical."""
        blank = _schema(title="", company=None, category=None, location=None, job_summary=None)
        assert embed.job_embed_text(blank) == ""
        res = embed.embed_schemas_inline([blank])
        assert res == {"embedded": 0, "failed": 0}
        assert blank.embedding is None
        assert blank.embedding_status == "pending"


class TestTheMeasuredSettingsAreThePinnedOnes:
    """Both were measured on one core, 5 interleaved reps, min of each (2026-08-09):

        batch   jobs/s   peak RSS
            1     35.6     254 MB   <- fastest AND smallest
           16     26.6     279 MB   <- the previous value
           64     19.8     448 MB

    Monotonic on both axes, so there is no trade-off to re-litigate: on one core a bigger batch
    is slower AND heavier. A future change here needs a new measurement, not an assumption."""

    def test_batch_is_one(self):
        assert embed._EMBED_BATCH == 1

    def test_onnx_uses_a_single_thread(self):
        assert embed._ORT_THREADS == 1

    def test_the_batch_size_actually_reaches_the_model(self):
        """`_EMBED_BATCH` only matters if it is passed. fastembed's own default is 256, the
        slowest and heaviest setting measured, so forgetting the keyword is a silent 5x."""
        seen = {}

        class FakeModel:
            def embed(self, texts, batch_size=None):
                seen["batch_size"] = batch_size
                return [[0.0] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(FakeModel())
        embed.embed_texts(["one", "two"])
        assert seen["batch_size"] == 1

    def test_there_is_no_serialising_lock(self):
        """A lock was added here on 2026-08-09 and removed on 2026-08-10 after measuring it.
        3 threads x 300 jobs on one verified core: concurrent 18.6 s / 255 MB, serialised
        18.7 s / 255 MB. It bought nothing, and its waiters each held one of the 5 shared
        blocking-pool workers for up to a minute."""
        assert not hasattr(embed, "_EMBED_LOCK")

    def test_a_slow_embed_does_not_block_another_thread(self):
        """The property the lock would have destroyed. ONNX releases the GIL, so a source tick
        keeps running during a long embed -- measured at 67% of its solo throughput with no
        stall over 40 ms during a 901-job burst."""
        import threading
        import time

        overlap_seen = threading.Event()
        inside = []

        def slow(texts):
            inside.append(1)
            if len(inside) > 1:
                overlap_seen.set()
            time.sleep(0.05)
            inside.pop()
            return [[0.0] * embed.EMBED_DIM for _ in texts]

        embed.set_embedder(slow)
        threads = [threading.Thread(target=embed.embed_texts, args=(["x"],)) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert overlap_seen.is_set(), "calls were serialised -- a lock has been reintroduced"


def test_an_empty_list_never_touches_the_model():
    """A tick that wrote nothing must not pay the model-load cost."""
    def explode(_texts):
        raise AssertionError("the model must not be called for an empty batch")

    embed.set_embedder(explode)
    assert embed.embed_texts([]) == []
    assert embed.embed_schemas_inline([]) == {"embedded": 0, "failed": 0}
    assert embed.embed_schemas_inline(None) == {"embedded": 0, "failed": 0}
