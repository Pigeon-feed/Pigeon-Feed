from datetime import datetime, timedelta, timezone

from src.adapters.detail import DetailAdapter


def test_expired_workday_detail_is_settled_before_any_http_call(mocker):
    boundary = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    work = {
        "work_key": "wd-expired",
        "payload": {
            "deliverable_until": boundary,
            "detail_spec": {"host": "h", "tenant": "t", "site": "s",
                            "external_path": "/job/1"},
        },
    }
    fetch = mocker.patch("src.sources.workday.fetch_workday_jd_detail")
    settle = mocker.patch("src.registry.detail_work.settle")

    assert DetailAdapter("workday", claimed_work=work).fetch() == []

    fetch.assert_not_called()
    settle.assert_called_once_with("wd-expired", "freshness_expired")


def test_expired_linkedin_detail_is_settled_before_phone_http(mocker):
    boundary = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    work = {"work_key": "li-expired", "payload": {
        "deliverable_until": boundary,
        "job": {"url": "https://linkedin.com/jobs/view/1", "url_hash": "h"},
    }}
    fetch = mocker.patch("src.sources.linkedin.fetch_detail")
    settle = mocker.patch("src.registry.detail_work.settle")
    mocker.patch("src.registry.listings.mark_seen")

    assert DetailAdapter("linkedin", claimed_work=work).fetch() == []
    fetch.assert_not_called()
    settle.assert_called_once_with("li-expired", "freshness_expired")


def test_linkedin_detail_candidate_runs_free_truth_gates_first():
    from src.adapters.jobspy import JobSpyAdapter

    adapter = JobSpyAdapter(claimed_targets=[])
    target = {"id": "linkedin:india", "kind": "linkedin", "slug": "|India",
              "delivery_enabled": 1}
    stale = {"id": "1", "src": "linkedin", "title": "Backend Engineer",
             "url": "https://linkedin.com/jobs/view/1", "url_hash": "h1",
             "location": "Bengaluru, Karnataka, India",
             "published": datetime.now(timezone.utc) - timedelta(days=2),
             "detail_pending": True, "india_context": True}
    out, candidates = [], []
    adapter._prepare_linkedin_detail(stale, target, out, candidates)
    assert len(out) == 1 and candidates == []

    fresh = dict(stale, id="2", url="https://linkedin.com/jobs/view/2", url_hash="h2",
                 location="Remote", published=datetime.now(timezone.utc))
    adapter._prepare_linkedin_detail(fresh, target, out, candidates)
    assert len(candidates) == 1
    assert candidates[0]["payload"]["deliverable_until"]
    changed = dict(fresh, title="Senior Backend Engineer")
    second = []
    adapter._prepare_linkedin_detail(changed, target, out, second)
    assert second[0]["fingerprint"] != candidates[0]["fingerprint"]
    changed_url = dict(fresh, url="https://linkedin.com/jobs/view/2?tracking=revision")
    third = []
    adapter._prepare_linkedin_detail(changed_url, target, out, third)
    assert third[0]["fingerprint"] != candidates[0]["fingerprint"]
