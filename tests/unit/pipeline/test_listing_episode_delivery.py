"""C10: storage disposition and immediate-delivery permission are separate facts."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.base import RawJob
from src.pipeline.pipeline import ingest


NOW = datetime(2026, 9, 24, 6, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _jobs_outlive_the_wall_clock(monkeypatch):
    """mongomock applies TTL with the real clock while these tests run at a fixed past NOW, so a
    job must not "expire" from the per-job deliverable margin (pipeline.job_expiry) either."""
    from src.config import Config
    monkeypatch.setattr(Config, "JOB_KEEP_AFTER_DELIVERABLE_HOURS", 100 * 24.0, raising=False)


def _job(title="Backend Engineer", *, listing_id="job-1", published=NOW):
    return RawJob(
        title=title,
        raw_title=title,
        url=f"https://jobs.lever.co/acme/{listing_id}",
        company="Acme",
        location="Pune, Maharashtra, India",
        raw_location="Pune, Maharashtra, India",
        location_source="listing",
        published=published,
        source="lever.co",
        source_tag="ats:lever",
        source_listing_id=listing_id,
        source_account_id="lever:acme",
        identity_required=True,
        source_posted_value=published.isoformat(),
        publication_precision="exact",
        publication_provenance="lever.createdAt",
        role_evidence_raw=("Responsibilities: build reliable Python APIs and services. " * 8),
        role_evidence_source="lever_description",
    )


def _ingest(db, mocker, raw, *, now=NOW, submitted=None):
    if submitted is not None:
        mocker.patch("src.delivery.pusher.submit",
                     side_effect=lambda docs: submitted.extend(docs) or True)
    # Keep the intentionally 46-day-old first episode present in mongomock; its TTL index uses
    # wall-clock time, while these tests control pipeline time explicitly.
    return ingest([raw], db=db, now=now, retention_days=100)


def test_material_edit_inside_episode_updates_storage_but_never_pushes(mock_db, mocker):
    submitted = []
    first = _ingest(mock_db, mocker, _job(), submitted=submitted)
    assert first["pushed"] == 1
    stored = mock_db.jobs.find_one({})
    mock_db.jobs.update_one({"_id": stored["_id"]}, {"$set": {"delivered": True}})

    # Remove the best-effort ledger to exercise the database boundary, not its happy-path mask.
    mock_db.seen_jobs.delete_many({})
    submitted.clear()
    edited = _ingest(mock_db, mocker, _job("Platform Backend Engineer"), submitted=submitted)

    assert edited["written"] == 0
    assert edited["pushed"] == 0
    assert submitted == []
    stored = mock_db.jobs.find_one({"_id": stored["_id"]})
    assert stored["title"] == "Platform Backend Engineer"
    assert stored["delivered"] is True
    assert stored["listing_decision"] == "material_revision"


def test_undelivered_revision_remains_for_normal_delivery_worker(mock_db, mocker):
    _ingest(mock_db, mocker, _job())
    stored = mock_db.jobs.find_one({})
    assert stored["delivered"] is False
    mock_db.seen_jobs.delete_many({})

    stats = _ingest(mock_db, mocker, _job("Backend API Engineer"))

    assert stats["pushed"] == 0
    stored = mock_db.jobs.find_one({"_id": stored["_id"]})
    assert stored["title"] == "Backend API Engineer"
    assert stored["delivered"] is False


def test_missing_retained_job_is_not_accepted_as_a_revision(mock_db, mocker):
    _ingest(mock_db, mocker, _job())
    mock_db.jobs.delete_many({})
    mock_db.seen_jobs.delete_many({})
    submitted = []

    stats = _ingest(mock_db, mocker, _job("Backend API Engineer"), submitted=submitted)

    assert stats["written"] == 0
    assert stats["pushed"] == 0
    assert submitted == []
    assert mock_db.jobs.count_documents({}) == 0


def _age_listing_for_new_episode(db, *, days=46):
    db.source_listings.update_many({}, {"$set": {"last_observed_at": NOW - timedelta(days=days)}})
    db.seen_jobs.update_many({}, {
        "$set": {"last_delivery_eligible_at": NOW - timedelta(days=days)}})


def test_return_after_gap_creates_one_durable_episode_and_pushes_once(mock_db, mocker):
    _ingest(mock_db, mocker, _job(published=NOW - timedelta(days=46)),
            now=NOW - timedelta(days=46))
    old = mock_db.jobs.find_one({})
    mock_db.jobs.update_one({"_id": old["_id"]}, {"$set": {"delivered": True}})
    _age_listing_for_new_episode(mock_db)
    submitted = []

    returned = _ingest(mock_db, mocker, _job("Backend Engineer - New Opening"),
                       submitted=submitted)
    repeat = _ingest(mock_db, mocker, _job("Backend Engineer - New Opening"),
                     submitted=submitted)

    assert returned["written"] == 1
    assert returned["pushed"] == 1
    assert repeat["written"] == 0
    assert repeat["pushed"] == 0
    assert len(submitted) == 1
    stored = mock_db.jobs.find_one({"_id": old["_id"]})
    assert stored["delivery_episode_id"].startswith("episode:")
    assert stored["delivery_episode_state"] == "ready"
    assert stored["delivered"] is False
    listing = mock_db.source_listings.find_one({})
    assert listing["active_episode_id"] == stored["delivery_episode_id"]
    assert "pending_episode_id" not in listing


def test_failed_episode_write_stays_pending_and_retryable(mock_db, mocker):
    _ingest(mock_db, mocker, _job(published=NOW - timedelta(days=46)),
            now=NOW - timedelta(days=46))
    _age_listing_for_new_episode(mock_db)
    real_update = mock_db.jobs.update_one
    failed = {"once": False}

    def fail_episode_write(query, update, *args, **kwargs):
        if "delivery_episode_id" in query and not failed["once"]:
            failed["once"] = True
            raise RuntimeError("transient job write")
        return real_update(query, update, *args, **kwargs)

    mocker.patch.object(mock_db.jobs, "update_one", side_effect=fail_episode_write)
    with pytest.raises(RuntimeError, match="transient job write"):
        ingest([_job("Backend Engineer - Returned")], db=mock_db, now=NOW)

    listing = mock_db.source_listings.find_one({})
    assert listing.get("pending_episode_id", "").startswith("episode:")
    assert mock_db.jobs.find_one({})["delivery_episode_id"] is None

    mock_db.jobs.update_one.side_effect = real_update
    submitted = []
    retry = _ingest(mock_db, mocker, _job("Backend Engineer - Returned"), submitted=submitted)
    assert retry["written"] == 1
    assert retry["pushed"] == 1
    assert len(submitted) == 1


def test_concurrent_episode_observers_elect_one_immediate_delivery(mock_db):
    _ingest(mock_db, None,  # no pusher patch needed here
            _job(published=NOW - timedelta(days=46)), now=NOW - timedelta(days=46))
    _age_listing_for_new_episode(mock_db)
    raw = _job("Backend Engineer - Returned")
    prepared = ingest([raw], db=mock_db, now=NOW, deliverable=False)
    assert prepared["written"] == 1

    # Recreate the transition boundary and call the durable database contract concurrently.
    listing = mock_db.source_listings.find_one({})
    episode_id = listing["active_episode_id"]
    mock_db.source_listings.update_one(
        {"_id": listing["_id"]},
        {"$set": {"pending_episode_id": episode_id,
                  "episode_transition_claim_id": None},
         "$unset": {"active_episode_id": ""}},
    )
    doc = mock_db.jobs.find_one({})
    doc["listing_decision"] = "new_episode"
    doc["delivery_episode_id"] = None
    from src.database.schemas import JobSchema
    rows = [JobSchema(**doc), JobSchema(**doc)]

    def attempt(row):
        accepted, episodes = set(), set()
        count = mock_db.add_jobs([row], accepted_ids=accepted, new_episode_ids=episodes)
        return count, accepted, episodes

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, rows))

    assert sum(result[0] for result in results) == 1
    assert sum(len(result[1]) for result in results) == 1
    assert sum(len(result[2]) for result in results) == 1


def test_separate_native_ids_are_not_collapsed_by_episode_logic(mock_db):
    rows = [_job(listing_id="one"), _job(listing_id="two")]
    stats = ingest(rows, db=mock_db, now=NOW, deliverable=False)
    assert stats["written"] == 2
    assert mock_db.jobs.count_documents({}) == 2
    assert mock_db.source_listings.count_documents({}) == 2
