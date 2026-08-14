"""Uniform location + experience normalization (Phase 2 2a.2)."""
import pytest

from src.pipeline.normalize import (normalize_location, normalize_experience,
                                    normalize_job_type, canonical_job_types)


class TestNormalizeLocation:
    @pytest.mark.parametrize("raw,expected", [
        ("Bengaluru, India", "Bangalore"),
        ("Bangalore, Karnataka", "Bangalore"),
        ("Gurugram", "Gurgaon"),
        ("New Delhi", "Delhi"),
        ("Bombay", "Mumbai"),
        ("Pune, Maharashtra", "Pune"),
        ("Remote - Anywhere", "Remote"),
        ("Work From Home", "Remote"),
        ("Hybrid", "Hybrid"),
        ("Hybrid - Bangalore", "Bangalore (Hybrid)"),
        ("", "India"),
        ("India", "India"),
        (None, "India"),
        ("Timbuktu", "Timbuktu"),
    ])
    def test_cases(self, raw, expected):
        assert normalize_location(raw) == expected

    def test_internal_not_treated_as_intern(self):
        # sanity: location normalizer never touches experience keywords
        assert normalize_location("Internal Campus, Chennai") == "Chennai"


class TestMultiCityLocation:
    """A multi-city posting used to collapse to ONE city picked by _CITY_CANON's dict order
    rather than by where the city appeared, so "Bangalore, Mumbai" became "Mumbai" and the
    Bangalore user scored 0.4 on a job posted for Bangalore. Multi-city is routine here:
    Internshala renders "Gurgaon , Delhi", Unstop returns up to 8 in jobDetail.locations."""

    @pytest.mark.parametrize("raw,expected", [
        ("Bangalore, Mumbai", "Bangalore, Mumbai"),
        ("Mumbai, Bangalore", "Mumbai, Bangalore"),
        ("Pune, Mumbai", "Pune, Mumbai"),
        ("Coimbatore, Bangalore", "Coimbatore, Bangalore"),
        ("Delhi, Bangalore, Pune", "Delhi, Bangalore, Pune"),
        ("Gurgaon , Delhi", "Gurgaon, Delhi"),
        ("Bangalore,Mumbai,Pune", "Bangalore, Mumbai, Pune"),
    ])
    def test_every_city_is_kept_in_source_order(self, raw, expected):
        assert normalize_location(raw) == expected

    def test_single_city_is_unchanged(self):
        assert normalize_location("Bangalore") == "Bangalore"

    def test_duplicate_and_nested_variants_collapse_once(self):
        # "Navi Mumbai" and "Mumbai" are the same canonical city; it appears once, at its
        # earliest mention.
        assert normalize_location("Mumbai , Thane , Navi Mumbai") == "Mumbai"
        assert normalize_location("Bengaluru, Bangalore") == "Bangalore"

    def test_hybrid_marks_the_whole_list(self):
        assert normalize_location("Bangalore, Mumbai (Hybrid)") == "Bangalore, Mumbai (Hybrid)"

    def test_long_lists_are_capped(self):
        raw = "Bangalore, Gurgaon, Hyderabad, Kolkata, Mumbai, Navi Mumbai, Noida, Pune"
        out = normalize_location(raw)
        assert out.count(",") == 5, "kept at most 6 cities"
        assert out.startswith("Bangalore"), "the cap trims the tail, not the head"


class TestNationwideLocation:
    """"Across India" used to have its country stripped and the remainder title-cased, producing
    the display value "Across" -- which means nothing to a reader and matches no user's city."""

    @pytest.mark.parametrize("raw", ["Across India", "All India", "PAN India", "Pan-India",
                                     "India", "  india  "])
    def test_nationwide_reads_as_india(self, raw):
        assert normalize_location(raw) == "India"

    def test_anywhere_in_india_reads_as_remote(self):
        """Not a nationwide-onsite posting: "anywhere" is a location-flexibility marker, and
        Remote is both the honest reading and the more useful one for matching."""
        assert normalize_location("Anywhere in India") == "Remote"

    def test_an_unknown_city_is_still_preserved(self):
        # stripping ", India" must not swallow a real (if unrecognised) place name
        assert normalize_location("Timbuktu, India") == "Timbuktu"


