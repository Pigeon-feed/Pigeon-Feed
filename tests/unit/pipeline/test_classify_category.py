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
