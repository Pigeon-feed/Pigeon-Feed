"""Prometheus metrics (Phase 3b): stats->counter mapping + the 24h latency buckets."""
from prometheus_client import REGISTRY

from src import metrics


def _v(name, labels):
    return REGISTRY.get_sample_value(name, labels)


def _delta(name, labels, fn, *a, **kw):
    """Run `fn` and return how much the counter MOVED.

    prometheus_client's default REGISTRY is process-global and shared across the whole pytest
    session, so any test that asserts an absolute counter value is really asserting that no
    other test in the suite ever touched the same labels. That holds until an adapter test
    starts exercising the same vendor, and then it fails a long way from its cause. Deltas do
    not care. (`test_delivery_latency_buckets_cover_24h` below has always done this.)
    """
    before = _v(name, labels) or 0
    fn(*a, **kw)
    return (_v(name, labels) or 0) - before


def test_record_ingest_maps_stats_to_counters():
    """No per-platform split in the stats -> the counters still record, under platform="?".
    Keeping the series shape stable matters: a `sum by (source)` query must never silently
    lose a source just because that adapter doesn't report a vendor."""
    stats = {"fetched": 10, "deduped": 3, "written": 5, "reposts": 2,
             "dropped": {"nontech": 4, "scam": 1},
             "per_category": {"software engineering and development": 3, "data science and ai": 2},
             "per_experience": {"entry": 4, "unknown": 1}}
    metrics.record_ingest("srcA", stats)
    assert _v("feed_jobs_fetched_total", {"source": "srcA", "platform": "?"}) == 10
    assert _v("feed_jobs_deduped_total", {"source": "srcA"}) == 3
    assert _v("feed_jobs_written_total", {"source": "srcA", "platform": "?"}) == 5
    assert _v("feed_jobs_dropped_total", {"source": "srcA", "reason": "nontech"}) == 4
    assert _v("feed_jobs_dropped_total", {"source": "srcA", "reason": "scam"}) == 1
    assert _v("feed_jobs_written_category_total",
              {"source": "srcA", "category": "software engineering and development"}) == 3
    assert _v("feed_jobs_written_experience_total", {"source": "srcA", "experience_band": "entry"}) == 4
    assert _v("feed_reposts_total", {"source": "srcA"}) == 2


def test_record_ingest_splits_by_platform():
    """The whole point of the platform label: `ats` is two words for eleven very different
    vendors, and per-vendor yield is the question the old dashboard could not answer."""
    stats = {"fetched": 30, "deduped": 1, "written": 3,
             "per_platform": {"greenhouse.io": 20, "lever.co": 10},
             "per_platform_written": {"greenhouse.io": 2, "lever.co": 1},
             "deliverability": {("greenhouse.io", "fresh"): 2, ("lever.co", "too_old"): 1},
             "ages_at_write": [3600.0, 90000.0]}
    gh = {"source": "ats", "platform": "greenhouse.io"}
    lv = {"source": "ats", "platform": "lever.co"}
    b24 = _v("feed_job_age_at_write_seconds_bucket", {"source": "ats", "le": "86400.0"}) or 0
    cnt = _v("feed_job_age_at_write_seconds_count", {"source": "ats"}) or 0
    f_gh = _v("feed_jobs_fetched_total", gh) or 0
    f_lv = _v("feed_jobs_fetched_total", lv) or 0
    w_gh = _v("feed_jobs_written_total", gh) or 0
    d_lv = _v("feed_jobs_deliverability_total", dict(lv, verdict="too_old")) or 0

    metrics.record_ingest("ats", stats)

    assert (_v("feed_jobs_fetched_total", gh) or 0) == f_gh + 20
    assert (_v("feed_jobs_fetched_total", lv) or 0) == f_lv + 10
    assert (_v("feed_jobs_written_total", gh) or 0) == w_gh + 2
    assert (_v("feed_jobs_deliverability_total",
               dict(lv, verdict="too_old")) or 0) == d_lv + 1
    # 3600s is inside the 24h gate, 90000s (25h) is past it -> only ONE of the two observations
    # may land at or below the 86400 bucket, and both must be counted.
    assert (_v("feed_job_age_at_write_seconds_bucket",
               {"source": "ats", "le": "86400.0"}) or 0) == b24 + 1
    assert (_v("feed_job_age_at_write_seconds_count", {"source": "ats"}) or 0) == cnt + 2


