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
             location="Bengaluru, India", source="greenhouse.io", source_tag="board", extra="")
    d.update(kw)
    return RawJob(**d)


def test_writes_processed_job_with_delivery_fields():
    db = _FakeDB()
    stats = pipeline.ingest([_raw()], source_scoped=False, db=db, now=NOW)

    assert stats["written"] == 1
    j = db.added[0]
    assert j.status == "processed"
    assert j.delivered is False
    assert j.expireAt == NOW + timedelta(days=10)         # retention cut 14 -> 10
    assert j.category == "software engineering and development"
    assert j.source == "greenhouse.io"
    assert j.quality_tier == "verified_ats"               # greenhouse.io = ATS origin
    assert j.first_seen == NOW


def test_aggregator_source_is_likely_real_not_verified():
    db = _FakeDB()
    pipeline.ingest([_raw(source="indeed.com", url="https://x/agg")],
                    source_scoped=False, db=db, now=NOW)
    assert db.added[0].quality_tier == "likely_real"


def test_drops_non_tech():
    db = _FakeDB()
    stats = pipeline.ingest([_raw(title="Sales Executive")], source_scoped=False, db=db, now=NOW)
    assert stats["written"] == 0
    assert stats["dropped"]["nontech"] == 1


def test_drops_scam():
    db = _FakeDB()
    stats = pipeline.ingest(
        [_raw(title="Software Engineer", extra="pay registration fee of rs 500")],
        source_scoped=False, db=db, now=NOW)
    assert stats["dropped"]["scam"] == 1
    assert stats["written"] == 0


def test_old_evergreen_job_no_longer_ghost_dropped():
    # ghost heuristics removed: an old "always hiring" tech role is now KEPT (ranked, not dropped)
    db = _FakeDB()
    stats = pipeline.ingest(
        [_raw(title="Software Engineer Always Hiring", published=NOW - timedelta(days=100))],
        source_scoped=False, db=db, now=NOW)
    assert stats["written"] == 1
    assert "ghost" not in stats["dropped"]


def test_dedup_drops_key_already_in_ledger():
    # Built exactly as `to_schema` builds it, INCLUDING the experience: the band is part of
    # the key now, so a ledger entry written without it would never match a real row.
    key = dedup_key("Software Engineer", "Acme", normalize_location("Bengaluru, India"),
                    experience=normalize_experience(None, "Software Engineer"))
    db = _FakeDB(existing_keys=[key])
    stats = pipeline.ingest([_raw(title="Software Engineer", company="Acme")],
                            source_scoped=False, db=db, now=NOW)
    assert stats["deduped"] == 1
    assert stats["written"] == 0
    assert stats["reposts"] == 1


def test_non_deliverable_source_marks_delivered_true():
    db = _FakeDB()
    pipeline.ingest([_raw()], source_scoped=False, deliverable=False, db=db, now=NOW)
    assert db.added[0].delivered is True


def test_pending_status_when_needs_enrichment():
    db = _FakeDB()
    pipeline.ingest([_raw()], source_scoped=False, needs_enrichment=True, db=db, now=NOW)
    assert db.added[0].status == "pending"


def test_source_scoped_keeps_unknown_tech_role():
    db = _FakeDB()
    stats = pipeline.ingest([_raw(title="Growth Hacker")], source_scoped=True, db=db, now=NOW)
    assert stats["written"] == 1
    assert db.added[0].category == "software engineering and development"


def test_within_batch_url_dedup():
    db = _FakeDB()
    stats = pipeline.ingest([_raw(url="https://x/dup"), _raw(url="https://x/dup")],
                            source_scoped=False, db=db, now=NOW)
    assert stats["candidates"] == 1


def test_numeric_job_type_is_coerced_not_fatal():
    # A source (e.g. Keka's numeric jobType enum) that returns job_type as an int must be
    # coerced to a safe display string, NOT crash JobSchema's strict str validation.
    db = _FakeDB()
    stats = pipeline.ingest([_raw(job_type=2)], source_scoped=False, db=db, now=NOW)
    assert stats["written"] == 1
    assert db.added[0].job_type == "Full-time"        # numeric code -> safe default


def test_one_malformed_job_is_skipped_not_batch_fatal():
    # The regression guard: one bad record must be skipped + counted as 'malformed', and the
    # rest of the batch must still be written (previously a single bad job aborted the whole
    # source run and eventually tripped its circuit breaker).
    db = _FakeDB()
    bad = _raw(url="https://x/bad", published="not-a-real-date")   # unparseable -> JobSchema raises
    good = _raw(url="https://x/good")
    stats = pipeline.ingest([bad, good], source_scoped=False, db=db, now=NOW)
    assert stats["dropped"]["malformed"] == 1
    assert stats["written"] == 1
    assert db.added[0].job_url == "https://x/good"
