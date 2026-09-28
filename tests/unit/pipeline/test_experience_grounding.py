"""Experience must be GROUNDED in the job description. (2026-08-27 audit)

Every sentence quoted here was read out of a real job description re-fetched from the live
board during the audit -- 1,142 from Greenhouse/Lever/Ashby/SmartRecruiters and 214 from
LinkedIn's public guest endpoint. The counts are in .plan/LOG.md.

The finding in one line: 16% of the live corpus carried an experience number inferred from ONE
WORD in the title, and when those descriptions were fetched and read, the inference agreed with
them 0 times out of 72.
"""
import pytest

from src.pipeline.experience import extract_experience_from_jd, smartrecruiters_exp
from src.pipeline.normalize import normalize_experience


class TestCompanyAgeIsNotARequirement:
    """A company's age is written before the requirements are, so "first match wins"
    systematically preferred it. 162 live rows carried a minimum of 20+ years."""

    @pytest.mark.parametrize("jd,expected", [
        ("For over 25 years, more than 100,000 organizations and a vast partner ecosystem "
         "have relied on Commvault. 3+ years of technical/customer support experience.",
         "3+ years"),
        ("For 30+ years, our clients have trusted our autonomous teams to build solutions. "
         "Qualifications: 5+ years of Java.", "5+ years"),
        ("Backed by over 30 years of leadership and credibility. Requirements: 6-10+ years.",
         "6-10 years"),
        ("With over 25 years of experience creating and growing SaaS businesses powered by "
         "Generative AI, Blenheim is hiring. Must-Have: 5+ years in packaging.", "5+ years"),
        ("The company has created superior solutions for over 30 years. "
         "Minimum 2 years of software development.", "2+ years"),
    ])
    def test_the_requirement_wins_over_the_boilerplate(self, jd, expected):
        assert extract_experience_from_jd(jd) == expected

    @pytest.mark.parametrize("jd", [
        "For 30+ years, our clients have trusted our autonomous teams to build solutions.",
        "For over 25 years, more than 100,000 organizations have relied on us.",
    ])
    def test_a_document_with_only_boilerplate_says_nothing(self, jd):
        assert extract_experience_from_jd(jd) is None

    def test_first_person_hiring_language_is_still_a_requirement(self):
        """Most hiring sentences say "we", so `we` on its own marks nothing."""
        assert extract_experience_from_jd(
            "We are looking for someone with 5+ years of Python.") == "5+ years"
        assert extract_experience_from_jd(
            "What We're Looking For 4+ years of experience in a Technical Support role."
        ) == "4+ years"

    def test_a_technical_leadership_role_is_not_a_company(self):
        """An earlier draft of the guard read `leadership` as a company word and threw this
        requirement away."""
        assert extract_experience_from_jd(
            "Must Have 12+ years of software engineering experience with 5+ years in a "
            "technical leadership role.") == "12+ years"


class TestTheRequirementSentenceIsPreferred:
    def test_a_preferred_fresher_line_is_not_out_ranked(self):
        """"0-2 years preferred" is the standard Indian fresher line. `prefer` has to count as
        a requirement cue or the OTHER sentence wins and a fresher role is labelled senior."""
        assert extract_experience_from_jd(
            "Fresher role. 0-2 years preferred. Reporting to a lead with 10+ years experience."
        ) == "0-2 years"

    def test_an_implausible_figure_loses_to_a_plausible_one(self):
        assert extract_experience_from_jd(
            "Celebrating 30 years in the market. Required: 4+ years of experience."
        ) == "4+ years"

    def test_a_genuinely_high_requirement_is_still_returned(self):
        """The ceiling only fires when something lower is available. A real 22-year posting
        exists and dropping it would be its own error."""
        assert extract_experience_from_jd(
            "Minimum 22 years of experience in plant operations.") == "22+ years"


