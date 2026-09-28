from datetime import datetime, timezone

from tools.export_calibration_corpus import (_job_query, _jsonable, _mode_error,
                                             _select_offline_rows,
                                             _configure_dns_server,
                                             _seedlist_uri, _utc_datetime)


def test_normal_export_requires_processed_jobs_inside_freshness_window():
    since = datetime(2026, 9, 4, tzinfo=timezone.utc)
    until = datetime(2026, 9, 5, tzinfo=timezone.utc)

    assert _job_query(ignore_freshness=False, since=since, until=until) == {
        "status": "processed",
        "published_time": {"$gte": since, "$lte": until},
    }


def test_dev_matching_export_can_ignore_freshness_without_changing_job_state():
    since = datetime(2026, 9, 4, tzinfo=timezone.utc)
    until = datetime(2026, 9, 5, tzinfo=timezone.utc)

    assert _job_query(ignore_freshness=True, since=since, until=until) == {
        "status": "processed",
    }


def test_time_forward_window_is_based_on_first_insert_time():
    since = datetime(2026, 9, 4, tzinfo=timezone.utc)
    until = datetime(2026, 9, 5, tzinfo=timezone.utc)

    assert _job_query(
        ignore_freshness=True,
        since=since,
        until=until,
        added_since=since,
        added_until=until,
    ) == {
        "status": "processed",
        "added_at": {"$gte": since, "$lte": until},
    }


def test_time_forward_bound_requires_timezone_and_normalizes_to_utc():
    assert _utc_datetime("2026-09-08T12:00:00+05:30") == datetime(
        2026, 9, 8, 6, 30, tzinfo=timezone.utc
    )
    try:
        _utc_datetime("2026-09-08T12:00:00")
    except ValueError:
        pass
    else:
        raise AssertionError("a timezone-free validation boundary must be rejected")


def test_jsonable_treats_pymongo_naive_datetime_as_utc():
    assert _jsonable(datetime(2026, 9, 8, 11, 34)) == "2026-09-08T11:34:00+00:00"


def test_offline_rows_deduplicate_and_do_not_require_an_existing_current_vector():
    jobs = [
        {"_id": "b", "dedup_key": "same", "title": "Backend Engineer",
         "source": "linkedin.com", "embedding_status": "pending"},
        {"_id": "a", "dedup_key": "same", "title": "Backend Engineer",
         "source": "indeed.com", "embedding_status": "done"},
        {"_id": "c", "title": "Nurse", "source": "myworkdayjobs.com"},
        {"_id": "empty", "title": "", "source": "greenhouse.io"},
    ]

    rows = _select_offline_rows(jobs)

    assert [(row["_id"], row["adapter_family"]) for row in rows] == [
        ("c", "workday"),
        ("a", "jobspy"),
    ]


def test_freshness_bypass_is_impossible_for_prod():
    assert _mode_error(target="prod", ignore_freshness=True, offline_reembed=True) == (
        "--ignore-freshness is restricted to --target dev"
    )
    assert _mode_error(target="dev", ignore_freshness=True, offline_reembed=True) is None


def test_process_local_dns_override_accepts_only_an_ip(monkeypatch):
    import dns.resolver

    class Resolver:
        nameservers = ["192.0.2.1"]

    resolver = Resolver()
    monkeypatch.setattr(dns.resolver, "get_default_resolver", lambda: resolver)
    assert _configure_dns_server("1.1.1.1") == "1.1.1.1"
    assert resolver.nameservers == ["1.1.1.1"]


def test_process_local_dns_override_can_be_omitted_or_rejects_hostname():
    assert _configure_dns_server(None) is None
    try:
        _configure_dns_server("resolver.example")
    except ValueError:
        pass
    else:
        raise AssertionError("a hostname must not be accepted as an explicit DNS server")


def test_seedlist_fallback_preserves_encoded_credentials_and_merges_public_options():
    uri = _seedlist_uri(
        "mongodb+srv://user:p%40ss@cluster.example/?retryWrites=true",
        "a.example:27017,b.example:27017",
        "authSource=admin&replicaSet=atlas-example",
    )
    assert uri.startswith("mongodb://user:p%40ss@a.example:27017,b.example:27017/")
    assert "retryWrites=true" in uri
    assert "authSource=admin" in uri
    assert "replicaSet=atlas-example" in uri
    assert "tls=true" in uri


def test_seedlist_fallback_rejects_unsafe_hosts():
    try:
        _seedlist_uri("mongodb+srv://u:p@cluster.example/", "https://bad.example")
    except ValueError:
        pass
    else:
        raise AssertionError("non-host seed syntax must be rejected")
