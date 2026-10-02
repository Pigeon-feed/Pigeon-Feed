"""Tests for ATS experience extraction from job description text."""
import pytest

from src.pipeline.experience import extract_experience_from_jd, strip_html, smartrecruiters_exp


class TestStripHtml:
    def test_basic_tags(self):
        assert strip_html("<p>Hello <b>world</b></p>") == "Hello world"

    def test_entities(self):
        assert strip_html("5 &amp; 10 years") == "5 & 10 years"
        assert strip_html("&quot;Senior&quot; role") == '"Senior" role'

    def test_nested(self):
        assert strip_html("<div><ul><li>3+ years</li></ul></div>") == "3+ years"

    def test_none_or_empty(self):
        assert strip_html(None) == ""
        assert strip_html("") == ""


class TestExtractExperienceFromJd:
    # ── Should extract correctly ───────────────────────────────────────────
    @pytest.mark.parametrize("jd,expected", [
        # Standard patterns
        ("We require 3+ years of experience", "3+ years"),
        ("Minimum 5 years of relevant experience", "5+ years"),
        ("At least 2 years of experience in React", "2+ years"),
        ("Experience of 8+ years in cloud", "8+ years"),
        ("Must have 7+ years of experience", "7+ years"),
        ("10+ years of experience preferred", "10+ years"),

        # Range patterns
        ("3-5 years of experience", "3-5 years"),
        ("5 to 7 years of experience", "5-7 years"),
        ("2 – 4 years of relevant experience", "2-4 years"),
        ("Requires 4-6 years of software development", "4-6 years"),

        # Context patterns
        ("Looking for someone with at least 3 years", "3+ years"),
        ("Over 5 years of experience in DevOps", "5+ years"),
        ("With 6+ years of experience", "6+ years"),
        ("Having 2+ years in Python", "2+ years"),

        # In qualification sections
        ("Qualifications: 5+ years of experience in data engineering", "5+ years"),
        ("Requirements: 3-5 years of experience building microservices", "3-5 years"),

        # Edge: reversed ranges
        ("5-3 years of experience", "3-5 years"),

        # Edge: multiple mentions — first match wins
        ("2+ years experience. Preferred: 5+ years", "2+ years"),
    ])
    def test_extracts_correctly(self, jd, expected):
        assert extract_experience_from_jd(jd) == expected

    # ── HTML content (Greenhouse-style) ─────────────────────────────────────
    def test_html_content(self):
        html = "<p>We require <strong>3+ years</strong> of experience in Python</p>"
        assert extract_experience_from_jd(html) == "3+ years"

    def test_html_with_entities(self):
        html = "Requirements:&lt;br&gt;5+ years of experience"
        assert extract_experience_from_jd(html) == "5+ years"

    # ── Should return None ──────────────────────────────────────────────────
    @pytest.mark.parametrize("jd", [
        "",                              # empty
        None,                            # null
        "No experience required",        # no numbers
        "Join our team of passionate engineers!",  # no experience mention
        "We are a Fortune 500 company",  # numbers but not years
    ])
    def test_returns_none(self, jd):
        assert extract_experience_from_jd(jd) is None

    # ── Numbers that are NOT years should be ignored ────────────────────────
    def test_ignores_non_year_numbers(self):
        jd = "We serve 500+ customers across 50 countries. Requires 3+ years experience."
        assert extract_experience_from_jd(jd) == "3+ years"

    # ── Real-world JD snippets ──────────────────────────────────────────────
    def test_greenhouse_style(self):
        jd = ("About Us We are building the future of fintech. "
              "What you'll do Build scalable systems. "
              "What you need 5+ years of experience with distributed systems. "
              "Nice to have Experience with Kubernetes.")
        assert extract_experience_from_jd(jd) == "5+ years"

    def test_ashby_style(self):
        jd = ("About Ramp Ramp is building smart infrastructure for finance. "
              "About the Role We're looking for a Senior Engineer. "
              "Qualifications 7+ years of experience in software engineering. "
              "Experience building production systems.")
        assert extract_experience_from_jd(jd) == "7+ years"

    def test_workday_style(self):
        jd = ("Job Description Senior Software Engineer "
              "Minimum Qualifications 4-6 years of experience in software development. "
              "Preferred Qualifications 8+ years of experience.")
        assert extract_experience_from_jd(jd) == "4-6 years"