class TestTheDescriptionBeatsTheBoardLabel:
    """SmartRecruiters posts senior roles under the label "Associate", which maps to
    "Entry-level", which the bot parses as 0-1 years. 24 of 161 re-checked jobs were stored
    Entry-level while their own description asked for 4 to 12 years."""

    JD_SENIOR = "Position Overview: we seek a Data Engineer with a minimum of 6+ years."

    def test_the_jd_wins(self):
        assert smartrecruiters_exp("Associate", self.JD_SENIOR) == "6+ years"
        assert smartrecruiters_exp("Entry level", self.JD_SENIOR) == "6+ years"

    def test_the_label_is_the_fallback_when_the_jd_is_silent(self):
        assert smartrecruiters_exp("Associate", "We value teamwork.") == "Entry-level"
        assert smartrecruiters_exp("Director", None) == "Senior-level"

    def test_an_unmapped_label_with_no_jd_says_nothing(self):
        assert smartrecruiters_exp("Not Applicable", None) is None
        assert smartrecruiters_exp("Mid-Senior level", None) is None


class TestTitleInferenceIsTheLastResort:
    """The title guess still exists -- an unknown experience is read as MATCH-ALL, which is
    worse than an approximation -- but it is now the fallback of last resort, it is recorded
    as such, and it no longer suppresses the request that would have grounded it."""

    def test_a_real_value_is_never_overridden_by_the_title(self):
        assert normalize_experience("3-5 years", "Senior Software Engineer") == "3-5 years"
        assert normalize_experience("2+ years", "Lead Data Engineer") == "2+ years"

    def test_the_title_is_used_only_when_there_is_nothing_else(self):
        assert normalize_experience(None, "Senior Software Engineer") == "Senior-level"
        assert normalize_experience("", "Software Engineer") is None


class TestExperienceProvenanceIsRecorded:
    """`experience_source` is what makes a stored number auditable: it says whether the value
    was read out of a description, published by the board, or inferred from a word."""

    def _schema(self, **kw):
        from datetime import datetime, timezone
        from src.adapters.base import RawJob
        from src.pipeline.pipeline import to_schema
        now = datetime.now(timezone.utc)
        raw = RawJob(title=kw.pop("title", "Software Engineer"),
                     url="https://example.com/1", company="X", **kw)
        return to_schema(raw,
                         status="processed", expire_at=now, now=now)

    def test_a_jd_derived_value_is_marked_jd(self):
        s = self._schema(experience="5+ years", experience_source="jd")
        assert (s.experience_required, s.experience_source) == ("5+ years", "jd_numeric")

    def test_a_board_range_is_marked_structured(self):
        s = self._schema(experience="6-11 Yrs", experience_source="structured")
        assert (s.experience_required, s.experience_source) == ("6-11 years", "structured_numeric")

    def test_an_adapter_value_with_no_stated_source_is_unknown(self):
        s = self._schema(experience="4+ years")
        assert s.experience_source == "unknown"

    def test_a_title_inference_is_marked_title(self):
        s = self._schema(title="Senior Backend Engineer")
        assert (s.experience_required, s.experience_source) == ("Senior-level", "title")

    def test_nothing_at_all_records_no_source(self):
        s = self._schema(title="Software Engineer")
        assert (s.experience_required, s.experience_source) == (None, "unknown")

    def test_a_title_inference_still_counts_as_owed(self):
        """The repair sweep keys on detail_status. It used to require an EMPTY experience, so a
        title-inferred value counted as settled and was never revisited -- which is exactly the
        population the audit found to be wrong."""
        s = self._schema(title="Senior Backend Engineer", detail_pending=True)
        assert s.detail_status == "pending"
        s2 = self._schema(experience="5+ years", experience_source="jd", detail_pending=True)
        assert s2.detail_status is None
        weak = self._schema(experience="Entry-level", experience_source="board_label",
                            detail_pending=True)
        assert weak.detail_status == "pending"


