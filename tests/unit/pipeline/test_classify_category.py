"""Categorization operation (classify_category).

The classifier is fail-safe toward KEEPING tech: (1) a specific tech bucket wins,
(2) a clearly non-tech title drops (returns None), (3) any tech signal or a
tech-scoped source keeps (defaults to software) so emerging/unknown roles survive,
(4) truly ambiguous falls to the optional LLM (off in tests -> None).

"""
import pytest

from src.pipeline.categorize import classify_category


class TestSpecificBucketWins:
    @pytest.mark.parametrize("title,expected", [
        ("Data Scientist", "data science and ai"),
        ("Machine Learning Engineer", "data science and ai"),
        ("Security Engineer", "cybersecurity and infosec"),
        ("DevOps Engineer", "cloud, devops and infrastructure"),
        ("Site Reliability Engineer", "cloud, devops and infrastructure"),
        ("QA Automation Engineer", "qa and testing"),
        ("UX Designer", "ui/ux and product design"),
        ("Product Manager", "product and project management"),
        ("IT Support Executive", "it support and administration"),
        ("Backend Engineer", "software engineering and development"),
        ("Full Stack Developer", "software engineering and development"),
    ])
    def test_known_roles_bucketed(self, title, expected):
        assert classify_category(title) == expected


class TestNonTechDropped:
    @pytest.mark.parametrize("title", [
        "Sales Executive",
        "Sales Engineer",          # has "engineer" but non-tech wins
        "Civil Engineer",
        "Mechanical Engineer",
        "Production Engineer",
        "HR Manager",
        "Accountant",
        "Marketing Manager",
        "Staff Nurse",
        "Relationship Manager",
    ])
    def test_non_tech_returns_none(self, title):
        assert classify_category(title) is None


class TestEmergingAndScoped:
    def test_broad_tech_signal_kept_as_software(self):
        # "technical" is a broad tech signal but matches no specific bucket -> software
        assert classify_category("Technical Lead") == "software engineering and development"

    def test_unknown_neutral_title_dropped_without_scope(self):
        # no bucket, not non-tech, no broad tech signal, LLM off -> None
        assert classify_category("Growth Hacker") is None

    def test_unknown_neutral_title_kept_when_source_scoped(self):
        # a tech-scoped source (e.g. Unstop IT category) trusts the scope -> keep
        assert classify_category("Growth Hacker", source_scoped=True) == \
            "software engineering and development"

    def test_extra_context_can_supply_tech_signal(self):
        assert classify_category("Analyst", extra="python, sql, data pipelines") is not None


class TestAuditRegressions:
    """Cases the code audit found mis-bucketed. Guard against regression."""

    @pytest.mark.parametrize("title,expected", [
        # "\bbi\b" was a literal backspace in a plain string -> the substring never
        # matched, so BI roles fell through. Now " bi " keeps them in data science.
        ("BI Analyst", "data science and ai"),
        ("BI Developer", "data science and ai"),
        # "\bmts\b" (Member of Technical Staff) had the same literal-backspace bug.
        ("MTS", "software engineering and development"),
        ("MTS 2", "software engineering and development"),
    ])
    def test_word_token_rules_match(self, title, expected):
        assert classify_category(title) == expected

    @pytest.mark.parametrize("title", [
        "Security Guard",     # was kept as software via BROAD_TECH's bare "security"
        "Security Officer",
        "Watchman",
        "Electrician",
        "Plumber",
    ])
    def test_manual_labour_dropped(self, title):
        assert classify_category(title) is None


class TestPunctuationNormalization:
    """Real-world titles use hyphens / slashes; keywords must still match. The classifier
    normalizes punctuation to spaces so 'SAP-Developer' matches 'sap ', 'AI/ML' matches
    'ai/ml', etc. (see _norm / _norm_keyword)."""

    @pytest.mark.parametrize("title,expected", [
        ("SAP-Developer", "software engineering and development"),
        ("ERP/CRM Specialist", "software engineering and development"),
        ("AI/ML Engineer", "data science and ai"),
        ("UI/UX Designer", "ui/ux and product design"),
        ("Full-Stack Developer", "software engineering and development"),
        (".NET Developer", "software engineering and development"),
        ("ASP.NET Engineer", "software engineering and development"),
        ("Node.js Developer", "software engineering and development"),
    ])
    def test_punctuated_titles_match(self, title, expected):
        assert classify_category(title) == expected

    @pytest.mark.parametrize("title", [
        # '.net' must stay word-boundary-safe: normalizing to bare 'net' would otherwise
        # substring-match these non-tech words and mislabel them as software.
        "Cabinet Maker",
        "Magnet School Coordinator",
        "Bayonet Technician",
    ])
    def test_dotnet_boundary_no_false_positive(self, title):
        assert classify_category(title) is None