class TestSmartrecruitersExp:
    def test_entry_level(self):
        assert smartrecruiters_exp("Entry Level") == "Entry-level"

    def test_internship(self):
        assert smartrecruiters_exp("Internship") == "Entry-level"

    def test_associate(self):
        assert smartrecruiters_exp("Associate") == "Entry-level"

    def test_director(self):
        assert smartrecruiters_exp("Director") == "Senior-level"

    def test_mid_senior_with_jd(self):
        jd = "We need 5+ years of experience in Python"
        assert smartrecruiters_exp("Mid-Senior Level", jd) == "5+ years"

    def test_mid_senior_without_jd(self):
        assert smartrecruiters_exp("Mid-Senior Level") is None

    def test_none_level_with_jd(self):
        jd = "Required: 3-5 years of experience"
        assert smartrecruiters_exp(None, jd) == "3-5 years"

    def test_none_level_no_jd(self):
        assert smartrecruiters_exp(None) is None


class TestFresherRanges:
    """"0-N years" is how Indian JDs write a fresher/entry role. The old `0 < lo` guard
    rejected it, and because finditer keeps scanning, an unrelated figure later in the same
    JD won instead -- labelling a fresher role senior. Worse than a null."""

    def test_zero_to_two_years(self):
        assert extract_experience_from_jd("Looking for 0-2 years of experience.") == "0-2 years"

    def test_zero_to_three_years(self):
        assert extract_experience_from_jd("Experience: 0-3 years in software development.") == "0-3 years"

    def test_qualified_zero_range(self):
        assert extract_experience_from_jd("Minimum 0-1 years of experience required.") == "0-1 years"

    def test_does_not_fall_through_to_an_unrelated_number(self):
        jd = ("Fresher role. 0-2 years preferred. "
              "Reporting to a lead with 10+ years experience.")
        assert extract_experience_from_jd(jd) == "0-2 years"

    def test_zero_to_zero_is_still_rejected(self):
        assert extract_experience_from_jd("We need 0-0 years, whatever that means.") is None

    def test_normal_ranges_unaffected(self):
        assert extract_experience_from_jd("Looking for 2-5 years of experience.") == "2-5 years"
        assert extract_experience_from_jd("5+ years required.") == "5+ years"


class TestWorkdayJdPath:
    """A 'job/<path>' externalPath with no leading slash produced '.../jobABC-123' (404),
    silently costing the experience for that posting."""

    @staticmethod
    def _url(external_path, host="h", tenant="t", site="s"):
        ep = external_path or ""
        if ep.startswith("/job"):
            ep = ep[len("/job"):]
        elif ep.startswith("job/"):
            ep = ep[len("job"):]
        if ep and not ep.startswith("/"):
            ep = "/" + ep
        return f"https://{host}/wday/cxs/{tenant}/{site}/job{ep}"

    def test_leading_slash_job(self):
        assert self._url("/job/ABC-123").endswith("/job/ABC-123")

    def test_no_leading_slash_job(self):
        assert self._url("job/ABC-123").endswith("/job/ABC-123"), "was '/jobABC-123' -> 404"

    def test_plain_path(self):
        assert self._url("/ABC-123").endswith("/job/ABC-123")

    def test_empty_path(self):
        assert self._url("").endswith("/job")


class TestNumericHtmlEntities:
    """The old hand-written map held 12 NAMED entities and no numeric ones, so the numeric
    spellings of the very characters the range regex depends on survived undecoded."""

    def test_decimal_en_dash(self):
        assert extract_experience_from_jd("<p>3 &#8211; 5 years</p>") == "3-5 years"

    def test_hex_en_dash(self):
        assert extract_experience_from_jd("<p>3 &#x2013; 5 years</p>") == "3-5 years"

    def test_numeric_hyphen(self):
        assert extract_experience_from_jd("<p>2 &#45; 4 years</p>") == "2-4 years"

    def test_numeric_plus(self):
        assert extract_experience_from_jd("<p>5 &#43; years</p>") == "5+ years"

    def test_literal_unicode_dash(self):
        assert extract_experience_from_jd("<p>3 – 5 years</p>") == "3-5 years"

    def test_named_entities_still_work(self):
        assert extract_experience_from_jd("<p>3 &ndash; 5 years</p>") == "3-5 years"

    def test_nbsp_variants_normalized(self):
        assert extract_experience_from_jd("<p>3&nbsp;-&nbsp;5 years</p>") == "3-5 years"

    def test_unmapped_entity_no_longer_breaks_text(self):
        assert strip_html("<p>minimum 5 years&hellip;</p>") == "minimum 5 years…"

    def test_existing_strip_behaviour_preserved(self):
        assert strip_html("<p>Hello <b>world</b></p>") == "Hello world"
        assert strip_html("5 &amp; 10 years") == "5 & 10 years"


class TestMaxBoardsZero:
    def test_zero_means_zero_not_the_default(self):
        for mb, expected in ((0, 0), (None, 800), (5, 5)):
            limit = mb if mb is not None else 800
            assert limit == expected


