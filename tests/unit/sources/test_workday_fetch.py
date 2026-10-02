"""src.sources.workday._fetch pagination + total handling.

Workday sends the real `total` on the FIRST page only; every later page sends total=0.
The old code reassigned `total` each iteration, which both clobbered the count that gets
persisted as total_count (killing the registry's tech_heavy signal) AND made the loop's own
`offset >= total` early-exit fire at `40 >= 0`, so it always stopped after 2 pages no matter
what `pages` was -- a silent ~32% truncation measured across 20 live India boards.
"""
import pytest

from src.sources import workday


class FakeResp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p


class FakeSession:
    """Serves `total` on the first page only, mimicking the real wday/cxs API."""

    def __init__(self, total, page_size=20, total_on_first_page_only=True, status=200):
        self.total, self.page_size = total, page_size
        self.first_only, self.status = total_on_first_page_only, status
        self.calls = []

    def post(self, url, json=None, timeout=None):
        off = (json or {}).get("offset", 0)
        self.calls.append(off)
        n = max(0, min(self.page_size, self.total - off))
        payload = {
            "jobPostings": [{"title": f"Engineer {off + i}", "locationsText": "Pune, India",
                             "externalPath": f"/job/p{off + i}", "postedOn": "Posted 3 Days Ago"}
                            for i in range(n)],
            "total": (self.total if off == 0 else 0) if self.first_only else self.total,
        }
        return FakeResp(payload, self.status)


def _fetch(sess, pages=3):
    return workday._fetch(sess, "h.myworkdayjobs.com", "t", "s", pages=pages)


class TestTotalSurvivesPagination:
    def test_single_page_exposes_restart_safe_continuation(self):
        s = FakeSession(total=45)
        page = workday.fetch_workday_page(
            s, "h.myworkdayjobs.com", "t", "s", offset=20)
        assert len(page.jobs) == 20 and page.page_rows == 20
        assert page.next_offset == 40 and page.terminal is False
        assert s.calls == [20]

    def test_default_reads_to_reported_end_not_a_fixed_first_sixty(self):
        s = FakeSession(total=83)
        jobs, total = workday._fetch(s, "h.myworkdayjobs.com", "t", "s")
        assert len(jobs) == total == 83
        assert s.calls == [0, 20, 40, 60, 80]

    def test_all_requested_pages_are_fetched(self):
        s = FakeSession(total=183)
        jobs, total = _fetch(s, pages=3)
        assert len(jobs) == 60, "loop stopped early -- total was clobbered by a later page"
        assert s.calls == [0, 20, 40]

    def test_real_total_is_returned_not_zero(self):
        # total_count=0 makes tech_heavy (total >= 5 and tech/total >= 0.30) unsatisfiable
        _jobs, total = _fetch(FakeSession(total=183), pages=3)
        assert total == 183

    def test_still_stops_once_the_board_is_exhausted(self):
        s = FakeSession(total=30)
        jobs, total = _fetch(s, pages=5)
        assert len(jobs) == 30 and total == 30
        assert s.calls == [0, 20], "should stop as soon as offset passes total"

    def test_total_on_every_page_still_works(self):
        s = FakeSession(total=50, total_on_first_page_only=False)
        jobs, total = _fetch(s, pages=5)
        assert len(jobs) == 50 and total == 50

    def test_missing_total_does_not_stop_the_loop(self):
        # `total` falsy must mean "unknown", never "zero results left"
        s = FakeSession(total=100)
        s.first_only = True

        class NoTotal(FakeSession):
            def post(self, url, json=None, timeout=None):
                r = FakeSession.post(self, url, json, timeout)
                r._p.pop("total", None)
                return r

        s2 = NoTotal(total=100)
        jobs, total = _fetch(s2, pages=3)
        assert len(jobs) == 60, "no total at all should still page to the requested depth"
        assert total == 0

    def test_short_page_ends_the_loop(self):
        s = FakeSession(total=25)
        jobs, _t = _fetch(s, pages=5)
        assert len(jobs) == 25

    def test_non_200_signals_unreachable(self):
        # was: returned ([], 0), which the adapter could not tell apart from a live board
        # with zero India postings -> it recorded ok=True and let probation park the board.
        s = FakeSession(total=100, status=500)
        with pytest.raises(workday.BoardUnreachable):
            _fetch(s, pages=3)

    def test_configured_rail_bounds_a_broken_huge_total(self, monkeypatch):
        monkeypatch.setattr(workday.Config, "WORKDAY_MAX_PAGES_PER_BOARD", 2)
        s = FakeSession(total=10_000)
        result = workday._fetch(s, "h.myworkdayjobs.com", "t", "s")
        jobs, total = result
        assert len(jobs) == 40 and total == 10_000
        assert s.calls == [0, 20]
        assert result.outcome == "partial" and result.failure_kind == "capacity"

    def test_later_page_failure_is_partial_not_a_complete_snapshot(self):
        class Flaky(FakeSession):
            def post(self, url, json=None, timeout=None):
                if (json or {}).get("offset", 0) >= 20:
                    raise ConnectionError("page two reset")
                return super().post(url, json=json, timeout=timeout)

        result = _fetch(Flaky(total=80), pages=3)
        assert len(result.jobs) == 20 and result.total == 80
        assert result.outcome == "partial" and result.failure_kind == "transient"


