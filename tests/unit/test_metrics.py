"""Prometheus metrics (Phase 3b): stats->counter mapping + the 24h latency buckets."""
from prometheus_client import REGISTRY

from src import metrics


def _v(name, labels):
    return REGISTRY.get_sample_value(name, labels)


def test_record_ingest_maps_stats_to_counters():
    stats = {"fetched": 10, "deduped": 3, "written": 5, "reposts": 2,
             "dropped": {"nontech": 4, "scam": 1},
             "per_category": {"software engineering and development": 3, "data science and ai": 2},
             "per_experience": {"entry": 4, "unknown": 1}}
    metrics.record_ingest("srcA", stats)
    assert _v("feed_jobs_fetched_total", {"source": "srcA"}) == 10
    assert _v("feed_jobs_deduped_total", {"source": "srcA"}) == 3
    assert _v("feed_jobs_written_total", {"source": "srcA"}) == 5
    assert _v("feed_jobs_dropped_total", {"source": "srcA", "reason": "nontech"}) == 4
    assert _v("feed_jobs_dropped_total", {"source": "srcA", "reason": "scam"}) == 1
    assert _v("feed_jobs_written_category_total",
              {"source": "srcA", "category": "software engineering and development"}) == 3
    assert _v("feed_jobs_written_experience_total", {"source": "srcA", "experience_band": "entry"}) == 4
    assert _v("feed_reposts_total", {"source": "srcA"}) == 2


def test_record_ingest_none_is_safe():
    metrics.record_ingest("srcB", None)          # must not raise
    metrics.record_ingest("srcB", {})            # empty stats -> no-op-ish


def test_record_source_run_sets_success_and_timestamp():
    metrics.record_source_run("srcC", ok=True, duration_seconds=1.5)
    assert _v("feed_source_runs_total", {"source": "srcC", "status": "success"}) == 1
    assert _v("feed_source_last_success_timestamp_seconds", {"source": "srcC"}) > 0


def test_record_source_run_error():
    metrics.record_source_run("srcD", ok=False, duration_seconds=0.2)
    assert _v("feed_source_runs_total", {"source": "srcD", "status": "error"}) == 1


def test_delivery_latency_buckets_cover_24h():
    # watchout #2: a ~23h-late delivery must land in a real bucket (24h), not only +Inf,
    # and NOT in the 6h bucket. Use before/after deltas (isolation-safe vs other tests).
    b24 = _v("feed_delivery_latency_seconds_bucket", {"le": "86400.0"}) or 0
    b6 = _v("feed_delivery_latency_seconds_bucket", {"le": "21600.0"}) or 0
    metrics.delivery_latency_seconds.observe(23 * 3600)
    assert (_v("feed_delivery_latency_seconds_bucket", {"le": "86400.0"}) or 0) == b24 + 1
    assert (_v("feed_delivery_latency_seconds_bucket", {"le": "21600.0"}) or 0) == b6


class TestCsvKeyParsing:
    """A blank entry in a comma-separated key list is TRUTHY once wrapped in a list, so the
    round-robin handed out an empty key and those calls 401'd silently (every LLM call site
    is fail-open). A trailing comma in .env was enough to poison one call in N."""

    def test_whitespace_only_yields_no_keys(self):
        from src.config import _csv_keys
        assert _csv_keys(" ") == []
        assert _csv_keys(" , ") == []

    def test_empty_slot_is_dropped(self):
        from src.config import _csv_keys
        assert _csv_keys("k1,,k2") == ["k1", "k2"]
        assert _csv_keys("k1,k2,") == ["k1", "k2"]

    def test_normal_lists_unaffected(self):
        from src.config import _csv_keys
        assert _csv_keys("k1, k2") == ["k1", "k2"]
        assert _csv_keys("solo") == ["solo"]

    def test_none_and_empty(self):
        from src.config import _csv_keys
        assert _csv_keys(None) == [] and _csv_keys("") == []
