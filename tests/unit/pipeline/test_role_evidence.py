from datetime import datetime, timedelta, timezone

from src.adapters.base import RawJob
from src.pipeline.pipeline import to_schema
from src.pipeline.role_evidence import (
    ROLE_EVIDENCE_MAX_CHARS,
    ROLE_EVIDENCE_VERSION,
    extract_role_evidence,
)
from src.sources.workday import fetch_workday_jd_detail


NOW = datetime(2026, 9, 8, tzinfo=timezone.utc)


def test_responsibility_section_is_selected_without_qualifications_or_benefits():
    raw = """
    <h2>About us</h2><p>We are a famous company.</p>
    <h2>Key Responsibilities</h2>
    <ul><li>Build reliable payment APIs.</li><li>Maintain PostgreSQL services.</li></ul>
    <h2>Qualifications</h2><p>Five years of experience.</p>
    <h2>Benefits</h2><p>Free lunch.</p>
    """
    got = extract_role_evidence(raw, source="greenhouse_description")
    assert got.status == "available"
    assert got.text == "Build reliable payment APIs.\nMaintain PostgreSQL services."
    assert "Qualifications" not in got.text and "Free lunch" not in got.text
    assert got.extraction_route == "greenhouse_description:responsibility_section"


def test_action_lines_are_a_role_neutral_fallback_for_unsectioned_text():
    got = extract_role_evidence(
        "Our team is growing. You will design dashboards and analyze customer data. "
        "Benefits include insurance.",
        source="indeed_description",
    )
    assert got.status == "available"
    assert "design dashboards" in got.text
    assert "Benefits" not in got.text
    assert got.extraction_route.endswith(":action_fallback")


def test_action_fallback_rejects_salary_accommodation_and_employer_boilerplate():
    got = extract_role_evidence(
        "You will build payment APIs. We support reasonable accommodation requests. "
        "The salary range is INR 12 lakh per year. Apply now and submit your resume.",
        source="workday_description",
    )
    assert got.text == "You will build payment APIs."
    assert "accommodation" not in got.text.lower()
    assert "salary" not in got.text.lower()


def test_structured_role_signal_is_preserved_without_pretending_it_is_a_jd_section():
    got = extract_role_evidence(
        "AI Engineering PyTorch model deployment",
        source="unstop_workfunction",
        kind="structured_role_signal",
    )
    assert got.status == "available"
    assert got.text == "AI Engineering PyTorch model deployment"
    assert got.extraction_route.endswith(":structured_role_signal")


def test_empty_evidence_has_an_explicit_pending_or_unavailable_state():
    assert extract_role_evidence("", pending=True).status == "pending"
    unavailable = extract_role_evidence("Employer branding with excellent benefits")
    assert unavailable.status == "unavailable"
    assert unavailable.text is None and unavailable.content_hash is None


def test_evidence_is_bounded_hashed_and_deterministic():
    raw = "Responsibilities\n" + "Build and maintain distributed services. " * 100
    first = extract_role_evidence(raw)
    second = extract_role_evidence(raw)
    assert len(first.text) <= ROLE_EVIDENCE_MAX_CHARS
    assert first.content_hash == second.content_hash
    assert first.version == ROLE_EVIDENCE_VERSION


def test_encoded_and_double_encoded_html_is_parsed_before_tags_are_removed():
    raw = (
        "&amp;lt;h2&amp;gt;Responsibilities&amp;lt;/h2&amp;gt;"
        "&amp;lt;ul&amp;gt;&amp;lt;li&amp;gt;Build payment APIs.&amp;lt;/li&amp;gt;"
        "&amp;lt;li&amp;gt;Maintain ledgers.&amp;lt;/li&amp;gt;&amp;lt;/ul&amp;gt;"
    )
    got = extract_role_evidence(raw)
    assert got.text == "Build payment APIs.\nMaintain ledgers."
    assert "<" not in got.text and "&amp;" not in got.text


def test_malformed_markup_lists_breaks_and_scripts_become_stable_plain_text():
    raw = ("<h3>Roles &amp; Responsibilities</h3><ul><li>Build APIs<br>Own uptime"
           "<li>Partner with support</ul><script>Build malware</script>")
    first = extract_role_evidence(raw)
    second = extract_role_evidence(first.text)
    assert first.text == "Build APIs\nOwn uptime\nPartner with support"
    assert "malware" not in first.text
    assert second.text == first.text


def test_typo_heading_and_nonverb_bullets_are_valid_inside_a_duties_section():
    got = extract_role_evidence(
        "Roles & Responsibilites\nPayment API ownership\nOn-call rotation\n"
        "Qualifications\nFive years of experience"
    )
    assert got.text == "Payment API ownership\nOn-call rotation"


def test_duties_section_removes_compensation_and_accommodation_boilerplate():
    got = extract_role_evidence(
        "Responsibilities\nBuild APIs\nSalary range INR 20 lakhs per year\n"
        "We support reasonable accommodation requests\nMaintain PostgreSQL\nBenefits\nLunch"
    )
    assert got.text == "Build APIs\nMaintain PostgreSQL"


def test_fallback_accepts_candidate_duties_but_rejects_company_action_prose():
    candidate = extract_role_evidence("You will build APIs and maintain PostgreSQL.")
    company = extract_role_evidence(
        "We build payment products and develop a better future for global customers."
    )
    assert candidate.status == "available"
    assert company.status == "unavailable" and company.text is None


def test_raw_input_is_bounded_before_decoding_and_extraction():
    got = extract_role_evidence("x" * 8000 + "Responsibilities: Build hidden APIs.")
    assert got.status == "unavailable"


def test_pipeline_persists_the_complete_evidence_contract():
    raw = RawJob(
        title="Backend Engineer",
        url="https://example.com/job/1",
        company="Acme",
        source="greenhouse.io",
        source_tag="ats:greenhouse",
        role_evidence_raw=(
            "Responsibilities\nBuild APIs and maintain distributed database services.\n"
            "Qualifications\nFive years of experience."
        ),
        role_evidence_source="greenhouse_description",
    )
    job = to_schema(
        raw,
        status="processed",
        expire_at=NOW + timedelta(days=10),
        now=NOW,
    )
    assert job.role_evidence_status == "available"
    assert job.role_evidence_text == "Build APIs and maintain distributed database services."
    assert job.role_evidence_hash
    assert job.role_evidence_version == ROLE_EVIDENCE_VERSION
    assert job.role_evidence_route == "greenhouse_description:responsibility_section"


def test_workday_detail_keeps_the_same_jd_used_for_experience():
    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"jobPostingInfo": {"jobDescription": (
                "<h2>Responsibilities</h2><p>Design and maintain payroll systems.</p>"
                "<h2>Qualifications</h2><p>3-5 years of experience.</p>"
            )}}

    class Session:
        @staticmethod
        def get(_url, timeout=12):
            return Response()

    detail = fetch_workday_jd_detail(
        Session(), "acme.wd1.myworkdayjobs.com", "acme", "Careers", "/job/engineer"
    )
    assert detail["experience"]
    assert "Design and maintain payroll systems" in detail["role_evidence_raw"]
    assert detail["role_evidence_source"] == "workday_description"
