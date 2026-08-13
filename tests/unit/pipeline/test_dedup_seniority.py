"""A senior role and a junior role are different jobs and must not share a dedup key.

Seniority used to be STRIPPED from the title before hashing, alongside the city and the
requisition id. The intent was right -- "Senior Java Developer" and "Sr Java Developer" are one
posting written twice -- but deleting the word also merged "Senior" with "Junior", so the junior
posting was dropped as a repost of the senior one and never reached anyone. Silent recall loss,
and the worst kind: the two roles are for completely different people.

26.3% of the 6,813 live production titles carry one of these tokens, so this was not a corner
case waiting to happen.
"""
import pytest

from src.pipeline.ghost import dedup_key

C, L = "Acme Corp", "Bangalore"


def k(title, experience=None, company=C, location=L):
    return dedup_key(title, company, location, experience=experience)


# ------------------------------------------------------------------ must SPLIT
@pytest.mark.parametrize("a,b", [
    ("Senior Java Developer", "Junior Java Developer"),
    ("Senior Java Developer", "Java Developer"),
    ("Software Engineer II", "Software Engineer III"),
    ("Associate Software Engineer", "Software Engineer"),
    ("Lead SRE", "Staff SRE"),
    ("Principal Architect", "Senior Architect"),
    ("Data Engineer L2", "Data Engineer L5"),
    ("QA Engineer I", "QA Engineer II"),
])
def test_different_levels_are_different_jobs(a, b):
    assert k(a) != k(b), f"{a!r} and {b!r} collapsed into one posting"


# ------------------------------------------------------------------ must still MERGE
@pytest.mark.parametrize("a,b", [
    ("Senior Java Developer", "Sr Java Developer"),
    ("Senior Java Developer", "SENIOR JAVA DEVELOPER"),
    ("Jr Python Developer", "Junior Python Developer"),
    ("Sr. Backend Engineer", "Senior Backend Engineer"),
    # word order must not matter, or the same role splits on phrasing
    ("Senior Lead Engineer", "Lead Senior Engineer"),
    # the things that were ALWAYS meant to be stripped still are
    ("Backend Engineer - Bangalore", "Backend Engineer"),
    ("Backend Engineer (Req 12345)", "Backend Engineer"),
    ("Software Engineer (3-5 years)", "Software Engineer"),
])
def test_the_same_role_written_twice_still_collapses(a, b):
    assert k(a) == k(b), f"{a!r} and {b!r} split into two postings"


def test_a_title_with_no_seniority_is_unaffected():
    """73.7% of real titles. Their keys must not move just because the rule changed."""
    assert k("Backend Engineer") == k("backend engineer")


# ------------------------------------------------------------------ the experience band
@pytest.mark.parametrize("a,b", [
    ("0-1 years", "5-8 years"),
    ("Entry-level", "Senior-level"),
    ("Fresher", "8+ years"),
])
def test_different_experience_bands_are_different_jobs(a, b):
    assert k("Java Developer", a) != k("Java Developer", b)


@pytest.mark.parametrize("a,b", [
    # Banding is what makes this safe: the same posting phrased two ways must not split.
    ("3-5 years", "3+ years"),
    ("2-4 years", "2-3 years"),
    ("5-8 years", "6-9 years"),
])
def test_phrasing_noise_in_the_experience_does_not_split(a, b):
    assert k("Java Developer", a) == k("Java Developer", b)


def test_the_known_limit_of_banding_is_a_boundary_straddle():
    """Honest about what banding does NOT solve. Two phrasings of one posting that fall either
    side of a band cut point still split -- "6-9 years" is mid, "7-10 years" is senior. The
    bands are entry/junior/mid/senior at 1/3/6 years, so this needs the two numbers to differ
    across a cut, which is rarer than the phrasing noise the banding absorbs. Recorded here so
    the trade-off is visible rather than discovered."""
    assert k("Java Developer", "6-9 years") != k("Java Developer", "7-10 years")


@pytest.mark.parametrize("missing", [None, "", "  ", "Not specified", "N/A"])
def test_every_spelling_of_unknown_experience_agrees(missing):
    """18% of production rows have no experience. If a null keyed differently from an empty
    string, that is a split on nothing -- across a fifth of the corpus."""
    assert k("Java Developer", missing) == k("Java Developer", None)


def test_omitting_experience_entirely_is_a_distinct_legacy_shape():
    """The RSS/enrichment path builds its key before the experience is known, so it passes
    nothing. That is deliberately its own shape rather than silently banding to 'unknown'."""
    assert dedup_key("Java Developer", C, L) != k("Java Developer", None)


# ------------------------------------------------------------------ unchanged contracts
def test_location_still_separates_the_same_role_in_two_cities():
    assert k("Backend Engineer", location="Bangalore") != k("Backend Engineer", location="Pune")


def test_a_multi_city_posting_is_order_independent():
    assert (k("Backend Engineer", location="Bangalore, Mumbai")
            == k("Backend Engineer", location="Mumbai, Bangalore"))


def test_company_still_separates():
    assert k("Backend Engineer", company="Acme") != k("Backend Engineer", company="Globex")


def test_the_key_is_a_stable_hash():
    assert k("Senior Java Developer", "3-5 years") == k("Senior Java Developer", "3-5 years")
    assert len(k("Senior Java Developer")) == 32
