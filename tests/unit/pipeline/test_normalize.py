"""Uniform location + experience normalization (Phase 2 2a.2)."""
import pytest

from src.pipeline.normalize import normalize_location, normalize_experience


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
