import pytest

from src.pipeline.experience_contract import build_experience_facts


@pytest.mark.parametrize("text,minimum,maximum,display", [
    ("Requires 2+ years of experience", 2.0, None, "2+ years"),
    ("1-3 years of experience required", 1.0, 3.0, "1-3 years"),
    ("Minimum 6 months experience", 0.5, None, "6 months"),
    ("0-2 years experience", 0.0, 2.0, "0-2 years"),
    ("No experience required", 0.0, None, "No experience required"),
])
def test_exact_jd_numeric_facts(text, minimum, maximum, display):
    facts = build_experience_facts(jd_text=text)
    assert (facts.minimum, facts.maximum, facts.display) == (minimum, maximum, display)
    assert facts.provenance == "jd_numeric"


def test_preferred_is_not_promoted_to_required():
    facts = build_experience_facts(jd_text="3 years preferred")
    assert facts.minimum == 3.0
    assert facts.semantic == "preferred"


def test_company_age_does_not_become_candidate_experience():
    facts = build_experience_facts(
        jd_text="For over 20 years, our clients have trusted us. No minimum is stated.")
    assert facts.minimum is None
    assert facts.provenance == "unknown"


def test_multiple_required_claims_choose_the_higher_grounded_minimum():
    facts = build_experience_facts(
        jd_text="Requires 2+ years overall. Must have 4+ years of Python experience.")
    assert facts.minimum == 4.0


def test_alternative_routes_choose_the_lower_valid_minimum():
    facts = build_experience_facts(
        jd_text="Requires 3+ years of Python or 1+ years of Go experience.")
    assert facts.minimum == 1.0


def test_explicit_hard_max_has_zero_minimum_and_is_marked_hard():
    facts = build_experience_facts(jd_text="Candidates with up to 2 years experience only.")
    assert (facts.minimum, facts.maximum) == (0.0, 2.0)
    assert facts.maximum_hard is True
    assert facts.display == "Up to 2 years"


def test_fresher_and_positive_required_minimum_is_a_conflict():
    facts = build_experience_facts(jd_text="Freshers welcome. Requires 2+ years experience.")
    assert facts.minimum == 2.0
    assert facts.explicit_zero is True
    assert facts.conflict is True
    assert facts.display is None


def test_structured_numeric_is_grounded_but_board_label_is_not():
    structured = build_experience_facts(
        source_value="2-4 years", source_raw="2-4 years",
        source_provenance="structured_numeric")
    label = build_experience_facts(
        source_value="Entry-level", source_raw="Entry-level",
        source_provenance="board_label")
    assert (structured.minimum, structured.maximum) == (2.0, 4.0)
    assert structured.display == "2-4 years"
    assert label.minimum is None and label.display is None


def test_missing_provenance_never_defaults_to_jd():
    facts = build_experience_facts(source_value="4+ years")
    assert facts.provenance == "unknown"
    assert facts.minimum is None
    assert facts.display is None
