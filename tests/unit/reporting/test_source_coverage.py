from datetime import datetime, timezone

from src.reporting.source_coverage import (adapter_family, build_coverage_report,
                                           select_calibration_rows)


NOW = datetime(2026, 9, 5, tzinfo=timezone.utc)


def _job(i, source, key=None, current=True, **extra):
    row = {"_id": str(i), "dedup_key": key or f"k{i}", "source": source,
           "embedding": b"vector", "embedding_status": "done",
           "embedding_version": "e1", "embedded_text_version": "t1",
           "raw_title": "Engineer", "raw_location": "India", "location_source": "source",
           "retrieval_target_id": f"target-{i}", "retrieval_vocabulary_version": "q1"}
    if not current:
        row["embedding_version"] = "old"
    row.update(extra)
    return row


def test_source_family_mapping_covers_every_live_adapter_family():
    assert adapter_family("greenhouse.io") == "ats"
    assert adapter_family("myworkdayjobs.com") == "workday"
    assert adapter_family("internshala.com") == "niche"
    assert adapter_family("naukri.com") == "jobspy"


def test_report_requires_all_four_families_and_measures_cross_source_overlap():
    jobs = [_job(1, "greenhouse.io", "same"), _job(2, "indeed.com", "same"),
            _job(3, "myworkdayjobs.com"), _job(4, "internshala.com")]
    report = build_coverage_report(
        jobs, environment="fixture", since=NOW, until=NOW,
        embedding_version="e1", text_version="t1", vocabulary_version="q1")
    assert report["missing_required_families"] == []
    assert report["totals"] == {"documents": 4, "fresh_unique_jobs": 3,
                                "cross_source_overlap_keys": 1}
    assert report["adapter_families"]["ats"]["current_embedding_rate"] == 1.0


def test_export_deduplicates_and_rejects_stale_embeddings():
    jobs = [_job(1, "greenhouse.io", "same"), _job(2, "indeed.com", "same"),
            _job(3, "internshala.com", current=False)]
    rows = select_calibration_rows(jobs, embedding_version="e1", text_version="t1")
    assert [(r["dedup_key"], r["adapter_family"]) for r in rows] == [("same", "ats")]
