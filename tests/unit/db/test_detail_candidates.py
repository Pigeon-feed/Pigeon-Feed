from datetime import datetime, timezone


def test_durable_listing_ledger_skips_unchanged_completed_details(mock_db):
    mock_db.source_listings.insert_one({
        "source_listing_key": "lever:acme:1",
        "last_processed_at": datetime.now(timezone.utc),
        "raw_title": "Backend Engineer",
        "raw_location": "Pune, India",
    })
    candidates = [{
        "source_listing_key": "lever:acme:1",
        "raw_title": " backend   engineer ",
        "raw_location": "PUNE, INDIA",
    }]
    assert mock_db.filter_detail_candidates(candidates) == set()
    observed = mock_db.source_listings.find_one({"source_listing_key": "lever:acme:1"})
    assert observed["last_decision"] == "unchanged" and observed["last_observed_at"]


def test_new_unprocessed_or_materially_revised_listing_needs_detail(mock_db):
    mock_db.source_listings.insert_many([
        {"source_listing_key": "lever:acme:unprocessed",
         "raw_title": "Engineer", "raw_location": "Pune"},
        {"source_listing_key": "lever:acme:changed",
         "last_processed_at": datetime.now(timezone.utc),
         "raw_title": "Engineer", "raw_location": "Pune"},
    ])
    candidates = [
        {"source_listing_key": "lever:acme:new", "raw_title": "Engineer",
         "raw_location": "Pune"},
        {"source_listing_key": "lever:acme:unprocessed", "raw_title": "Engineer",
         "raw_location": "Pune"},
        {"source_listing_key": "lever:acme:changed", "raw_title": "Senior Engineer",
         "raw_location": "Pune"},
    ]
    assert mock_db.filter_detail_candidates(candidates) == {
        "lever:acme:new", "lever:acme:unprocessed", "lever:acme:changed"}
