import json
from pathlib import Path

from tools.collect_matcher_evidence import (
    _url_source_id,
    collect_naukri,
    select_reviewed_jobs,
)


def test_url_source_id_reads_final_numeric_slug_component():
    assert _url_source_id("https://example/jobs/backend-role-050926015052") == "050926015052"
    assert _url_source_id("https://example/no-numeric-id") is None


def test_collect_naukri_keeps_public_description_without_url_or_company():
    class Session:
        def get(self, _url, *, params=None, headers=None, timeout=None):
            del params, headers, timeout

            class Response:
                status_code = 200
                text = ('{"jobDetails":{"description":"<p>Build APIs</p>",'
                        '"functionalArea":"Engineering"}}')

            return Response()

    result = collect_naukri({
        "abc": {
            "title": "Backend Engineer",
            "source": "naukri.com",
            "job_url": "https://www.naukri.com/backend-engineer-050926015052",
        }
    }, session=Session())

    assert result["abc"]["description"] == "Build APIs"
    assert result["abc"]["job_function"] == "Engineering"
    assert "job_url" not in result["abc"]
    assert "company" not in result["abc"]


def test_reviewed_selection_balances_supported_sources_and_honours_exclusion():
    review = Path("temp_files/unit-matcher-evidence-selection.jsonl")
    rows = []
    for job_id, role in (("n1", "software.backend"),
                         ("n2", "data.engineer"),
                         ("u1", "people.recruiter")):
        rows.extend((
            {"job_id": job_id, "role_id": role, "label": "relevant"},
            {"job_id": job_id, "role_id": "sales.executive", "label": "not_relevant"},
        ))
    review.parent.mkdir(parents=True, exist_ok=True)
    review.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    corpus = {
        "n1": {"source": "naukri.com"},
        "n2": {"source": "naukri.com"},
        "u1": {"source": "unstop.com"},
    }

    selected = select_reviewed_jobs(corpus, [review], limit=2, excluded={"n1"})

    assert set(selected) == {"n2", "u1"}
