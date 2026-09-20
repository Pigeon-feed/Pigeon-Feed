from datetime import datetime, timezone

from src.adapters.base import RawJob
from src.pipeline.pipeline import ingest


def _lever_job(now):
    return RawJob(
        title="Backend Engineer",
        url="https://jobs.lever.co/acme/abc",
        company="Acme",
        location="Pune, Maharashtra, India",
        published=now,
        source="lever.co",
        raw_title="Backend Engineer",
        raw_location="Pune, Maharashtra, India",
        location_source="listing",
        source_listing_id="abc",
        source_account_id="le:acme",
        identity_required=True,
        source_posted_value=now.isoformat(),
        publication_precision="exact",
        publication_provenance="lever.createdAt",
        role_evidence_raw=("Responsibilities: build reliable Python APIs and services. " * 8),
        role_evidence_source="lever_description",
    )


def test_unchanged_listing_never_reparses_description(mock_db, mocker):
    now = datetime.now(timezone.utc)
    mocker.patch.object(mock_db, "dedup_and_ledger", side_effect=lambda rows, **_: (rows, 0))

    def add_jobs(rows, inserted_ids=None, accepted_ids=None, **_):
        ids = {str(row.id) for row in rows}
        if inserted_ids is not None:
            inserted_ids.update(ids)
        if accepted_ids is not None:
            accepted_ids.update(ids)
        return len(rows)

    mocker.patch.object(mock_db, "add_jobs", side_effect=add_jobs)
    mocker.patch.object(mock_db, "record_seen_jobs")
    first = ingest([_lever_job(now)], db=mock_db, now=now, deliverable=False)
    assert first["written"] == 1

    parse = mocker.patch("src.pipeline.pipeline.extract_experience_from_jd",
                         side_effect=AssertionError("unchanged evidence was reparsed"))
    second = ingest([_lever_job(now)], db=mock_db, now=now, deliverable=False)

    assert second["dropped"]["unchanged"] == 1
    parse.assert_not_called()
