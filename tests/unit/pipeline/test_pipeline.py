"""Ingest pipeline (the single writer) — classify -> scam -> build -> ledger-dedup -> write.

Uses a controllable fake DB (records what add_jobs receives, drives dedup via dedup_and_ledger)
so the pipeline logic is tested without a real Mongo.
"""
from datetime import datetime, timezone, timedelta

from src.adapters.base import RawJob
from src.pipeline import pipeline
from src.pipeline.ghost import dedup_key
from src.pipeline.normalize import normalize_location, normalize_experience

NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)


class _FakeDB:
    """Mimics db.dedup_and_ledger: within-batch collapse (first wins) + drop 'seen' keys."""
    def __init__(self, existing_keys=()):
        self.existing = set(existing_keys)
        self.added = None

    def add_jobs(self, schemas, per_platform=None):
        """Mirrors the real signature: fills `per_platform` with INSERTS per source.

        The fake inserts everything, so here inserts == survivors. The real one differs
        (`$setOnInsert` is a no-op for an existing _id), which is the whole reason the caller
        stopped deriving this from the survivor list."""
        self.added = list(schemas)
        if per_platform is not None:
            for sc in self.added:
                src = str(getattr(sc, "source", "") or "?")
                per_platform[src] = per_platform.get(src, 0) + 1
        return len(self.added)

    def dedup_and_ledger(self, schemas, now=None, gap_days=None):
        within, keyless = {}, []
        for s in schemas:
            k = getattr(s, "dedup_key", None)
            if not k:
                keyless.append(s)
                continue
            within.setdefault(k, s)
        survivors, reposts = list(keyless), 0
        for k, s in within.items():
            if k in self.existing:
                reposts += 1
            else:
                survivors.append(s)
        return survivors, reposts


def _raw(**kw):
    d = dict(title="Software Engineer", url="https://x/1", company="Acme",
             location="Bengaluru, India", source="greenhouse.io", source_tag="board", extra="",
             published=NOW - timedelta(hours=1))
    d.update(kw)
    return RawJob(**d)


def test_writes_processed_job_with_delivery_fields():
    db = _FakeDB()
    stats = pipeline.ingest([_raw()], db=db, now=NOW)

    assert stats["written"] == 1
    j = db.added[0]
    assert j.status == "processed"
    assert j.delivered is False
    # deliverable 24 h after posting (1 h ago) + 24 h kept: 47 h, not the old flat 10 days
    assert j.expireAt == NOW + timedelta(hours=47)
    assert j.source == "greenhouse.io"
    assert j.quality_tier == "verified_ats"               # greenhouse.io = ATS origin
    assert j.first_seen == NOW


def test_retrieval_query_is_preserved_only_as_auditable_provenance():
    db = _FakeDB()
    pipeline.ingest([_raw(
        retrieval_target_id="jobspy:indeed:hr generalist|India:1",
        retrieval_query="hr generalist|India", retrieval_query_kind="keyword",
        retrieval_vocabulary_version="queries/v1", retrieval_role_id="query.hr_generalist",
        raw_title="People Operations Partner", raw_location="Remote - India",
        location_source="source")], db=db, now=NOW)
    job = db.added[0]
    assert job.retrieval_query == "hr generalist|India"
    assert job.retrieval_role_id == "query.hr_generalist"
    assert job.raw_title == "People Operations Partner"
    assert job.raw_location == "Remote - India"
    assert not hasattr(job, "canonical_role_id"), "query origin must never label the job"


def test_aggregator_source_is_likely_real_not_verified():
    db = _FakeDB()
    pipeline.ingest([_raw(source="indeed.com", url="https://x/agg")],
                    db=db, now=NOW)
    assert db.added[0].quality_tier == "likely_real"


def test_keeps_non_tech():
    """REVERSED 2026-09-04. This used to assert the job was DROPPED. The category classifier
    was rejecting 41% of everything reaching it -- ~2,954 real jobs a day -- and a sales role
    is supply for a sales candidate, not noise. The bot targets on the ideal-role vector now."""
    db = _FakeDB()
    stats = pipeline.ingest([_raw(title="Sales Executive")], db=db, now=NOW)
    assert stats["written"] == 1
    assert "nontech" not in stats["dropped"]


def test_drops_scam():
    db = _FakeDB()
    stats = pipeline.ingest(
        [_raw(title="Software Engineer", extra="pay registration fee of rs 500")],
        db=db, now=NOW)
    assert stats["dropped"]["scam"] == 1
    assert stats["written"] == 0


