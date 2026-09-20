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
