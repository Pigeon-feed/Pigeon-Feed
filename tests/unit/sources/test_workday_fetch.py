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
