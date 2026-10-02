from tools.diff_calibration_corpus import new_title_rows, title_key


def _row(job_id, title, family="ats"):
    return {"_id": job_id, "title": title, "adapter_family": family}


def test_title_identity_normalizes_unicode_case_and_whitespace():
    assert title_key("  FULL\u212a  Stack\tEngineer ") == "fullk stack engineer"


def test_diff_requires_new_job_id_and_title_and_deduplicates_new_titles():
    before = [_row("1", "Backend Engineer")]
    after = [
        _row("1", "Backend Engineer"),
        _row("2", " backend   engineer "),
        _row("3", "Data Engineer", "jobspy"),
        _row("4", "DATA ENGINEER", "niche"),
        _row("5", "Accountant", "workday"),
    ]
    rows, report = new_title_rows(before, after)
    assert [(row["_id"], row["title"]) for row in rows] == [
        ("3", "Data Engineer"),
        ("5", "Accountant"),
    ]
    assert report == {
        "after_only_job_ids": 4,
        "skipped_existing_title": 1,
        "skipped_duplicate_new_title": 1,
    }