def test_record_gate_counts_prepipeline_rejections():
    """The India + tech gates run inside the adapter, so `fetched` starts AFTER them. Without
    these two counters the funnel begins half-way through and the biggest filters are unseen."""
    ke = {"source": "ats", "platform": "keka.com"}
    seen0 = _v("feed_raw_items_seen_total", ke) or 0
    ind0 = _v("feed_gate_rejected_total", dict(ke, gate="not_india")) or 0
    tec0 = _v("feed_gate_rejected_total", dict(ke, gate="not_tech")) or 0

    metrics.record_gate("ats", "keka.com", seen=100, not_india=80, not_tech=15)

    assert (_v("feed_raw_items_seen_total", ke) or 0) == seen0 + 100
    assert (_v("feed_gate_rejected_total", dict(ke, gate="not_india")) or 0) == ind0 + 80
    assert (_v("feed_gate_rejected_total", dict(ke, gate="not_tech")) or 0) == tec0 + 15


def test_record_gate_is_fail_open():
    metrics.record_gate("ats", None, seen=1, not_india=1, not_tech=0)   # must not raise


def test_ungated_sources_still_report_what_they_read():
    """The India-native adapters apply NO pre-pipeline gate, so every row read is a row passed.
    If only the gating adapters reported raw_items_seen, 'postings read' would be an ATS-only
    number sitting under a 'written' number that counted every source, and new-job yield -- the
    headline supply metric -- would divide the two and be wrong."""
    assert _delta("feed_raw_items_seen_total", {"source": "niche", "platform": "unstop.com"},
                  metrics.record_ungated_seen,
                  "niche", {"unstop.com": 40, "cutshort.io": 12}) == 40
    assert _delta("feed_raw_items_seen_total", {"source": "niche", "platform": "cutshort.io"},
                  metrics.record_ungated_seen, "niche", {"cutshort.io": 12}) == 12


def test_record_ungated_seen_is_fail_open():
    metrics.record_ungated_seen("niche", None)     # must not raise
    metrics.record_ungated_seen("niche", {})


def test_target_polls_keep_per_target_outcomes_out_of_source_runs():
    """niche/jobspy used to push per-TARGET outcomes into feed_source_runs_total under a made-up
    source ("niche:cutshort") with their own status words. sum() over that metric double-counted
    one parent tick plus N target polls, and $source filled with things that are not sources.

    Before/after deltas, not absolutes: prometheus_client's default REGISTRY is process-global,
    so the adapter tests in this same session also move these counters."""
    blocked = {"source": "jobspy", "platform": "linkedin.com", "verdict": "blocked"}
    ok = {"source": "niche", "platform": "cutshort.io", "verdict": "ok"}
    b0 = _v("feed_target_polls_total", blocked) or 0
    o0 = _v("feed_target_polls_total", ok) or 0

    metrics.record_target_poll("jobspy", "linkedin.com", "blocked")
    metrics.record_target_poll("niche", "cutshort.io", "ok")

    assert (_v("feed_target_polls_total", blocked) or 0) == b0 + 1
    assert (_v("feed_target_polls_total", ok) or 0) == o0 + 1
    # and nothing leaked into the tick-level counter under an invented source name
    assert _v("feed_source_runs_total", {"source": "niche:cutshort", "status": "ok"}) is None
    assert _v("feed_source_runs_total", {"source": "jobspy:linkedin", "status": "blocked"}) is None


def test_listing_rows_carry_the_domain_vocabulary():
    """One vendor must be one name everywhere. These counters used to say "cutshort" and
    "jobspy:indeed" while the ingest metrics said "cutshort.io" and "indeed.com"."""
    labels = {"source": "niche", "platform": "internshala.com"}
    seen0 = _v("feed_listing_rows_seen_total", labels) or 0
    new0 = _v("feed_listing_rows_new_total", labels) or 0

    metrics.record_listing_rows("niche", "internshala.com", rows=190, new=12)

    assert (_v("feed_listing_rows_seen_total", labels) or 0) == seen0 + 190
    assert (_v("feed_listing_rows_new_total", labels) or 0) == new0 + 12


class TestListingRegistryIdentity:
    """niche puts its VENDOR in listing_targets.source (unstop/cutshort/internshala); jobspy puts
    the literal "jobspy" there and its vendor in `kind`. Normalising that asymmetry is what lets
    both share the board registry panels."""

    def test_jobspy_vendor_comes_from_kind(self):
        assert metrics._listing_identity("jobspy", "linkedin") == ("jobspy", "linkedin.com")
        assert metrics._listing_identity("jobspy", "indeed") == ("jobspy", "indeed.com")

    def test_niche_vendor_comes_from_source(self):
        assert metrics._listing_identity("cutshort", "skill") == ("niche", "cutshort.io")
        assert metrics._listing_identity("internshala", "jobs") == ("niche", "internshala.com")

    def test_unknown_source_degrades_without_raising(self):
        assert metrics._listing_identity("brandnew", "x") == ("brandnew", "brandnew")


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
