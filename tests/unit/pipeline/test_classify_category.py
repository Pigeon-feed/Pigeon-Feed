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
