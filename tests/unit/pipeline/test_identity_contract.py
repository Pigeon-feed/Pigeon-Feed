from types import SimpleNamespace

from src.pipeline.identity import canonicalize_url, cluster_identities, derive


def test_native_identity_survives_title_location_and_url_edits():
    first = derive(SimpleNamespace(source="greenhouse.io", source_account_id="acme",
                                   source_listing_id="123", url="https://x/jobs/a",
                                   canonical_apply_url=None, employer_requisition_id=None,
                                   identity_required=True))
    edited = derive(SimpleNamespace(source="greenhouse.io", source_account_id="acme",
                                    source_listing_id="123", url="https://x/jobs/new-title",
                                    canonical_apply_url=None, employer_requisition_id=None,
                                    identity_required=True))
    assert first.source_listing_key == edited.source_listing_key


def test_same_native_id_on_two_tenants_does_not_collide():
    def item(account):
        return derive(SimpleNamespace(source="workday", source_account_id=account,
                                      source_listing_id="JR-1", url="https://x/job/JR-1",
                                      canonical_apply_url=None, employer_requisition_id=None,
                                      identity_required=True))
    assert item("tenant-a").source_listing_key != item("tenant-b").source_listing_key


def test_required_missing_id_is_visible_and_non_deliverable():
    facts = derive(SimpleNamespace(source="linkedin.com", source_account_id="linkedin",
                                   source_listing_id=None, url="https://linkedin.com/jobs/view/x",
                                   canonical_apply_url=None, employer_requisition_id=None,
                                   identity_required=True))
    assert facts.identity_status == "identity_unresolved"
    assert facts.source_listing_key is None


def test_canonical_url_drops_trackers_but_preserves_identity_parameters():
    value = canonicalize_url("https://EXAMPLE.com/job/?utm_source=x&gh_jid=42&ref=mail")
    assert value == "https://example.com/job?gh_jid=42"


def test_substantive_same_source_advert_gets_stable_high_precision_campaign():
    evidence = ("Build and maintain Python APIs, database schemas, background workers, "
                "observability, incident response, and production service reliability. " * 2)
    first = SimpleNamespace(source="linkedin.com", source_account_id=None,
                            source_listing_id="1", url="https://linkedin.com/jobs/view/1",
                            canonical_apply_url=None, employer_requisition_id=None,
                            identity_required=True, company="Acme", title="Backend Engineer",
                            role_evidence_raw=evidence)
    second = SimpleNamespace(**{**first.__dict__, "source_listing_id": "2",
                                "url": "https://linkedin.com/jobs/view/2"})
    location = {"places": [{"place_id": "IN-KA-BENGALURU"}],
                "work_mode": "hybrid", "remote_scope": None}
    a = cluster_identities(first, derive(first), location)
    b = cluster_identities(second, derive(second), location)
    assert a["campaign_episode_id"] == b["campaign_episode_id"]
    assert a["delivery_identity"] == b["delivery_identity"]


def test_title_only_never_creates_an_opening_or_campaign_cluster():
    raw = SimpleNamespace(source="linkedin.com", source_account_id=None,
                          source_listing_id="1", url="https://linkedin.com/jobs/view/1",
                          canonical_apply_url=None, employer_requisition_id=None,
                          identity_required=True, company="Acme", title="Backend Engineer",
                          role_evidence_raw="")
    clusters = cluster_identities(raw, derive(raw), {"places": [], "work_mode": "unknown",
                                                      "remote_scope": None})
    assert clusters["opening_id"] is None
    assert clusters["campaign_episode_id"] is None
    assert clusters["delivery_identity"].startswith("listing:")
