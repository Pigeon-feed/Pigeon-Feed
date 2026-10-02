from datetime import datetime, timezone

from tests.conftest import set_listing_rows

NOW = datetime(2026, 9, 30, 6, 0, tzinfo=timezone.utc)


def _completed(db, key, **fields):
    """A listing whose detail was fetched and stored as a job."""
    db.filter_detail_candidates([{"source_listing_key": key, **fields}], now=NOW)
    set_listing_rows(db, key, processed_at=NOW)


def test_durable_listing_ledger_skips_unchanged_completed_details(mock_db):
    _completed(mock_db, "lever:acme:1", raw_title="Backend Engineer", raw_location="Pune, India")
    candidates = [{
        "source_listing_key": "lever:acme:1",
        "raw_title": " backend   engineer ",
        "raw_location": "PUNE, INDIA",
    }]
    assert mock_db.filter_detail_candidates(candidates, now=NOW) == set()
    observed = mock_db.listings.row("lever:acme:1")
    assert observed["last_decision"] == "unchanged" and observed["last_observed"] == NOW


def test_new_unprocessed_or_materially_revised_listing_needs_detail(mock_db):
    mock_db.filter_detail_candidates([{"source_listing_key": "lever:acme:unprocessed",
                                       "raw_title": "Engineer", "raw_location": "Pune"}],
                                     now=NOW)
    _completed(mock_db, "lever:acme:changed", raw_title="Engineer", raw_location="Pune")
    candidates = [
        {"source_listing_key": "lever:acme:new", "raw_title": "Engineer",
         "raw_location": "Pune"},
        {"source_listing_key": "lever:acme:unprocessed", "raw_title": "Engineer",
         "raw_location": "Pune"},
        {"source_listing_key": "lever:acme:changed", "raw_title": "Senior Engineer",
         "raw_location": "Pune"},
    ]
    assert mock_db.filter_detail_candidates(candidates, now=NOW) == {
        "lever:acme:new", "lever:acme:unprocessed", "lever:acme:changed"}


def test_only_fields_the_adapter_sent_are_compared(mock_db):
    """Workday sends title + location only. A field it does not send cannot look changed."""
    _completed(mock_db, "wd:1", raw_title="Engineer", raw_location="Pune",
               source_posted_value="Posted Today", raw_url="https://x/1")
    assert mock_db.filter_detail_candidates(
        [{"source_listing_key": "wd:1", "raw_title": "Engineer", "raw_location": "Pune"}],
        now=NOW) == set()
