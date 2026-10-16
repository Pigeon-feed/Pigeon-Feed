import json
from datetime import datetime, timezone

import pytest

from src.sources import indeed
from src.sources.jobspy import BLOCKED, BROKEN, OK, make_slug, native_fetcher_for


NOW_MS = int(datetime(2026, 9, 5, 8, tzinfo=timezone.utc).timestamp() * 1000)


def _target(term="", location="India"):
    return {"kind": "indeed", "slug": make_slug(term, location)}


def _raw(key="a"):
    return {"key": key, "title": "Backend Engineer", "datePublished": NOW_MS,
            "dateOnIndeed": NOW_MS, "description": {"html": "Needs 2 years experience"},
            "location": {"formatted": {"long": "Bengaluru, Karnataka"}},
            "attributes": [{"label": "Full-time"}],
            "employer": {"name": "Acme"}, "compensation": {}, "recruit": {}}


def _response(rows, cursor=None):
    return json.dumps({"data": {"jobSearch": {
        "results": [{"job": row} for row in rows],
        "pageInfo": {"nextCursor": cursor},
    }}})


def test_query_is_date_sorted_and_allows_a_blank_keyword():
    query = indeed._graphql_query("", "India", None, 6)
    assert "sort: DATE" in query
    assert "sort: RELEVANCE" not in query
    assert "what:" not in query
    assert 'field: "dateOnIndeed"' in query
    assert "filters: {{" not in query
    assert query.count("{") == query.count("}")


def test_fetch_maps_precise_dates_location_and_experience():
    calls = []

    def http(payload):
        calls.append(payload)
        return 200, _response([_raw()])

    rows, meta = indeed.fetch_target(_target(), lambda hashes: set(hashes), http=http,
                                     results=100, hours=6,
                                     now=datetime(2026, 9, 5, 9, tzinfo=timezone.utc))
    assert meta["verdict"] == OK and meta["sort"] == "DATE"
    assert len(rows) == 1 and rows[0]["location"] == "Bengaluru, Karnataka"
    assert rows[0]["published"].tzinfo is timezone.utc
    assert rows[0]["source_refreshed_at"].tzinfo is timezone.utc
    assert rows[0]["experience_source"] == "jd_numeric"
    assert "2 years experience" in rows[0]["role_evidence_raw"]
    assert rows[0]["role_evidence_source"] == "indeed_description"
    assert "sort: DATE" in calls[0]["query"]


def test_indeed_rounded_publication_is_a_day_but_a_real_clock_is_exact():
    rounded = datetime(2026, 9, 5, 5, tzinfo=timezone.utc)
    exact = datetime(2026, 9, 5, 8, 37, tzinfo=timezone.utc)
    day_row = indeed._row(dict(_raw("day"), datePublished=int(rounded.timestamp() * 1000)), "India")
    exact_row = indeed._row(dict(_raw("clock"), datePublished=int(exact.timestamp() * 1000)), "India")
    assert day_row["publication_precision"] == "day"
    assert exact_row["publication_precision"] == "exact"
    assert day_row["source_posted_value"] == int(rounded.timestamp() * 1000)
    assert day_row["publication_provenance"] == "indeed.datePublished"


def test_duplicate_keys_and_seen_cache_are_applied_before_emission():
    rows, meta = indeed.fetch_target(
        _target("software engineer"), lambda hashes: set(),
        http=lambda payload: (200, _response([_raw(), _raw()])), results=100)
    assert rows == [] and meta["rows_seen"] == 1 and meta["new_rows"] == 0


def test_a_small_requested_sample_is_not_mislabeled_as_the_platform_cap():
    rows, meta = indeed.fetch_target(
        _target("software engineer"), lambda hashes: set(hashes),
        http=lambda payload: (200, _response([_raw()], cursor="more")), results=1,
        now=datetime(2026, 9, 5, 9, tzinfo=timezone.utc))
    assert rows and meta["depth_limit_reached"] is True
    assert meta["platform_cap_reached"] is False and meta["cap_reached"] is False


def test_graphql_shape_change_is_broken_not_empty():
    rows, meta = indeed.fetch_target(
        _target(), lambda hashes: set(hashes),
        http=lambda payload: (200, '{"data": {}}'), results=100)
    assert rows == [] and meta["verdict"] == BROKEN


@pytest.mark.parametrize("status", [403, 406, 429, 503])
def test_indeed_refusal_status_is_blocked_with_no_rows(status):
    rows, meta = indeed.fetch_target(
        _target(), lambda hashes: set(hashes),
        http=lambda payload: (status, "request refused"), results=100)
    assert rows == []
    assert meta["verdict"] == BLOCKED
    assert f"HTTP {status}" in meta["blocked_reason"]


def test_failed_request_is_still_counted():
    def boom(_payload):
        raise indeed.TransportError("network down")
    _rows, meta = indeed.fetch_target(_target(), lambda hashes: set(hashes),
                                      http=boom, results=100)
    assert meta["pages"] == 1


def test_jobspy_dispatches_indeed_to_date_sorted_client():
    assert native_fetcher_for("indeed") is indeed.fetch_target


def test_graphql_country_header_uses_api_code_not_domain_slug():
    captured = {}

    class Session:
        def post(self, _url, **kwargs):
            captured.update(kwargs["headers"])
            return type("Response", (), {"status_code": 200, "text": _response([])})()

    indeed._default_http(Session(), 10)({"query": "query"})
    assert captured["indeed-co"] == "IN"


def test_scan_mode_follows_one_cursor_per_work_unit():
    target = dict(_target(), _scan_continuation={"page": 1, "cursor": None,
                                                 "offset": 0, "old_page_streak": 0})
    calls = []

    def http(payload):
        calls.append(payload)
        return 200, _response([_raw("a")], cursor="next")

    rows, meta = indeed.fetch_target(target, lambda hashes: set(hashes), http=http,
                                     results=2,
                                     now=datetime(2026, 9, 5, 9, tzinfo=timezone.utc))
    assert rows and len(calls) == 1
    assert meta["next_continuation"]["cursor"] == "next"
    assert meta["next_continuation"]["offset"] == 1


# --------------------------------------------------------------- listing archive hook
def test_every_result_is_archived_even_when_the_feed_keeps_none(archive_spool):
    """Results older than the window and results the seen-cache already knows were dropped
    before the old archive hook (in the pipeline) ever saw them."""
    fresh, old = _raw("a"), _raw("b")
    fresh["title"], old["title"] = "Backend Engineer", "Data Engineer"
    old["datePublished"] = old["dateOnIndeed"] = NOW_MS - 30 * 86_400_000
    rows, meta = indeed.fetch_target(
        _target("software engineer"), lambda hashes: set(),            # nothing is new
        http=lambda payload: (200, _response([fresh, old])), results=100, hours=6,
        now=datetime(2026, 9, 5, 9, tzinfo=timezone.utc))
    assert rows == []
    stored = archive_spool.rows()
    assert [row["item"] for row in stored] == [fresh, old]
    assert stored[0]["source"] == "indeed.com" and stored[0]["kind"] == "list"
    assert stored[0]["board"] == "software engineer|India"
