from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src.adapters.detail import DetailAdapter


def _linkedin_work(key="li-1"):
    return {"work_key": key, "payload": {
        "deliverable_until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "job": {"id": "1", "url": "https://linkedin.com/jobs/view/1",
                "url_hash": "h", "title": "Backend Engineer"},
        "target": {"kind": "linkedin", "delivery_enabled": 1},
    }}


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
             "publication_precision": "exact",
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


def test_200_without_numeric_experience_emits_checked_unstated_once(mocker):
    work = _linkedin_work()
    row = dict(work["payload"]["job"], description="Build reliable backend services",
               detail_pending=False)
    mocker.patch("src.sources.linkedin.fetch_detail", return_value=(row, "complete"))
    mocker.patch("src.sources.proxy_pool.get_pool").return_value.report.return_value = None
    raw = SimpleNamespace(experience_source="unknown", experience_checked=False)
    mocker.patch("src.adapters.jobspy.JobSpyAdapter._to_raw", return_value=raw)
    settle = mocker.patch("src.registry.detail_work.settle")
    mark_seen = mocker.patch("src.registry.listings.mark_seen")
    adapter = DetailAdapter("linkedin", claimed_work=work,
                            proxy_choice=("proxy_1", "http://proxy"))

    assert adapter.fetch() == [raw]
    assert raw.experience_checked is True
    settle.assert_not_called()
    adapter.commit({"written": 1})
    settle.assert_called_once_with("li-1", "complete_checked_unstated")
    mark_seen.assert_called_once()


def test_404_closes_detail_without_emitting_or_marking_it_as_a_route_failure(mocker):
    work = _linkedin_work()
    mocker.patch("src.sources.linkedin.fetch_detail", return_value=(None, "gone"))
    pool = mocker.patch("src.sources.proxy_pool.get_pool").return_value
    settle = mocker.patch("src.registry.detail_work.settle")
    mark_seen = mocker.patch("src.registry.listings.mark_seen")

    assert DetailAdapter("linkedin", claimed_work=work,
                         proxy_choice=("proxy_1", "http://proxy")).fetch() == []
    settle.assert_called_once_with("li-1", "posting_gone")
    mark_seen.assert_called_once()
    pool.report.assert_called_once_with("proxy_1", "ok", site="linkedin",
                                        latency_ms=mocker.ANY)
    # The latency feeds the per-phone average that paces the phone (phone_rates.py).
    assert isinstance(pool.report.call_args.kwargs["latency_ms"], int)


def test_downstream_ingestion_failure_reschedules_the_fetched_detail(mocker):
    work = _linkedin_work()
    adapter = DetailAdapter("linkedin", claimed_work=work)
    adapter.work = work
    adapter._terminal_state = "complete_checked_unstated"
    retry = mocker.patch("src.registry.detail_work.retry", return_value="retry_wait")

    assert adapter.fail_ingestion(RuntimeError("mongo write failed")) is True
    retry.assert_called_once_with("li-1", error="ingestion:RuntimeError")
    assert adapter.work is None


def test_retry_that_reaches_freshness_boundary_is_closed_in_seen_ledger(mocker):
    work = _linkedin_work()
    mocker.patch("src.sources.linkedin.fetch_detail", return_value=(None, "blocked_429"))
    mocker.patch("src.sources.proxy_pool.get_pool").return_value.report.return_value = None
    mocker.patch("src.registry.detail_work.retry", return_value="freshness_expired")
    mark_seen = mocker.patch("src.registry.listings.mark_seen")

    assert DetailAdapter("linkedin", claimed_work=work,
                         proxy_choice=("proxy_1", "http://proxy")).fetch() == []
    mark_seen.assert_called_once_with(
        "jobspy", [("h", "https://linkedin.com/jobs/view/1")])


def test_degraded_detail_unit_keeps_its_cause_for_the_dispatcher(mocker):
    """Release soak: a degraded detail unit was counted as an error with no logged cause."""
    work = {"work_key": "ats-retry-key-0123456789", "payload": {
        "deliverable_until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "detail_spec": {"id": 1}}}
    mocker.patch("src.sources.ats.fetch_ats_detail", return_value=(None, "retry"))
    retry = mocker.patch("src.registry.detail_work.retry")
    adapter = DetailAdapter("ats", claimed_work=work)
    assert adapter.fetch() == []
    retry.assert_called_once_with("ats-retry-key-0123456789", error="detail_fetch_failed")
    assert adapter.run_outcome == "degraded"
    assert adapter.run_failure["failure_kind"] == "detail_fetch_failed"
    assert adapter.run_failure["target_id"] == "ats-retry-key-01"


def test_detail_exception_keeps_its_class_and_message(mocker):
    work = {"work_key": "ats-boom", "payload": {"detail_spec": {"id": 1}}}
    mocker.patch("src.sources.ats.fetch_ats_detail", side_effect=TimeoutError("read timed out"))
    mocker.patch("src.registry.detail_work.retry", return_value="retry_wait")
    adapter = DetailAdapter("ats", claimed_work=work)
    assert adapter.fetch() == []
    assert (adapter.run_failure["error_type"], adapter.run_failure["error"]) == (
        "TimeoutError", "read timed out")