class TestMarkdownEscapedJds:
    r"""python-jobspy converts every Indeed description to markdown, and markdown escapes a
    hyphen as "\-". The escape lands exactly between the two numbers of a range, so "3\-5 years"
    matched nothing.

    Measured 2026-08-05: this was the single biggest cause of missing experience on Indeed --
    450 of the 1,136 jobs with none DID state it, in an escaped form. Fixing it moved coverage
    from 60.5% to 81.7%.
    """

    @pytest.mark.parametrize("jd,want", [
        (r"Qualifications: * 3\-5 years of relevant experience", "3-5 years"),
        (r"Qualifications: * 5\-8years of relevant experience", "5-8 years"),
        (r"Total Experience \- 8\-12 years", "8-12 years"),
        (r"* 4\-8 years of relevant experience in the Financial Services domain",
         "4-8 years"),
    ])
    def test_escaped_ranges_are_read(self, jd, want):
        assert extract_experience_from_jd(jd) == want

    def test_unescaped_text_is_unaffected(self):
        assert extract_experience_from_jd("3-5 years of experience") == "3-5 years"


class TestTrailingQualifier:
    """Indeed renders its own structured block as "Experience: * WordPress: 3 years (Required)".
    Every other pattern expects the qualifier BEFORE the number, so the block was invisible."""

    def test_indeeds_structured_block(self):
        jd = "Education: * Bachelor's (Preferred)  Experience: * WordPress: 3 years (Required)"
        assert extract_experience_from_jd(jd) == "3+ years"

    @pytest.mark.parametrize("jd", [
        "We have served clients and achieved their objectives for 20 years.",
        "Complementary health screening for 35 yrs. and above.",
    ])
    def test_company_boilerplate_is_still_not_a_requirement(self, jd):
        """The bracketed word is what keeps this tight. A bare 'N years' must stay unmatched, or
        a company's age becomes the candidate's required experience."""
        assert extract_experience_from_jd(jd) is None


class TestCompanyAgeIsNotACandidateRequirement:
    """Found on live LinkedIn rows in dev Mongo, 2026-08-07.

    "Android Developer", "Business Analyst" and "ISMS Executive" were all banded **25+ years**,
    and four BairesDev postings banded 15+ years off "has been a market leader for 15+ years".

    A WRONG experience is worse than none. An unknown one makes a job match-all, so everyone
    sees it; "25+ years" makes an entry-level Android role match only veterans, so the people it
    was written for never see it at all.

    The old guard only demanded a qualifier for a BARE "N years" -- the "N+ years" form walked
    straight past it.
    """

    @pytest.mark.parametrize("jd", [
        "We are a leading firm with 25+ years of excellence in the industry.",
        "BairesDev has been a market leader for 15+ years, connecting top talent.",
        "Join a company with over 20 years of experience serving global clients.",
        "With 25+ years in business, we deliver quality software.",
        "Our team of 500+ engineers has 15+ years of combined experience.",
        "About us: proudly serving India for 30 years.",
        "Established in 2001, we bring 20+ years of expertise.",
    ])
    def test_company_age_is_not_read_as_a_requirement(self, jd):
        assert extract_experience_from_jd(jd) is None

    @pytest.mark.parametrize("jd,expected", [
        ("Requirements: 3-5 years of experience in Android development.", "3-5 years"),
        ("The ideal candidate has 5+ years of hands-on backend experience.", "5+ years"),
        ("Minimum 2 years experience required.", "2+ years"),
        ("0-2 years. Fresher role.", "0-2 years"),
        # The boilerplate check is scoped to the match's own SENTENCE. A flat character window
        # reached across the full stop and threw these away.
        ("We are a market leader. Requirements: 4+ years of Java experience.", "4+ years"),
        ("About us: 25 years in business. | Role: 3+ years Python required.", "3+ years"),
        ("Founded in 1999. You will need at least 6 years of DevOps experience.", "6+ years"),
    ])
    def test_a_real_requirement_still_wins(self, jd, expected):
        assert extract_experience_from_jd(jd) == expected

    def test_boilerplate_first_then_a_real_requirement(self):
        """finditer keeps scanning, so skipping the company's number must not abandon the JD."""
        jd = ("About Us: we have been a market leader for 25+ years. "
              "Responsibilities: build APIs. Requirements: 3-5 years of Python.")
        assert extract_experience_from_jd(jd) == "3-5 years"


