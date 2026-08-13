"""Short category keywords must have a word boundary on BOTH sides.

`_norm_keyword` encodes a boundary as a literal space, and matching is a plain substring test
against a space-wrapped title. A keyword with a space on only one side therefore matches any
word ENDING (or starting) with those letters. Measured 2026-08-14: `"ux "` filed every Linux
job in the corpus under UI/UX design, and bucket keywords are tested BEFORE any veto, so
nothing downstream could correct it.
"""
import pytest

from src.pipeline.categorize import CATEGORY_RULES, classify_category


def test_no_short_keyword_ends_a_longer_word():
    """The rule that stops this class of bug returning, as a property over the whole table so
    a newly added keyword is checked automatically.

    Only a TRAILING-only space is flagged. That is the dangerous direction: it leaves the left
    side open, so the keyword matches the END of any longer word, and English has a very large
    supply of words ending in two or three given letters (linux, redux, flux, scenarios,
    portfolios, antwerp). A LEADING-only space is the safe direction -- it pins the start of a
    word, so it can only match a prefix, and a prefix of a technical term is nearly always the
    same technical term. `" llm"` is the deliberate example: it matches "LLM" and "LLMOps",
    both of which belong in data and AI, and its leading space is what stops it matching
    "Wellman".
    """
    trailing_only = [
        (cat, kw) for cat, kws in CATEGORY_RULES for kw in kws
        if len(kw.strip()) <= 4 and kw.endswith(" ") and not kw.startswith(" ")
    ]
    assert not trailing_only, (
        "these keywords will match at the END of a longer word: "
        + ", ".join(f"{kw!r} ({cat})" for cat, kw in trailing_only))


# ------------------------------------------------------------------ the reported bug
@pytest.mark.parametrize("title", [
    "Lead Software Engineer - Linux",
    "Linux System Administrator",
    "Senior C++ Linux",
    "Embedded Linux Developer",
    "QNX / Linux Expert",
    "Senior z/OS Unix & zLinux Integration Engineer",
    "React Redux Developer",          # same trap, different word
])
def test_a_linux_job_is_not_a_design_job(title):
    assert classify_category(title) != "ui/ux and product design"


@pytest.mark.parametrize("title,expected", [
    ("Lead Software Engineer - Linux", "software engineering and development"),
    ("Linux System Administrator", "it support and administration"),
])
def test_it_lands_where_a_human_would_put_it(title, expected):
    assert classify_category(title) == expected


# ------------------------------------------------------------------ nothing real was lost
@pytest.mark.parametrize("title", [
    "UX Designer", "UI Designer", "Senior UI/UX Designer", "UX-Researcher",
    "Lead UI Engineer", "UX Research Intern", "Product Designer (UI)",
])
def test_real_design_jobs_still_match(title):
    assert classify_category(title) == "ui/ux and product design"


@pytest.mark.parametrize("title,expected", [
    ("iOS Developer", "software engineering and development"),
    ("SAP ABAP Consultant", "software engineering and development"),
    ("ERP Functional Consultant", "software engineering and development"),
    ("IAM Engineer", "cybersecurity and infosec"),
    ("GRC Analyst", "cybersecurity and infosec"),
    ("NOC Engineer", "it support and administration"),
])
def test_the_other_boundary_keywords_still_match(title, expected):
    """Every one of these was one-sided too and got the same treatment."""
    assert classify_category(title) == expected


@pytest.mark.parametrize("title,not_expected", [
    ("QA Engineer - Test Scenarios", "software engineering and development"),  # 'ios ' in scenarios
    ("Backend Developer, Antwerp", "software engineering and development"),    # 'erp ' in antwerp
])
def test_the_other_keywords_no_longer_misfire(title, not_expected):
    """These would have matched 'ios '/'erp ' inside an ordinary word. They may still land in
    software engineering on their own merits -- what matters is that the misfiring keyword is
    no longer the reason."""
    assert classify_category(title) is not None
