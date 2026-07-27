"""Experience inference (guess_experience) + the intern-detection / relative-date
edge cases the code audit flagged.

guess_experience previously used naive substring lists, so seniority words hiding
inside other words leaked: "Internal" matched "intern" (-> Entry-level),
"Associate"/"Manager" etc. The audit replaced them with word-bounded regexes.
"""
import re
from datetime import datetime, timezone

import pytest

from src.pipeline.categorize import guess_experience
from src.pipeline.ghost import parse_relative_date
# intern-detection moved into normalize.normalize_job_type (was pipeline._INTERN_RE)
from src.pipeline.normalize import _JOBTYPE_INTERN_RE as _INTERN_RE


class TestGuessExperience:
    @pytest.mark.parametrize("title,expected", [
        ("Data Science Intern", "Entry-level"),
        ("Graduate Engineer Trainee", "Entry-level"),
        ("New Grad Software Engineer", "Entry-level"),
        ("Junior Developer", "Entry-level"),
        ("Senior Associate", "Senior-level"),
        ("Staff Engineer", "Senior-level"),
        ("Principal Architect", "Senior-level"),
    ])
    def test_bounded_matches(self, title, expected):
        assert guess_experience(title) == expected

    @pytest.mark.parametrize("title", [
        "Internal Tools Engineer",     # "intern" inside "Internal" must NOT match
        "International Sales Lead-in",  # substring traps
        "Backend Engineer",
        "Product Manager",             # bare "manager" must NOT trigger seniority
        "Cloud Architect",             # bare "architect" must NOT trigger seniority
        "Engineering Manager",         # bare "manager" must NOT trigger seniority
    ])
    def test_no_false_seniority(self, title):
        # bounded regex must not fire on embedded substrings -> falls through to None
        assert guess_experience(title) != "Senior-level"

    def test_years_extracted(self):
        assert guess_experience("Software Engineer (5+ years)") == "5+ years"
        assert guess_experience("Backend Dev 3-5 years") == "3+ years"

    def test_untagged_title_is_none(self):
        assert guess_experience("Software Engineer") is None


class TestInternDetection:
    @pytest.mark.parametrize("title,is_intern", [
        ("Data Science Intern", True),
        ("Software Internship", True),
        ("Internal Tools Engineer", False),   # word-bounded: not "internal"
        ("International Analyst", False),
        ("Backend Engineer", False),
    ])
    def test_intern_regex_bounded(self, title, is_intern):
        assert bool(_INTERN_RE.search(title)) is is_intern


class TestRelativeDateYear:
    def test_year_unit_parsed(self):
        now = datetime(2026, 7, 1, tzinfo=timezone.utc)
        got = parse_relative_date("Posted 1 year ago", now)
        assert got is not None
        # ~365 days back
        assert (now - got).days == 365

    def test_none_for_unparseable(self):
        assert parse_relative_date("sometime recently", datetime.now(timezone.utc)) is None
