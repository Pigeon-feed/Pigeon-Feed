from src.pipeline.location_contract import parse_location


def test_missing_global_location_stays_unknown_and_never_becomes_india():
    facts = parse_location(None)
    assert facts.india_eligibility == "unknown"
    assert facts.display == ""
    assert facts.location_source == "missing"


def test_board_context_proves_country_but_does_not_invent_a_place():
    facts = parse_location(None, india_context=True, location_source="board_context")
    assert facts.india_eligibility == "eligible"
    assert facts.india_eligibility_reason == "native_board_context"
    assert facts.places == () and facts.display == "India · location not specified"
    assert facts.location_resolution == "unresolved"


def test_structured_country_scopes_salt_lake_before_indian_alias_matching():
    facts = parse_location(
        "Salt Lake City, UT, US",
        structured_places=[{"name": "Salt Lake City", "state": "UT", "country_code": "US"}],
    )
    assert facts.india_eligibility == "ineligible"
    assert facts.places[0].country_code == "US"


def test_opaque_workday_summary_is_pending_not_foreign():
    facts = parse_location("2 Locations")
    assert facts.india_eligibility == "unknown"
    assert facts.india_eligibility_reason == "opaque_summary"


def test_structured_multi_place_and_hybrid_are_preserved():
    facts = parse_location(
        "2 Locations", work_mode="hybrid",
        structured_places=[{"city": "Bangalore", "country_code": "IN"},
                           {"city": "Pune", "country_code": "IN"}],
        location_source="detail",
    )
    assert facts.india_eligibility == "eligible"
    assert [p.city_id for p in facts.places] == ["bengaluru", "pune"]
    assert facts.display == "Bengaluru, Pune (Hybrid)"


def test_scalar_mixed_country_opening_keeps_both_and_is_india_eligible():
    facts = parse_location("Bangalore, Singapore")
    assert facts.india_eligibility == "eligible"
    assert {p.country_code for p in facts.places} == {"IN", "SG"}
    assert facts.location_scope == "multi_place"


def test_remote_scope_is_independent_from_physical_place():
    global_remote = parse_location("Remote, Worldwide")
    restricted = parse_location("Remote-US", allowed_country_codes=["US"])
    assert global_remote.india_eligibility == "eligible"
    assert global_remote.remote_scope == "global"
    assert restricted.india_eligibility == "ineligible"
    assert restricted.remote_scope == "restricted"


def test_anchored_detail_location_is_reused_without_scanning_unrelated_city_text():
    anchored = parse_location(
        None, detail_text="Our offices include Mumbai. This role is based in Bengaluru."
    )
    unrelated = parse_location(
        None, detail_text="Travel to Pune and collaborate with our Mumbai office."
    )
    assert [place.city_id for place in anchored.places] == ["bengaluru"]
    assert anchored.location_source == "job_description"
    assert unrelated.india_eligibility == "unknown" and unrelated.places == ()


def test_detail_remote_within_india_sets_remote_country_scope():
    facts = parse_location(None, detail_text="This role is Remote within India.")
    assert facts.work_mode == "remote"
    assert facts.remote_scope == "india"
    assert facts.india_eligibility == "eligible"