class TestTheShapesARequirementIsWrittenIn:
    """Different companies write the same requirement differently. Surveyed 2026-08-27 over
    1,329 full job descriptions: nine distinct shapes had no pattern at all, so the requirement
    read as "not stated" and the job went out match-all."""

    @pytest.mark.parametrize("jd,expected", [
        # --- the LABEL form. `experience\s+(?:of\s+)?` could not cross a colon, so every
        # "Experience: 5 Years" on every Indian posting was invisible.
        ("Experience: 5 Years in Java", "5+ years"),
        ("Exp - 3-5 yrs", "3-5 years"),
        ("YoE: 4 years", "4+ years"),
        ("Years of experience: 7", "7+ years"),
        # --- MONTHS. 75 occurrences in the survey, and the natural unit for the internships
        # and fresher roles this feed exists to carry.
        ("Minimum 6 months of experience", "Entry-level"),
        ("6+ months of experience with React", "Entry-level"),
        ("12 to 18 months of experience required", "1-2 years"),
        # --- DECIMALS. Naukri and the Indian boards write these constantly.
        ("2-2.9 yrs of relevant experience", "2-3 years"),
        ("4.5-6.5yrs experience", "4-7 years"),
        ("4.5 years of experience required", "4+ years"),
        # --- WORD numbers.
        ("two years of experience in QA", "2+ years"),
        ("Four plus years of experience", "4+ years"),
        # --- qualifiers the list did not carry.
        ("Minimum of 6 years of experience", "6+ years"),
        ("atleast 3 years of Python", "3+ years"),
        ("More than 3 years of experience", "3+ years"),
        ("Not less than 4 years of experience", "4+ years"),
        # --- the qualifier AFTER the figure.
        ("5 years and above", "5+ years"),
        ("4 years or more of experience", "4+ years"),
        # --- "N <unit> [of] experience" is itself the qualifier. The commonest phrasing in
        # English and it had no shape of its own.
        ("6+ years of product management experience", "6+ years"),
        ("12+ years of overall engineering experience", "12+ years"),
        ("10-year experience in cloud", "10+ years"),
        # --- the unit repeated on both ends of a range.
        ("0Yrs - 1Yrs", "0-1 years"),
        ("3 yrs to 5 yrs", "3-5 years"),
        # --- "6-10+ years" must read as a RANGE, not as the upper number alone.
        ("Requirements: 6-10+ years", "6-10 years"),
    ])
    def test_parsed(self, jd, expected):
        assert extract_experience_from_jd(jd) == expected, jd

    @pytest.mark.parametrize("jd", [
        # A figure that is a SPAN OF TIME, not a length of experience. These are what a bare
        # shape started matching once months were read.
        "With a 3-6 month go-live period, we drive value at 1300+ enterprises.",
        "Architectural decisions should hold up without rework within 12 to 18 months.",
        "Design for where our scale is headed in the next 1-2 years and work backwards.",
        "Notice period: 2 months.",
        "The role involves a 5 year planning horizon.",
    ])
    def test_a_duration_is_not_a_requirement(self, jd):
        assert extract_experience_from_jd(jd) is None, jd

    def test_a_bare_year_range_on_its_own_line_still_reads(self):
        """Half the boards write the requirement as a bare range under a heading, so a bare
        YEAR range only needs a cue when a duration word is standing next to it."""
        assert extract_experience_from_jd("0-2 years. Fresher role.") == "0-2 years"
        assert extract_experience_from_jd("<p>3 &#8211; 5 years</p>") == "3-5 years"


class TestHtmlEscapedDescriptionsAreDecoded:
    """Measured 2026-08-27: 824 of 1,329 real descriptions are HTML-ESCAPED and carry no raw
    '<' at all -- Greenhouse stores "&lt;p&gt;". strip_html triggered on '<' only, so it was
    skipped on 62% of the corpus and the entities this module exists to decode were never
    decoded on the documents that actually carry them."""

    def test_an_escaped_document_is_still_read(self):
        assert extract_experience_from_jd(
            "Experience:&lt;/strong&gt; 5 Years of Java") == "5+ years"
        assert extract_experience_from_jd(
            "&lt;li&gt;3 &#8211; 5 years of experience&lt;/li&gt;") == "3-5 years"

    def test_plain_text_is_unaffected(self):
        assert extract_experience_from_jd("Minimum 5 years of Java") == "5+ years"
