from datetime import datetime, timedelta, timezone
from types import SimpleNamespace


NOW = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)


def _stub(key, fingerprint, *, delivery=None, campaign=None):
    return {
        "observation_key": key,
        "source": "linkedin.com",
        "source_account_id": None,
        "source_listing_id": key,
        "source_listing_key": key,
        "identity_status": "resolved",
        "identity_contract_version": "source-listing/v1",
        "india_eligibility": "eligible",
        "freshness_decision": "fresh",
        "summary_fingerprint": fingerprint,
        "summary_fingerprint_version": "listing-summary/v1",
        "content_fingerprint": "content:x" if campaign else None,
        "opening_id": None,
        "campaign_episode_id": campaign,
        "delivery_identity": delivery or f"listing:{key}",
    }


def test_exact_listing_poll_and_material_revision_are_distinct(mock_db):
    assert mock_db.classify_listing_stubs([_stub("one", "a")], now=NOW)["one"] == "new"
    mock_db.source_listings.update_one(
        {"source_listing_key": "one"}, {"$set": {"last_processing_fingerprint": "a"}})
    assert mock_db.classify_listing_stubs([_stub("one", "a")], now=NOW)["one"] == "unchanged"
    assert mock_db.classify_listing_stubs([_stub("one", "b")], now=NOW)["one"] == "material_revision"


def _processed(db, key, *, at):
    """What mark_source_listings_processed leaves behind for a stored listing."""
    db.source_listings.update_one({"source_listing_key": key},
                                  {"$set": {"last_processed_at": at}})


def _opening(key, fingerprint, opening="opening:acme-req-17"):
    stub = _stub(key, fingerprint, delivery=opening)
    stub["opening_id"] = opening
    return stub


def test_new_native_id_in_same_evidence_backed_campaign_is_suppressed_but_retained(mock_db):
    campaign = "campaign:stable"
    first = _stub("one", "a", delivery=campaign, campaign=campaign)
    assert mock_db.classify_listing_stubs([first], now=NOW)["one"] == "new"
    _processed(mock_db, "one", at=NOW)
    second = _stub("two", "b", delivery=campaign, campaign=campaign)
    decision = mock_db.classify_listing_stubs([second], now=NOW)["two"]
    assert decision == "confirmed_repost_campaign"
    assert mock_db.source_listings.find_one({"source_listing_key": "two"}) is not None


def test_same_opening_on_a_new_listing_inside_the_gap_is_not_sent_again(mock_db):
    assert mock_db.classify_listing_stubs([_opening("one", "a")], now=NOW)["one"] == "new"
    _processed(mock_db, "one", at=NOW - timedelta(days=44))
    decision = mock_db.classify_listing_stubs([_opening("two", "b")], now=NOW)["two"]
    assert decision == "confirmed_same_opening"
    assert mock_db.source_listings.find_one({"source_listing_key": "two"}) is not None


def test_same_opening_after_the_gap_is_new_again(mock_db):
    mock_db.classify_listing_stubs([_opening("one", "a")], now=NOW)
    _processed(mock_db, "one", at=NOW - timedelta(days=46))
    assert mock_db.classify_listing_stubs([_opening("two", "b")], now=NOW)["two"] == "new"


def test_a_listing_that_was_seen_but_never_stored_does_not_block_the_opening(mock_db):
    """Only processed listings count: a stub that was rejected or failed before add_jobs
    has no last_processed_at, so the opening was never stored and must stay deliverable."""
    mock_db.classify_listing_stubs([_opening("one", "a")], now=NOW)
    assert mock_db.classify_listing_stubs([_opening("two", "b")], now=NOW)["two"] == "new"


def test_two_new_listings_of_one_opening_in_one_batch_send_once(mock_db):
    decisions = mock_db.classify_listing_stubs(
        [_opening("one", "a"), _opening("two", "b")], now=NOW)
    assert decisions == {"one": "new", "two": "confirmed_same_opening"}


def test_the_processing_write_is_what_makes_the_opening_active(mock_db):
    mock_db.classify_listing_stubs([_opening("one", "a")], now=NOW)
    schema = SimpleNamespace(source_listing_key="one", summary_fingerprint="a",
                             listing_decision="new", content_fingerprint=None,
                             delivery_identity="opening:acme-req-17")
    mock_db.mark_source_listings_processed([schema], now=NOW)
    assert mock_db.classify_listing_stubs([_opening("two", "b")], now=NOW)["two"] ==         "confirmed_same_opening"
    assert "delivery_identities" not in mock_db.db.list_collection_names()


def test_the_lookup_index_covers_only_processed_listings(mock_db):
    index = mock_db.source_listings.index_information()["processed_delivery_identity"]
    assert index["key"] == [("delivery_identity", 1), ("last_processed_at", 1)]
    assert index["partialFilterExpression"] == {"last_processed_at": {"$exists": True}}


def test_missing_required_identity_is_a_bounded_decision(mock_db):
    stub = _stub("unresolved:abc", "x")
    stub.update({"source_listing_key": None, "source_listing_id": None,
                 "identity_status": "identity_unresolved", "delivery_identity": None})
    assert mock_db.classify_listing_stubs([stub], now=NOW)["unresolved:abc"] == "identity_unresolved"