class TestExtraChoosesTheBucket:
    """`extra` (the source's own skill / work-function text) used to feed only the keep-or-drop
    decision -- it never influenced WHICH of the 8 buckets a job landed in. So every vague title,
    which is most of what a fresher-focused source carries, fell to the software-engineering
    default no matter what the source said the role actually was."""

    @pytest.mark.parametrize("title,extra,expected", [
        ("Associate", "Data Science Machine Learning Python", "data science and ai"),
        ("Trainee", "Quality Assurance Manual Testing", "qa and testing"),
        ("Intern", "Cloud Computing AWS Kubernetes", "cloud, devops and infrastructure"),
        ("Associate", "Penetration Testing Threat Modelling", "cybersecurity and infosec"),
    ])
    def test_vague_title_is_placed_by_its_skills(self, title, extra, expected):
        assert classify_category(title, extra=extra) == expected

    def test_the_title_still_wins_when_it_says_something(self):
        """A title-level bucket match is checked first and is not overridden by the skill blob."""
        assert classify_category("QA Automation Engineer",
                                 extra="Python AWS Kubernetes") == "qa and testing"

    def test_non_tech_veto_runs_before_the_skills_pass(self):
        """Unstop's `extra` is a candidate-facing blob: a sales role there really does list
        "C, C++, JAVA, PYTHON". The work-function has to get its veto in first, or every such
        row is rescued into a tech bucket by its own skills list."""
        assert classify_category("Team Lead - Renewal",
                                 extra="Sales Customer Success Java Python") is None


class TestCampusEngineerTitles:
    """"Graduate Engineer Trainee" and friends carry no domain word at all, so BROAD_TECH_RE
    saw the bare "engineer" and kept every one of them as software. The skills list is the only
    thing that says which KIND of engineer, and CAD tooling has no software reading."""

    def test_mechanical_campus_role_drops(self):
        assert classify_category("Graduate Engineer Trainee",
                                 extra="mechanical design autocad solidworks") is None

    def test_the_same_title_with_software_skills_is_kept(self):
        assert classify_category("Graduate Engineer Trainee",
                                 extra="java spring boot microservices") == \
            "software engineering and development"

    def test_shop_floor_supervisor_drops(self):
        assert classify_category("Fabrication Production Supervisor",
                                 extra="Production and Manufacturing Engineer") is None


class TestSiliconAndHardwareSurvive:
    """The niche adapter's docstring claims the classifier keeps VLSI on its merits once the
    blanket source trust is gone. It did not: none of this vocabulary appeared in any rule, so
    the role matched no bucket, no non-tech pattern and no broad signal, and was DROPPED."""

    @pytest.mark.parametrize("title,extra", [
        ("VLSI Design Intern", "verilog rtl asic"),
        ("Robotics Intern", "ros embedded"),
        ("Embedded Trainee", "fpga vhdl"),
        ("Chip Verification Intern", "systemverilog vlsi"),
    ])
    def test_kept(self, title, extra):
        assert classify_category(title, extra=extra) is not None

    def test_known_limitation_physical_design_engineer_still_drops(self):
        """A documented boundary, not an oversight. NON_TECH_RE lists "design engineer" to drop
        MECHANICAL design roles, and it is checked before any broad tech signal -- so the VLSI
        discipline that happens to share that exact phrase is collateral. Widening the silicon
        vocabulary cannot fix it without also re-admitting every mechanical design engineer;
        the fix would be a bucket-level "physical design" keyword, which is only worth adding if
        these roles show up in the delivered mix."""
        assert classify_category("Physical Design Engineer", extra="vlsi semiconductor") is None

    def test_basic_is_not_treated_as_asic(self):
        """"ASIC" would have been matched by a \basic\b alternative -- which also matches the
        English word "basic", present in half the non-tech listings on these boards."""
        assert classify_category("Office Assistant", extra="basic computer knowledge") is None


class TestBucketKeywordsMustNameTheirDomain:
    """Bucket keywords are matched BEFORE the non-tech veto, so a keyword generic enough to
    appear in a non-tech title silently outranks the drop rule sitting right next to it. Caught
    in a live delivery run: a bare "support executive" keyword filed "Customer Support
    Executive" -- a call-centre role -- under IT support, beating NON_TECH_RE's "customer
    support". A bucket keyword has to name the technical domain, not just the job shape."""

    def test_customer_support_is_not_it_support(self):
        assert classify_category("Customer Support Executive",
                                 extra="Communication Skills Customer Service") is None

    @pytest.mark.parametrize("title", [
        "Technical Support Executive", "Application Support Analyst",
        "Desktop Support Engineer", "IT Support Associate",
    ])
    def test_real_it_support_titles_still_land(self, title):
        assert classify_category(title, extra="windows troubleshooting") == \
            "it support and administration"


