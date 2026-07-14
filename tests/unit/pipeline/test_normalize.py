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
