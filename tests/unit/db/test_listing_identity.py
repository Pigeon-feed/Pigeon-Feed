from datetime import datetime, timezone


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


def test_new_native_id_in_same_evidence_backed_campaign_is_suppressed_but_retained(mock_db):
    campaign = "campaign:stable"
    first = _stub("one", "a", delivery=campaign, campaign=campaign)
    assert mock_db.classify_listing_stubs([first], now=NOW)["one"] == "new"
    mock_db.delivery_identities.insert_one({
        "delivery_identity": campaign, "last_eligible_occurrence_at": NOW,
    })
    second = _stub("two", "b", delivery=campaign, campaign=campaign)
    decision = mock_db.classify_listing_stubs([second], now=NOW)["two"]
    assert decision == "confirmed_repost_campaign"
    assert mock_db.source_listings.find_one({"source_listing_key": "two"}) is not None


def test_missing_required_identity_is_a_durable_bounded_decision(mock_db):
    stub = _stub("unresolved:abc", "x")
    stub.update({"source_listing_key": None, "source_listing_id": None,
                 "identity_status": "identity_unresolved", "delivery_identity": None})
    assert mock_db.classify_listing_stubs([stub], now=NOW)["unresolved:abc"] == "identity_unresolved"
    row = mock_db.identity_decisions.find_one({"observation_key": "unresolved:abc"})
    assert row["decision"] == "identity_unresolved"
