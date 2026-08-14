"""M4: the staffing-shell mark (apply the blocklist to jobs, as a MARK not a drop).

The job is fully ingested and delivered; `staffing_shell` just records that the
company matches the recruiter/staffing blocklist. Modes read the mark later.
"""
from datetime import datetime, timezone

from src.adapters.base import RawJob
from src.pipeline import pipeline

NOW = datetime(2026, 8, 12, tzinfo=timezone.utc)


def _raw(**kw):
    d = dict(title="Software Engineer", url="https://x/j", company="Acme",
             location="Bengaluru, India", source="greenhouse.io", source_tag="board", extra="")
    d.update(kw)
    return RawJob(**d)


def test_staffing_shell_company_is_marked_not_dropped():
    raw = _raw(company="Tech Consulting Services")
    schema = pipeline.to_schema(raw, "software", status="processed",
                                expire_at=NOW, now=NOW)
    assert schema.staffing_shell is True
    # marked, not cleaned: the doc still ingests with its real fields
    assert schema.company == "Tech Consulting Services"


def test_clean_company_is_not_marked():
    schema = pipeline.to_schema(_raw(company="Acme Corp"), "software",
                                status="processed", expire_at=NOW, now=NOW)
    assert schema.staffing_shell is False


def test_blank_company_is_not_marked():
    schema = pipeline.to_schema(_raw(company=None), "software",
                                status="processed", expire_at=NOW, now=NOW)
    assert schema.staffing_shell is False


def test_mark_survives_ingest():
    from tests.unit.pipeline.test_pipeline import _FakeDB
    db = _FakeDB()
    stats = pipeline.ingest([_raw(company="Manpower Staffing Solutions")],
                            source_scoped=False, db=db, now=NOW)
    assert stats["written"] == 1
    assert db.added[0].staffing_shell is True