class TestFreeTextJdIsWeakerEvidenceThanAStructuredField:
    """Measured on 2,879 live Indeed jobs, 2026-08-05.

    The two kinds of `extra` are not comparable evidence. Unstop and Internshala give a short
    STRUCTURED field -- a work-function, a skills list -- where a non-tech word genuinely
    describes the job. Indeed and LinkedIn give 400 characters of free PROSE, where the same
    words appear incidentally. Treating prose like a structured field dropped 80 real tech jobs
    and mis-filed 113 more.
    """

    JD = ("We are a retail technology company. You will partner with finance, marketing and "
          "compliance teams to ship features.")

    def test_prose_cannot_veto_a_title_that_says_software(self):
        """The exact live failure: 'Jr. Software Dev Engineer' dropped on the word compliance."""
        assert classify_category("Jr. Software Dev Engineer", self.JD,
                                 extra_is_prose=True) is not None

    @pytest.mark.parametrize("title", [
        "Jr. Software Dev Engineer", "Software Development Manager, Unified Auth",
        "PHP Developer", "Zoho Developer", "Technical Lead, Software Development",
        "Engineer I Software Development", "Flutter Developer Intern", "Tech Lead-Java",
    ])
    def test_real_titles_that_were_being_dropped(self, title):
        assert classify_category(title, self.JD, extra_is_prose=True) is not None, title

    def test_a_structured_field_still_vetoes(self):
        """The niche tier depends on this: Unstop's work-function 'Sales' must still drop a job
        whose skills list happens to read 'C, C++, JAVA'."""
        assert classify_category("Graduate Engineer Trainee", "Sales and Business Development",
                                 extra_is_prose=False) is None

    def test_prose_still_vetoes_a_title_with_no_tech_signal(self):
        """Prose is weaker evidence, not ignored. A title that says nothing technical has
        nothing to outrank it."""
        assert classify_category("Key Account Manager", "Manage retail sales accounts.",
                                 extra_is_prose=True) is None

    def test_the_titles_own_veto_always_applies(self):
        assert classify_category("Sales Manager", "We build distributed systems in Go.",
                                 extra_is_prose=True) is None

    def test_prose_cannot_refile_an_informative_title(self):
        """Measured: 'Engineer III, Software' became QA because the description mentioned
        testing, and 'Senior Applications developer' became UI/UX. A wrong-but-kept job in the
        biggest bucket beats one confidently filed under the wrong one."""
        jd = "You will write unit tests and polish the UI design system."
        assert classify_category("Engineer III, Software", jd,
                                 extra_is_prose=True) == "software engineering and development"

    def test_prose_may_still_bucket_an_uninformative_title(self):
        """A title with no tech signal has nothing to lose, so prose is the best evidence left."""
        assert classify_category("Analyst", "Build machine learning models on our data platform.",
                                 extra_is_prose=True) == "data science and ai"

    def test_default_is_structured_so_existing_callers_are_unchanged(self):
        assert classify_category("Graduate Engineer Trainee",
                                 "Sales and Business Development") is None


class TestLinkedInHarvestRecoveries:
    """Titles the LinkedIn harvest (4,255 unique live jobs, 2026-08-07) proved we were losing.

    Every one is in one of this feed's eight categories and every one was DROPPED, because the
    rules were built from role words ("engineer", "analyst", "developer") and these titles name
    a rank, a tier or a platform instead. 13 of 945 drops -- small, but they are senior and
    enterprise roles, which is the opposite of noise.
    """

    @pytest.mark.parametrize("title,expected", [
        ("Chief Information Security Officer", "cybersecurity and infosec"),
        ("Information Security Officer", "cybersecurity and infosec"),
        ("SOC Specialist", "cybersecurity and infosec"),
        ("SOC L2 Sentinel", "cybersecurity and infosec"),
        ("SIEM Google Secops-Associate 2", "cybersecurity and infosec"),
        ("Web Development Specialist", "software engineering and development"),
        ("Workday HCM Consulting (Global Delivery Center)", "software engineering and development"),
        ("AS400_COBOL", "software engineering and development"),
        ("Sr Software Engineer - Iseries", "software engineering and development"),
        ("DBA Consultant", "it support and administration"),
        ("Mainframe Storage Administration", "it support and administration"),
        ("Sr Scrum lead", "product and project management"),
        ("Senior Digital Delivery Lead, Scrum - Ahmedabad, India",
         "product and project management"),
    ])
    def test_recovered(self, title, expected):
        assert classify_category(title) == expected

    @pytest.mark.parametrize("title", [
        # A bare "security officer" was tried and reverted: in India that is overwhelmingly a
        # security GUARD, and bucket keywords are read BEFORE the non-tech veto. "information
        # security" reaches the two real cases without reaching this one.
        "Security Officer",
        "Security Guard",
        # Bucket keywords must NAME their domain. These are the shapes that would break if any
        # of the new keywords were loosened.
        "Software Sales Executive",
        "Customer Support Executive",
        "Account Manager - AWS India",
        # Engineering, but not THIS feed's engineering. 9.2% of drops are these and they are
        # correct drops -- the first pass of the audit wrongly counted them as a blind spot.
        "Die Design Engineer",
        "Aerostructures Design Engineer",
        "Mechanical / Industrial Design Engineer",
        "Design engineer (BIW)",
        "Field Service Engineer",
    ])
    def test_still_dropped(self, title):
        assert classify_category(title) is None