def test_old_evergreen_job_no_longer_ghost_dropped():
    # ghost heuristics removed: an old "always hiring" tech role is now KEPT (ranked, not dropped)
    db = _FakeDB()
    stats = pipeline.ingest(
        [_raw(title="Software Engineer Always Hiring", published=NOW - timedelta(days=100))],
        db=db, now=NOW)
    assert stats["written"] == 1
    assert "ghost" not in stats["dropped"]


def test_dedup_drops_key_already_in_ledger():
    # Built exactly as `to_schema` builds it, INCLUDING the experience: the band is part of
    # the key now, so a ledger entry written without it would never match a real row.
    key = dedup_key("Software Engineer", "Acme", normalize_location("Bengaluru, India"),
                    experience=normalize_experience(None, "Software Engineer"))
    db = _FakeDB(existing_keys=[key])
    stats = pipeline.ingest([_raw(title="Software Engineer", company="Acme")],
                            db=db, now=NOW)
    assert stats["deduped"] == 1
    assert stats["written"] == 0
    assert stats["reposts"] == 1


def test_non_deliverable_source_marks_delivered_true():
    db = _FakeDB()
    pipeline.ingest([_raw()], deliverable=False, db=db, now=NOW)
    assert db.added[0].delivered is True


def test_pending_status_when_needs_enrichment():
    db = _FakeDB()
    pipeline.ingest([_raw()], needs_enrichment=True, db=db, now=NOW)
    assert db.added[0].status == "pending"


def test_an_unrecognised_role_is_written_with_no_category_at_all():
    """`source_scoped` and the eight buckets are both gone; a job is no longer filed anywhere."""
    db = _FakeDB()
    stats = pipeline.ingest([_raw(title="Growth Hacker")], db=db, now=NOW)
    assert stats["written"] == 1
    assert not hasattr(db.added[0], "category")


def test_within_batch_url_dedup():
    db = _FakeDB()
    stats = pipeline.ingest([_raw(url="https://x/dup"), _raw(url="https://x/dup")],
                            db=db, now=NOW)
    assert stats["candidates"] == 1


def test_numeric_job_type_is_coerced_not_fatal():
    # A source (e.g. Keka's numeric jobType enum) that returns job_type as an int must be
    # coerced to a safe display string, NOT crash JobSchema's strict str validation.
    db = _FakeDB()
    stats = pipeline.ingest([_raw(job_type=2)], db=db, now=NOW)
    assert stats["written"] == 1
    assert db.added[0].job_type is None                # unmapped enum stays unknown
    assert db.added[0].job_types == ["unknown"]
    assert db.added[0].job_type_confidence == "unknown"


def test_one_malformed_job_is_skipped_not_batch_fatal():
    # The regression guard: one bad record must be skipped + counted as 'malformed', and the
    # rest of the batch must still be written (previously a single bad job aborted the whole
    # source run and eventually tripped its circuit breaker).
    db = _FakeDB()
    bad = _raw(url="https://x/bad", title=object())  # non-string title fails the cheap row guard
    good = _raw(url="https://x/good")
    stats = pipeline.ingest([bad, good], db=db, now=NOW)
    assert stats["dropped"]["malformed"] == 1
    assert stats["written"] == 1
    assert db.added[0].job_url == "https://x/good"


# ------------------------------------------------------------------ job expiry (2026-09-29)
# The flat 10-day retention held ~30,000 jobs/day x 10 on the 512 MB free Atlas tier and
# production writes were blocked. A job is kept 24 h past its deliverable_until instead.

def test_job_expiry_follows_the_deliverable_time():
    until = NOW + timedelta(hours=30)
    assert pipeline.job_expiry(until, now=NOW, ceiling=NOW + timedelta(days=10)) == (
        until + timedelta(hours=24))


def test_a_job_that_can_never_be_delivered_is_kept_one_day():
    assert pipeline.job_expiry(None, now=NOW, ceiling=NOW + timedelta(days=10)) == (
        NOW + timedelta(days=1))


def test_a_stale_job_is_kept_only_the_margin_and_the_ceiling_still_holds():
    assert pipeline.job_expiry(NOW - timedelta(days=3), now=NOW,
                               ceiling=NOW + timedelta(days=10)) == NOW + timedelta(hours=24)
    assert pipeline.job_expiry(NOW + timedelta(days=30), now=NOW,
                               ceiling=NOW + timedelta(days=10)) == NOW + timedelta(days=10)


def test_an_old_posting_expires_within_a_day_of_ingest():
    db = _FakeDB()
    pipeline.ingest([_raw(url="https://x/old", published=NOW - timedelta(days=5))], db=db, now=NOW)
    if db.added:                                    # stored for the ledger, never deliverable
        assert db.added[0].expireAt <= NOW + timedelta(days=1)
