import pytest

from src.discovery.feed_parser import (
    clean_remove_apply,
    clean_lever_url,
    clean_icims_url,
    clean_unstop_url,
    clean_job_title,
)

# ---------------------------------------------------------
# clean_remove_apply
# ---------------------------------------------------------

def test_clean_remove_apply_removes_apply_suffix():
    url = "https://company.breezy.hr/p/998877-devops-engineer/apply"
    expected = "https://company.breezy.hr/p/998877-devops-engineer"

    assert clean_remove_apply(url) == expected


def test_clean_remove_apply_removes_application_suffix():
    url = "https://company.workdayjobs.com/en-US/job/DevOps/application"
    expected = "https://company.workdayjobs.com/en-US/job/DevOps"

    assert clean_remove_apply(url) == expected


def test_clean_remove_apply_strips_query_params():
    url = "https://example.com/job/123/apply?ref=linkedin&utm=abc"
    expected = "https://example.com/job/123"

    assert clean_remove_apply(url) == expected


# ---------------------------------------------------------
# clean_lever_url
# ---------------------------------------------------------

def test_clean_lever_url_removes_query_and_keeps_job_id():
    url = "https://jobs.lever.co/google/a1b2c3d4-e5f6?source=linkedin"
    expected = "https://jobs.lever.co/google/a1b2c3d4-e5f6"

    assert clean_lever_url(url) == expected


def test_clean_lever_url_with_trailing_slash():
    url = "https://jobs.lever.co/google/a1b2c3d4-e5f6/"
    expected = "https://jobs.lever.co/google/a1b2c3d4-e5f6"

    assert clean_lever_url(url) == expected


# ---------------------------------------------------------
# clean_icims_url
# ---------------------------------------------------------

def test_clean_icims_url_rebuilds_path_and_adds_required_params():
    url = "https://careers.icims.com/jobs/1234/devops-engineer/job?mobile=true"
    cleaned = clean_icims_url(url)

    assert cleaned.startswith(
        "https://careers.icims.com/jobs/1234/devops-engineer/job"
    )
    assert "mobile=false" in cleaned
    assert "needsRedirect=false" in cleaned


def test_clean_icims_url_returns_original_if_pattern_not_matched():
    url = "https://careers.icims.com/search/jobs"
    assert clean_icims_url(url) == url


# ---------------------------------------------------------
# clean_unstop_url
# ---------------------------------------------------------

def test_clean_unstop_url_removes_amp_suffix():
    url = "https://unstop.com/jobs/software-engineer-12345/amp"
    expected = "https://unstop.com/jobs/software-engineer-12345"

    assert clean_unstop_url(url) == expected


def test_clean_unstop_url_unchanged_without_amp():
    url = "https://unstop.com/jobs/software-engineer-12345"
    assert clean_unstop_url(url) == url


# ---------------------------------------------------------
# clean_job_title
# ---------------------------------------------------------

def test_clean_job_title_removes_html_tags():
    raw_title = "Hiring <b>DevOps Engineer</b> in <i>India</i>"
    expected = "Hiring DevOps Engineer in India"

    assert clean_job_title(raw_title) == expected


def test_clean_job_title_normalizes_whitespace():
    raw_title = "Hiring   <b>DevOps</b>    Engineer"
    expected = "Hiring DevOps Engineer"

    assert clean_job_title(raw_title) == expected


def test_clean_job_title_handles_empty_input():
    assert clean_job_title("") == ""