class TestFailureCauseIsKept:
    """Release soak: Workday errors were counted, but the HTTP status and exception were
    thrown away, so no log line or retry row said why."""

    def test_non_200_page_keeps_its_http_status(self):
        page = workday.fetch_workday_page(
            FakeSession(total=5, status=429), "h.myworkdayjobs.com", "t", "s")
        assert (page.outcome, page.failure_kind, page.http_status) == (
            "failed", "rate_limited", 429)

    def test_exception_keeps_its_class_and_message(self):
        class Broken:
            def post(self, *args, **kwargs):
                raise ConnectionError("tls handshake reset")

        page = workday.fetch_workday_page(Broken(), "h.myworkdayjobs.com", "t", "s")
        assert page.failure_kind == "transient"
        assert (page.error_type, page.error) == ("ConnectionError", "tls handshake reset")

    def test_unreachable_board_carries_the_first_page_cause(self):
        with pytest.raises(workday.BoardUnreachable) as caught:
            _fetch(FakeSession(total=5, status=503))
        assert (caught.value.failure_kind, caught.value.http_status) == ("transient", 503)

    def test_adapter_logs_and_keeps_the_cause_of_an_unreachable_board(self, monkeypatch, caplog):
        import logging
        from src.adapters import workday as adapter_module
        from src.adapters.workday import WorkdayAdapter

        def unreachable(*args, **kwargs):
            raise workday.BoardUnreachable("h/t/s: no page", failure_kind="policy",
                                           http_status=403)

        monkeypatch.setattr(workday, "_fetch", unreachable)
        monkeypatch.setattr(adapter_module, "_thread_session", lambda: object())
        board = {"id": "t/s", "host": "h.myworkdayjobs.com", "tenant": "t", "site": "s"}
        adapter = WorkdayAdapter(claimed_boards=[board], claim_owner="worker")
        with caplog.at_level(logging.WARNING):
            assert adapter.fetch() == []
        assert adapter.run_outcome == "degraded"
        assert (adapter.run_failure["failure_kind"], adapter.run_failure["http_status"],
                adapter.run_failure["target_id"]) == ("policy", 403, "t/s")
        logged = [r for r in caplog.records if r.getMessage() == "workday board fetch failed"]
        assert logged and logged[0].http_status == 403

    def test_page_retry_row_records_the_http_status(self, monkeypatch):
        from src.adapters.workday import WorkdayAdapter
        from src.registry import board_scans
        calls = []
        monkeypatch.setattr(board_scans, "retry",
                            lambda work_id, **kwargs: calls.append(kwargs))
        adapter = WorkdayAdapter(claimed_scan_work={"work_id": "w1", "board": {}},
                                 claim_owner="worker")
        adapter._pending_results = [{"board": {"id": "t/s"}, "outcome": "failed",
                                     "failure_kind": "rate_limited", "http_status": 429}]
        adapter.commit()
        assert calls[0]["failure_kind"] == "rate_limited"
        assert calls[0]["error"] == "rate_limited http=429"


# --------------------------------------------------------------- listing archive hook
class TestEveryPostingIsArchived:
    def test_list_postings_including_one_without_a_path(self, archive_spool):
        postings = [
            {"title": "Engineer", "locationsText": "Pune, India", "externalPath": "/job/p1",
             "postedOn": "Posted 3 Days Ago", "bulletFields": ["R-1"]},
            {"title": "Analyst", "locationsText": "2 Locations", "postedOn": "Posted 30+ Days Ago"},
        ]

        class Session:
            def post(self, url, json=None, timeout=None):
                return FakeResp({"jobPostings": postings, "total": 2})

        page = workday.fetch_workday_page(Session(), "h.myworkdayjobs.com", "t", "s")
        assert page.page_rows == 2
        stored = archive_spool.rows()
        assert [row["item"] for row in stored] == postings
        assert {(row["source"], row["board"], row["kind"]) for row in stored} == {
            ("myworkdayjobs.com", "h.myworkdayjobs.com:t:s", "list")}

    def test_a_detail_page_is_archived_with_its_description(self, archive_spool):
        payload = {"jobPostingInfo": {"title": "Engineer", "location": "Pune", "jobDescription": (
            "<h2>Responsibilities</h2><p>Design and maintain payroll systems.</p>")}}

        class Session:
            @staticmethod
            def get(_url, timeout=12):
                return FakeResp(payload)

        workday.fetch_workday_jd_detail(
            Session(), "h.myworkdayjobs.com", "t", "s", "/job/engineer")
        stored = archive_spool.rows()
        assert len(stored) == 1 and stored[0]["kind"] == "detail"
        assert stored[0]["item"] == payload
