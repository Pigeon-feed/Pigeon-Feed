from datetime import datetime, timezone


# The real current time: mongomock applies the TTL indexes (identity_decisions: 7 days) on the
# wall clock, so a fixed past date would expire the rows these tests read back.
NOW = datetime.now(timezone.utc).replace(microsecond=0)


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


# ------------------------------------------------------------------ storage (2026-09-29)
# Rejected listings were stored with ~1 KB of raw text and logged to identity_decisions: 99% of
# 150,181 audit rows and ~120,000 listing rows in the first production day, on a 512 MB tier.

def test_a_rejected_listing_keeps_only_a_slim_row_and_no_audit_row(mock_db):
    stub = _stub("abroad", "a")
    stub.update({"india_eligibility": "unknown", "raw_title": "Optical Engineer",
                 "raw_location": "Boston, MA", "raw_url": "https://jobs.example/1"})
    assert mock_db.classify_listing_stubs([stub], now=NOW)["abroad"] == "location_unknown"
    row = mock_db.source_listings.find_one({"source_listing_key": "abroad"})
    assert row["last_decision"] == "location_unknown" and row["source"] == "linkedin.com"
    assert "raw_title" not in row and "raw_url" not in row
    assert mock_db.identity_decisions.count_documents({}) == 0


def test_a_full_row_is_not_stripped_when_the_listing_turns_stale(mock_db):
    stub = _stub("one", "a")
    stub["raw_title"] = "Backend Engineer"
    assert mock_db.classify_listing_stubs([stub], now=NOW)["one"] == "new"
    stale = dict(stub, freshness_decision="stale")
    assert mock_db.classify_listing_stubs([stale], now=NOW)["one"] == "stale"
    row = mock_db.source_listings.find_one({"source_listing_key": "one"})
    assert row["raw_title"] == "Backend Engineer" and row["last_decision"] == "stale"


def test_a_slim_row_still_stops_a_re_dated_copy_from_counting_as_new(mock_db):
    stale = _stub("laundered", "a")
    stale["freshness_decision"] = "stale"
    mock_db.classify_listing_stubs([stale], now=NOW)
    redated = _stub("laundered", "b")                  # the same listing, now "fresh"
    assert mock_db.classify_listing_stubs([redated], now=NOW)["laundered"] != "new"


def test_listing_memory_and_audit_log_expire():
    from src.config import Config
    import mongomock
    from src.database.db import Database
    Database._instance = None
    with __import__("unittest.mock").mock.patch("src.database.db.MongoClient", mongomock.MongoClient):
        db = Database()
    info = {name: db.db[name].index_information() for name in
            ("source_listings", "delivery_identities", "identity_decisions")}
    days = Config.LISTING_LEDGER_TTL_DAYS
    assert days > Config.LEDGER_GAP_DAYS
    assert info["source_listings"]["source_listings_ttl"]["expireAfterSeconds"] == days * 86400
    assert info["delivery_identities"]["delivery_identities_ttl"]["expireAfterSeconds"] == (
        days * 86400)
    assert info["identity_decisions"]["identity_decisions_ttl"]["expireAfterSeconds"] == 7 * 86400