class TestNormalizeExperience:
    @pytest.mark.parametrize("raw,expected", [
        ("2-4 yrs", "2-4 years"),
        ("2 to 4 years", "2-4 years"),
        ("5+ years", "5+ years"),
        ("3 years", "3+ years"),
        ("Freshers", "Entry-level"),
        ("Fresher / Intern", "Entry-level"),
        ("Interns", "Entry-level"),
        ("Senior", "Senior-level"),
    ])
    def test_direct(self, raw, expected):
        assert normalize_experience(raw, "") == expected

    def test_internal_title_is_not_entry(self):
        # "Internal" must not read as intern (the audit bug, guarded here too)
        assert normalize_experience("", "Internal Tools Engineer") != "Entry-level"

    def test_nullish_falls_back_to_title(self):
        assert normalize_experience("Not disclosed", "Data Science Intern") == "Entry-level"
        assert normalize_experience("null", "Senior Backend Engineer") == "Senior-level"

    def test_missing_both_is_none(self):
        assert normalize_experience("", "Software Engineer") is None


class TestIndeedStateCodes:
    """Indeed writes a location as "TN, IN" when it has no city for the job. That title-cased
    into "Tn, In" -- unreadable, and matching nobody: a Chennai user scored 0.4 on a Tamil Nadu
    job. Expanding the code to the state NAME is truthful and useful, because the bot's own
    location map already turns "tamil nadu" into chennai and "karnataka" into bangalore."""

    @pytest.mark.parametrize("raw,expected", [
        ("TN, IN", "Tamil Nadu"),
        ("MH, IN", "Maharashtra"),
        ("TS, IN", "Telangana"),
        ("KA, IN", "Karnataka"),
        ("DL, IN", "Delhi"),
        ("WB, IN", "West Bengal"),
        ("UP, IN", "Uttar Pradesh"),
    ])
    def test_state_codes_expand(self, raw, expected):
        assert normalize_location(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("Bengaluru, KA, IN", "Bangalore"),
        ("New Delhi, DL, IN", "Delhi"),
        ("Pune, MH, IN", "Pune"),
    ])
    def test_a_real_city_still_wins_over_the_state(self, raw, expected):
        assert normalize_location(raw) == expected

    def test_the_bare_country_code_is_india(self):
        assert normalize_location("IN") == "India"

    def test_remote_still_wins(self):
        assert normalize_location("Remote, IN") == "Remote"

    def test_a_two_letter_token_without_the_country_is_left_alone(self):
        """The expansion is only reachable after an explicit India marker is stripped, so there
        is no risk of reading a state code out of a non-Indian string."""
        assert normalize_location("TN") == "Tn"

    def test_the_state_expands_with_the_full_country_name_too(self):
        assert normalize_location("TN, India") == "Tamil Nadu"


class TestCanonicalJobTypes:
    """The canonical TYPE SET (M1 gate input). The display string keeps the raw value; this is
    the gate's readable form. The full live-corpus table lives in test_jobtype_contract.py."""

    @pytest.mark.parametrize("raw,expected", [
        ("Full-time", ["full_time"]),
        ("fulltime", ["full_time"]),
        ("Permanent", ["full_time"]),
        ("Internship", ["internship"]),
        ("Apprentice", ["apprenticeship"]),
        ("Part-time", ["part_time"]),
        ("parttime", ["part_time"]),
        ("Contract", ["contract"]),
        ("Fixed term", ["contract"]),
        (None, ["full_time"]),
        ("", ["full_time"]),
        ("2", ["full_time"]),                        # Keka-style numeric enum code
        ("fulltime, internship", ["full_time", "internship"]),
        ("parttime, fulltime", ["full_time", "part_time"]),
        ("Contract Full time", ["full_time", "contract"]),
        ("Full-time or Part-time", ["full_time", "part_time"]),
        ("Full-Time | Remote", ["full_time"]),       # work-mode half discarded, type kept
        ("Mid-Senior Level", ["unknown"]),           # seniority label, not a type
        ("Hybrid", ["unknown"]),                     # work mode, not a type
        ("volunteer, internship", ["internship"]),   # unclassifiable half dropped, intern kept
        ("Other", ["unknown"]),
    ])
    def test_canonical_mapping(self, raw, expected):
        assert canonical_job_types(raw, "") == expected

    def test_intern_in_title_always_wins(self):
        assert canonical_job_types("Full-time", "Software Engineer Intern") == ["internship"]
        assert canonical_job_types(None, "Data Science Internship") == ["internship"]

    def test_word_boundary_intern(self):
        """'internal'/'international' must not read as internship (the audit bug family)."""
        assert canonical_job_types("Full-time", "Internal Tools Engineer") == ["full_time"]

    def test_display_and_canonical_agree_on_the_intern_title(self):
        assert normalize_job_type("Full-time", "SDE Intern") == "Internship"
        assert canonical_job_types("Full-time", "SDE Intern") == ["internship"]
