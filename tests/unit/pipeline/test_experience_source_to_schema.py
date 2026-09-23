from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.base import RawJob
from src.pipeline.pipeline import to_schema


NOW = datetime(2026, 9, 24, 8, tzinfo=timezone.utc)


def _schema(**values):
    raw = RawJob(
        title=values.pop("title", "Backend Developer"),
        url="https://example.test/jobs/1", company="Acme", location="Pune, India",
        published=NOW, source="fixture.test", **values)
    return to_schema(raw, status="processed", expire_at=NOW + timedelta(days=14), now=NOW)


def test_smartrecruiters_label_only_stays_weak_and_non_numeric():
    job = _schema(experience="Entry-level", experience_raw="Entry-level",
                  experience_source="board_label")
    assert job.experience_provenance == "board_label"
    assert job.experience_min is None
    assert job.experience_display is None


def test_numeric_jd_reaches_canonical_schema_as_grounded():
    job = _schema(
        experience="2+ years", experience_raw="2+ years",
        experience_source="jd_numeric",
        role_evidence_raw="Responsibilities: Build APIs. Requires 2+ years experience.")
    assert (job.experience_min, job.experience_max) == (2.0, None)
    assert job.experience_semantic == "required"
    assert job.experience_provenance == "jd_numeric"
    assert job.experience_display == "2+ years"


@pytest.mark.parametrize("source", ["internshala", "unstop"])
def test_niche_fresher_context_is_context_not_a_structured_number(source):
    job = _schema(
        title="Software Internship", job_type="Internship",
        experience="Entry-level", experience_raw="Entry-level",
        experience_source="derived_context", source_tag=f"niche:{source}")
    assert job.experience_provenance == "derived_context"
    assert job.experience_min is None
    assert job.experience_display is None


def test_structured_numeric_and_exact_months_survive():
    structured = _schema(experience="1-3 years", experience_raw="1-3 years",
                         experience_source="structured_numeric")
    months = _schema(
        experience="6 months", experience_raw="6 months",
        experience_source="jd_numeric",
        role_evidence_raw="Minimum 6 months experience is required.")
    assert (structured.experience_min, structured.experience_max) == (1.0, 3.0)
    assert structured.experience_provenance == "structured_numeric"
    assert months.experience_min == 0.5
    assert months.experience_display == "6 months"


def test_title_and_missing_provenance_never_become_numeric_truth():
    inferred = _schema(title="Senior Backend Engineer")
    missing = _schema(experience="4+ years", experience_raw="4+ years")
    assert inferred.experience_provenance == "title"
    assert inferred.experience_min is None
    assert missing.experience_provenance == "unknown"
    assert missing.experience_min is None
