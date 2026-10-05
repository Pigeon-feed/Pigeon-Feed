import sys
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import board_url_extract as ex  # noqa: E402


def test_api_urls_become_board_urls():
    text = """
    https://boards-api.greenhouse.io/v1/boards/Acme/jobs
    https://api.ashbyhq.com/posting-api/job-board/Beta
    https://api.smartrecruiters.com/v1/companies/Gamma/postings?limit=10
    """
    got = {(row.ats_platform, row.canonical_url) for row in ex.extract_findings(text)}
    assert got == {
        ("greenhouse", "https://boards.greenhouse.io/Acme"),
        ("ashby", "https://jobs.ashbyhq.com/Beta"),
        ("smartrecruiters", "https://careers.smartrecruiters.com/Gamma"),
    }


def test_subdomain_and_unsupported_platforms_are_recognized():
    text = "https://foo.breezy.hr/p/1 https://bar.recruitee.com/o/dev"
    got = {(row.ats_platform, row.canonical_url) for row in ex.extract_findings(text)}
    assert got == {("breezy_hr", "https://foo.breezy.hr"),
                   ("recruitee", "https://bar.recruitee.com")}


def test_successfactors_strong_endpoint_on_custom_domain():
    rows = ex.extract_findings(
        'POST https:\\/\\/careers.wipro.com\\/services\\/recruiting\\/v1\\/jobs')
    assert [(row.ats_platform, row.canonical_url, row.fingerprint) for row in rows] == [
        ("successfactors", "https://careers.wipro.com/search/", "successfactors_endpoint")]


def test_successfactors_page_markers_require_a_job_surface():
    rows = ex.extract_findings(
        '<div class="csb-page"><span class="paginationLabel">1 of 2</span></div>',
        source_url="https://jobs.example.com/search/")
    assert rows[0].ats_platform == "successfactors"
    assert rows[0].canonical_url == "https://jobs.example.com/search/"
    assert not ex.extract_findings("SuccessFactors customer story",
                                   source_url="https://example.com/")


def test_tracking_punctuation_is_not_part_of_url():
    rows = ex.extract_findings("See (https://jobs.lever.co/acme).")
    assert rows[0].canonical_url == "https://jobs.lever.co/acme"


def test_workday_locale_prefix_is_not_the_site_name():
    rows = ex.extract_findings("https://caa.wd1.myworkdayjobs.com/en-US/Careers/job/123")
    assert rows[0].canonical_url == "https://caa.wd1.myworkdayjobs.com/Careers"
    assert not ex.extract_findings("https://caa.wd1.myworkdayjobs.com/en-US")
