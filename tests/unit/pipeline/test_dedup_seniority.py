"""The dedup key answers one question: is this the SAME job we already saw on another board?

Company + title, and nothing else. Two rules follow from that, and they are the whole design:

  * different titles are DIFFERENT jobs, so the user receives both. "Senior Java Developer" and
    "Junior Java Developer" are different jobs for different people; so are "Senior Lead" and
    "Lead Senior". No canonical map, no ranking of one form over another.
  * only an EXACT title repeat at the same company is a duplicate.

The title used to have seniority STRIPPED out before hashing, which merged senior with junior
and dropped the junior posting as a repost -- it never reached anyone. Location and experience
used to be in the key too, which caused the opposite failure: a board that omits either one
gives the same job a second key, and the user is sent it twice.
"""
import pytest

from src.pipeline.ghost import dedup_key

C = "Acme Corp"


def k(title, company=C, location="", experience=None):
    return dedup_key(title, company, location, experience=experience)


# ------------------------------------------------------------------ different job -> both sent
@pytest.mark.parametrize("a,b", [
    ("Senior Java Developer", "Junior Java Developer"),
    ("Senior Java Developer", "Java Developer"),
    ("Senior Java Developer", "Sr Java Developer"),
    ("Senior Lead Engineer", "Lead Senior Engineer"),
    ("Software Engineer II", "Software Engineer III"),
    ("Associate Software Engineer", "Software Engineer"),
    ("Lead SRE", "Staff SRE"),
    ("Data Engineer L2", "Data Engineer L5"),
    ("Software Engineer (3-5 years)", "Software Engineer (5-8 years)"),
])
def test_a_different_title_is_a_different_job(a, b):
    assert k(a) != k(b), f"{a!r} and {b!r} collapsed; one of them would never be delivered"


# ------------------------------------------------------------------ same job -> one key
@pytest.mark.parametrize("a,b", [
    ("Senior Java Developer", "SENIOR JAVA DEVELOPER"),          # case
    ("Module Lead (Java)", "Module Lead - Java"),                # punctuation
    ("Backend Engineer  Remote", "Backend Engineer Remote"),     # whitespace
    ("Backend Engineer REQ-1234", "Backend Engineer"),           # per-board requisition id
    ("Central Category Manager - Pune", "Central Category Manager"),   # city appended
    ("Software Engineer, iOS Core Product - Pune, India",
     "Software Engineer, iOS Core Product - Ahmedabad, India"),
])
def test_the_same_posting_written_two_ways_is_one_job(a, b):
    assert k(a) == k(b), f"{a!r} and {b!r} split; the user would be sent it twice"


def test_an_exact_repeat_at_the_same_company_is_a_duplicate():
    assert k("Senior Lead Engineer") == k("Senior Lead Engineer")


# ------------------------------------------------------------------ what is NOT in the key
def test_location_is_not_in_the_key():
    """Measured over 6,833 production jobs: dropping location collapses 80 further duplicate
    groups, including a job whose own title says Remote listed under three separate cities, and
    one requisition carried by Indeed at state level and Naukri at city level."""
    assert k("Backend Engineer", location="Bangalore") == k("Backend Engineer", location="Pune")
    assert k("Backend Engineer", location="Maharashtra") == k("Backend Engineer", location="Mumbai")
    assert k("Backend Engineer", location="") == k("Backend Engineer", location="Bangalore")


def test_experience_is_not_in_the_key():
    """Greenhouse states it and LinkedIn does not, for the same requisition. Keying on it
    guarantees a duplicate every time a job appears on both."""
    assert k("Backend Engineer", experience="0-1 years") == k("Backend Engineer", experience=None)
    assert k("Backend Engineer", experience="5-8 years") == k("Backend Engineer", experience="")


# ------------------------------------------------------------------ company still separates
def test_the_same_title_at_two_companies_is_two_jobs():
    assert k("Backend Engineer", company="Acme") != k("Backend Engineer", company="Globex")


def test_company_formatting_is_normalized():
    assert k("Backend Engineer", company="Acme Corp") == k("Backend Engineer", company="acme-corp")


# ------------------------------------------------------------------ shape
def test_the_key_is_a_stable_hash():
    assert k("Senior Java Developer") == k("Senior Java Developer")
    assert len(k("Senior Java Developer")) == 32


def test_a_missing_title_or_company_does_not_raise():
    assert len(dedup_key(None, None)) == 32
    assert len(dedup_key("", "")) == 32