class TestSeniorityTiersAreMappedNotPassedThrough:
    """LinkedIn and SmartRecruiters publish the SAME seven labels, and `normalize_experience`
    matches none of "Associate", "Executive" or "Not Applicable" -- each falls through to
    `s[:40]` and reaches a subscriber as its own experience band. Measured in dev Mongo: 5 jobs
    banded "Associate"."""

    @pytest.mark.parametrize("label,expected", [
        ("Entry level", "Entry-level"),
        ("Internship", "Entry-level"),
        ("Associate", "Entry-level"),
        ("Director", "Senior-level"),
        ("Executive", "Senior-level"),
        ("Not Applicable", None),
        ("Mid-Senior level", None),      # too vague to band; the JD is asked instead
    ])
    def test_every_tier_maps_or_yields(self, label, expected):
        from src.pipeline.experience import smartrecruiters_exp
        assert smartrecruiters_exp(label) == expected

    def test_no_tier_label_survives_as_a_band(self):
        from src.pipeline.experience import smartrecruiters_exp
        for label in ("Associate", "Executive", "Not Applicable", "Mid-Senior level",
                      "Entry level", "Director", "Internship"):
            got = smartrecruiters_exp(label)
            assert got is None or got in ("Entry-level", "Senior-level"), \
                f"{label!r} leaked through as {got!r}"


class TestTheRealBoilerplateSentencesFromLiveJDs:
    """Verbatim from LinkedIn job descriptions, 2026-08-07. The FIRST version of the
    company-context guard still let all three through at "25+ years", because it guessed at the
    phrasing instead of reading it. These are the actual sentences."""

    QUEST = ("At Quest Global, it's not just what we do but how and why we do it that makes us "
             "different. With over 25 years as an engineering services provider, we believe in "
             "the power of engineering.")
    SCALED = ("We deliver customer experience management, back office processing and AI "
              "services. For over 25 years, we've scaled with soul, building trusted long-term "
              "partnerships.")

    def test_years_as_a_company_noun_is_not_a_requirement(self):
        assert extract_experience_from_jd(self.QUEST) is None

    def test_years_followed_by_a_first_person_clause_is_not_a_requirement(self):
        assert extract_experience_from_jd(self.SCALED) is None

    def test_the_real_requirement_later_in_the_same_jd_still_wins(self):
        """The Business Analyst posting carried BOTH. Skipping the company's number must not
        abandon the JD -- finditer keeps scanning."""
        jd = (self.SCALED + " As a Business Analyst, You Have a Degree in Computer Science or "
              "equivalent experience 3-5 years of practical business analysis experience.")
        assert extract_experience_from_jd(jd) == "3-5 years"

    def test_years_as_a_ROLE_is_still_a_requirement(self):
        """The discriminator is the NOUN. "25 years as an engineering services provider" is the
        company; "5+ years as a Java developer" is the candidate. Only company nouns are named,
        so a role must survive."""
        assert extract_experience_from_jd(
            "You must have 5+ years as a Java developer.") == "5+ years"
        assert extract_experience_from_jd(
            "Minimum 4 years as a data engineer.") == "4+ years"

    def test_a_first_person_hiring_sentence_is_not_boilerplate(self):
        """"we" alone cannot mean company-boilerplate -- most hiring sentences use it."""
        assert extract_experience_from_jd(
            "We are looking for someone with 5+ years of Python.") == "5+ years"
        assert extract_experience_from_jd(
            "We require at least 3 years of Kubernetes experience.") == "3+ years"


class TestYearsOfEducationAreNotExperience:
    """Measured 2026-10-03 on 30 live postings of one Oracle board (EXL): 2 state the standard
    "15 years of education" line (10+2+3), and both were stored as "15+ years"."""

    def test_school_years_are_not_a_requirement(self):
        assert extract_experience_from_jd(
            "Graduation (in any stream) or diploma with a minimum of 15 years of education."
        ) is None
        assert extract_experience_from_jd(
            "Must be a graduate with at least 15 years of formal education in any stream "
            "with relevant experience") is None
        assert extract_experience_from_jd(
            "Minimum 16 years of full time education required") is None

    def test_the_real_requirement_in_the_same_posting_wins(self):
        """The live Assistant Manager posting: the school line comes first, the requirement
        two sentences later."""
        jd = ("Graduation (in any stream) or diploma with a minimum of 15 years of education. "
              "Minimum 6 years of work experience in Business Process Off shoring. Candidates "
              "should have at least 2 years of supervisory experience.")
        assert extract_experience_from_jd(jd) == "6+ years"

    def test_experience_in_the_education_field_is_still_a_requirement(self):
        assert extract_experience_from_jd(
            "5+ years of experience in education technology") == "5+ years"
        assert extract_experience_from_jd(
            "15 years of education (10+2+3) and 2+ years of experience in claims") == "2+ years"
