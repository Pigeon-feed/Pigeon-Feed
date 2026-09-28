import pytest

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


# ---- 2026-09-28: employer-named places the contract left unresolved --------------------------
# Dev, last 24 h: 970 of 5,750 processed jobs had `places: []` and "unresolved" although the
# employer named a real place or said "Work from home". The raw strings below are real.


@pytest.mark.parametrize("raw", ["Work from home", "Remote", "Worldwide - Remote"])
def test_a_work_mode_with_no_place_is_resolved_not_unresolved(raw):
    facts = parse_location(raw, india_context=True)
    assert facts.work_mode == "remote"
    assert facts.places == ()
    assert facts.location_resolution == "resolved"
    assert facts.india_eligibility == "eligible"


def test_india_board_work_from_home_is_india_scoped_remote():
    facts = parse_location("Work from home", india_context=True)
    assert facts.remote_scope == "india"


@pytest.mark.parametrize("raw,city_id,state", [
    ("Nanakramguda", "hyderabad", "TS"),       # a locality names its metro
    ("Kukatpally", "hyderabad", "TS"),
    ("andheri", "mumbai", "MH"),
    ("Penamaluru", "vijayawada", "AP"),        # a Vijayawada suburb; Vijayawada is not a metro
    ("Ahmedabad", "ahmedabad", "GJ"),
    ("Indore", "indore", "MP"),
    ("Jaipur", "jaipur", "RJ"),
    ("Vadodara", "vadodara", "GJ"),
    ("Lucknow", "lucknow", "UP"),
    ("Chandigarh", "chandigarh", "CH"),
    ("Surat", "surat", "GJ"),
    ("Mohali", "mohali", "PB"),                # own city; the bot folds it into Chandigarh
    ("Faridabad", "faridabad", "HR"),          # own city; the bot folds it into Delhi NCR
    ("Gangtok", "gangtok", "SK"),
    ("Bhubaneswar", "bhubaneswar", "OD"),
    ("Ahmedabad(SG Highway +1)", "ahmedabad", "GJ"),
    ("Hyderbad", "hyderabad", "TS"),
])
def test_real_indian_places_resolve_to_a_city_with_a_state(raw, city_id, state):
    facts = parse_location(raw)
    assert facts.location_resolution == "resolved"
    assert [(p.kind, p.city_id, p.state_code, p.country_code) for p in facts.places] == [
        ("city", city_id, state, "IN")]
    assert facts.india_eligibility == "eligible"


def test_text_in_brackets_is_a_locality_not_a_second_city():
    facts = parse_location("Surat(Surat Navsari Road )")
    assert [p.city_id for p in facts.places] == ["surat"]


def test_multi_city_naukri_row_keeps_every_named_city_in_order():
    facts = parse_location("Bharuch, Dahej, Ankleshwar")
    assert [p.city_id for p in facts.places] == ["bharuch", "dahej", "ankleshwar"]
    assert facts.location_scope == "multi_place"


def test_a_state_only_row_is_a_state_place():
    facts = parse_location("Bihar")
    assert [(p.kind, p.state_code) for p in facts.places] == [("state", "BR")]


@pytest.mark.parametrize("raw", ["AREA", "Dwarka", "Kolar"])
def test_a_place_that_cannot_be_placed_confidently_stays_unresolved(raw):
    facts = parse_location(raw, india_context=True)
    assert facts.places == ()
    assert facts.location_resolution == "unresolved"


def test_extended_names_never_turn_a_foreign_row_into_an_india_row():
    scalar = parse_location("Salem, Oregon, United States")
    structured = parse_location(
        "Salem, OR", structured_places=[{"city": "Salem", "state": "OR", "country_code": "US"}])
    assert scalar.india_eligibility == "ineligible"
    assert [p.country_code for p in scalar.places] == ["US"]
    assert structured.india_eligibility == "ineligible"
    assert [p.country_code for p in structured.places] == ["US"]