class TestTradeEngineeringIsNotSoftwareEngineering:
    """Naukri files mechanical, civil and HVAC roles under "Engineering - Software & QA", and the
    classifier kept them because it sees the bare word "engineer".

    Found 2026-08-08 by the coverage measurement: the only jobs our matrix appeared to MISS were
    jobs this classifier should never have called tech in the first place. Verified against 4,601
    stored jobs from 8 sources -- 11 changed, all of them correct drops, none newly kept and none
    re-bucketed.
    """

    @pytest.mark.parametrize("title", [
        # the (ing)? gap: the alternation sits inside \b(...)\b, so "mechanical engineer" could
        # never match "Mechanical ENGINEERING Professional" -- the trailing \b fails mid-word.
        "Mechanical Engineering Professional", "Civil Engineering Lead",
        "Electrical Engineering Manager", "Process Engineering- Sr. Engineer",
        "Chemical Engineering & Biotechnology", "Structural Engineering Specialist",
        # disciplines with no software reading
        "Environmental Engineer", "Biomedical Engineer", "Marine Engineer",
        "Assistant Highway Engineer", "Piping Design Engineer", "Quantity Surveyor",
        "Draughtsman - Mechanical", "Sheet Metal Design Engineer", "Safety Engineer",
        "Cost and Estimation Engineer", "Estimation and Planning Engineer",
        "Billing Engineer (Civil)", "Site Coordinator", "Mechanical Technical Assistant",
        "Graduate Engineer Trainee - Mechanical",
        "Senior Engineer: Data Center - Mechanical & Thermal",
    ])
    def test_trade_engineering_titles_are_dropped(self, title):
        assert classify_category(title) is None

    @pytest.mark.parametrize("title", [
        "HVAC Application Engineer @ PUNE",       # `application engineer` is a bucket keyword
        "quality engineer electroplating",        # `quality engineer` is a bucket keyword
        "Senior Engineer- Injection Mold Design & Development",
    ])
    def test_a_hard_veto_beats_a_bucket_match(self, title):
        """These were kept because a CATEGORY_RULES keyword wins at step 1, before the non-tech
        veto ever runs. HARD_NON_TECH_RE is checked first for exactly this reason -- and it holds
        only trade words that cannot appear in a real software title."""
        assert classify_category(title) is None

    @pytest.mark.parametrize("title", [
        # each of these contains a word the new rules touch, and each is a real tech job
        "Site Reliability Engineer", "Site Reliability Engineering Manager",
        "Software Engineer - Pharma Domain", "Biotech Data Scientist",
        "Broadcasting Platform Engineer", "Data Pipeline Engineer",
        "Build and Release Engineer", "Embedded Software Engineer", "Firmware Engineer",
        "Engineering Manager", "Principal Engineer - Distributed Systems",
        "Cloud Infrastructure Engineer", "Systems Engineer", "Platform Engineer",
        "Application Security Engineer", "Performance Engineer",
        "Software Development Engineer in Test",
    ])
    def test_real_tech_titles_still_survive(self, title):
        """A drop rule that also removes a real tech job is worse than the leak it fixes -- the
        reader never sees the job at all. All 36 checked titles survived."""
        assert classify_category(title) is not None

    def test_dual_use_domains_are_deliberately_not_vetoed(self):
        """"pharma" and "biotech" are NOT in either list, on purpose: a real "Software Engineer,
        Pharma" exists, and a bare domain veto would drop it. The cost is that "Manager
        QA(Biotech)" is still kept -- one job, and the right side to err on."""
        from src.pipeline.categorize import HARD_NON_TECH_RE, NON_TECH_RE
        for term in ("pharma", "biotech"):
            assert not HARD_NON_TECH_RE.search(f" {term} ")
            assert not NON_TECH_RE.search(f" {term} ")

    def test_the_hard_list_stays_small(self):
        """It beats a bucket match, so every entry must be a word no software title can carry.
        If this fails because the list grew, check each new term against that bar."""
        from src.pipeline.categorize import HARD_NON_TECH_RE
        terms = HARD_NON_TECH_RE.pattern.count("|")
        assert terms <= 20, "HARD_NON_TECH_RE is a scalpel; put dual-use words in NON_TECH_RE"
