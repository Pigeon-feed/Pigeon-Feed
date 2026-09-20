from src.reporting.query_coverage import (compare_discovery_paths,
                                          stable_discovery_key)


def _job(i, title=None, **extra):
    row = {"url": f"https://jobs.example/{i}?utm_source=test", "title": title or f"Job {i}"}
    row.update(extra)
    return row


def test_stable_key_removes_tracking_but_keeps_meaningful_query_fields():
    a = stable_discovery_key({"url": "https://EXAMPLE.com/jobs/1/?utm_source=x&id=7"})
    b = stable_discovery_key({"url": "https://example.com/jobs/1?id=7&utm_medium=y"})
    assert a == b == "url:https://example.com/jobs/1?id=7"


def test_comparator_reports_overlap_and_ordered_marginal_yield_without_role_guessing():
    report = compare_discovery_paths(
        [_job(1), _job(2, canonical_role_id="role.backend")],
        [
            {"query": "software engineer", "rows": [_job(2), _job(3)],
             "meta": {"pages": 2, "verdict": "ok", "rows_seen": 2}},
            {"query": "backend developer", "rows": [_job(3), _job(4)],
             "meta": {"pages": 1, "verdict": "ok", "rows_seen": 2}},
        ],
        source="linkedin", window_hours=6, backbone_meta={"pages": 3, "verdict": "ok"})

    assert report["delivery_disabled"] is True
    assert report["measurement_valid"] is True
    assert report["totals"] == {
        "backbone_unique": 2, "residual_unique": 3, "union_unique": 4,
        "overlap": 1, "backbone_only": 1, "residual_only": 2,
        "backbone_union_coverage": 0.5, "backbone_capture_of_residual": 0.3333,
        "residual_gap_rate": 0.6667, "requests": 6,
    }
    assert [r["marginal_unique"] for r in report["residual_runs"]] == [1, 1]
    # Query names never become labels; only the reviewed field on job 2 is counted.
    assert report["role_families"] == {"role.backend": 1, "unassigned": 3}


def test_comparator_handles_empty_paths():
    report = compare_discovery_paths([], [], source="indeed", window_hours=6,
                                     backbone_meta={"verdict": "empty"})
    assert report["totals"]["union_unique"] == 0
    assert report["totals"]["backbone_union_coverage"] == 0.0
    assert report["totals"]["backbone_capture_of_residual"] is None


def test_failed_fetch_makes_the_measurement_explicitly_invalid():
    report = compare_discovery_paths(
        [], [{"query": "backend", "rows": [], "meta": {"verdict": "blocked"}}],
        source="linkedin", window_hours=6,
        backbone_meta={"verdict": "proxy_error"})
    assert report["measurement_valid"] is False
    assert report["invalid_reasons"] == ["backbone:proxy_error", "residual:backend:blocked"]
