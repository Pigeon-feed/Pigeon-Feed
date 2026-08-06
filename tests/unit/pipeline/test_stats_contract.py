"""The `stats` dict pipeline.ingest returns is PERSISTED, so it has a hard shape contract.

`orchestrator.run_source` passes it straight to `db.record_source_health(counts=stats)`, which
writes it into the `source_health` document. So every key and every nested key must be a
BSON-encodable string, and the values must stay small.

This is not theoretical. A per-vendor deliverability map keyed by a `(platform, verdict)` TUPLE
encoded fine in Python, passed every unit test that only read it back as a dict, and then raised
`InvalidDocument: documents must have only string keys` against a real MongoDB -- AFTER the jobs
had been committed. The run logged "Source run failed" while having actually succeeded, and
three consecutive failures trip the source's circuit breaker. It was caught by an end-to-end
run, not by the suite, which is exactly the gap this file closes.
"""
from datetime import datetime, timezone, timedelta

import pytest
from bson import encode as bson_encode

from src.adapters.base import RawJob
from src.pipeline import pipeline
from tests.unit.pipeline.test_pipeline import _FakeDB


NOW = datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc)


def _raw(title, source, published):
    return RawJob(title=title, url=f"https://x/{source}/{title}".replace(" ", "-"),
                  company="Acme", location="Bengaluru, India", job_type="Full-time",
                  published=published, experience="3+ years", source=source, source_tag="t")


@pytest.fixture
def stats():
    """One ingest covering every deliverability verdict and more than one vendor."""
    raws = [
        _raw("Backend Engineer", "greenhouse.io", NOW - timedelta(hours=2)),    # fresh
        _raw("Data Scientist", "greenhouse.io", NOW - timedelta(days=9)),       # too_old
        _raw("QA Engineer", "cutshort.io", None),                               # no_date
        _raw("DevOps Engineer", "lever.co", NOW - timedelta(hours=1)),          # fresh
    ]
    return pipeline.ingest(raws, source_scoped=False, deliverable=True, db=_FakeDB(), now=NOW)


def test_stats_is_bson_encodable(stats):
    """The whole contract in one assertion: if this raises, record_source_health explodes in
    production on a run that otherwise succeeded."""
    bson_encode(stats)


def test_no_tuple_keys_anywhere(stats):
    """The specific shape that broke it. Walks nested maps, because the offending key was two
    levels down and the top level looked perfectly fine."""
    def walk(obj, path="stats"):
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert isinstance(k, str), f"{path}: non-string key {k!r} ({type(k).__name__})"
                walk(v, f"{path}.{k}")
        elif isinstance(obj, (list, tuple)):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]")
    walk(stats)


def test_deliverability_is_nested_platform_then_verdict(stats):
    d = stats["deliverability"]
    assert d["greenhouse.io"] == {"fresh": 1, "too_old": 1}
    assert d["cutshort.io"] == {"no_date": 1}
    assert d["lever.co"] == {"fresh": 1}


def test_stats_carries_no_unbounded_payload(stats):
    """A run can survive thousands of jobs. Nothing per-JOB may ride along into the health
    document -- the raw age list used to, which is why the histogram is now observed inline."""
    for key, value in stats.items():
        if isinstance(value, (list, tuple)):
            pytest.fail(f"stats[{key!r}] is a {type(value).__name__}; per-job payloads must "
                        f"not be persisted")
        if isinstance(value, dict):
            assert len(value) <= 64, f"stats[{key!r}] has {len(value)} entries; unbounded?"


def test_ingest_still_reports_the_counts_it_always_did(stats):
    """Guard against fixing the shape by dropping the content."""
    assert stats["fetched"] == 4
    assert stats["written"] == 4
    assert set(stats["per_platform"]) == {"greenhouse.io", "cutshort.io", "lever.co"}
    assert stats["per_platform_written"]["greenhouse.io"] == 2
