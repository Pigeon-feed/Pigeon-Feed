"""A fetcher's return value is a HEALTH VERDICT, and these tests assert the verdict the
registry ends up recording -- not just the shape the fetcher returned.

Returning None means "board unhealthy": the adapter maps it to ok=False, and
registry.apply_result then increments consecutive_failures, backs off exponentially, and
sets is_active=0 on the 8th consecutive one. So a live company with no current openings
must NOT return None, or the catalog silently prunes its own healthy long tail.
"""
import pytest
from datetime import datetime, timedelta, timezone

from src.registry.tiering import apply_result
from src.sources import ats
from src.sources import workday as wd

NOW = 1_800_000_000


def _board(**kw):
    b = {"id": "ke:acme", "consecutive_failures": 0, "poll_tier": "medium",
         "last_india_seen": None, "probation_checks": 0, "has_india": 0}
    b.update(kw)
    return b


def _verdict_after_repeated(ok, n, india_count=0):
    """Run n consecutive polls with this outcome and report the final registry state."""
    b = _board()
    upd = {}
    for _ in range(n):
        upd = apply_result(b, india_count=india_count, ok=ok, total=0, now=NOW)
        b = {**b, **upd}
    return b


class TestEmptyBoardIsNotAFailure:
    def test_repeated_failures_do_not_change_catalog_membership(self):
        b = _verdict_after_repeated(ok=False, n=8)
        assert b["is_active"] == 1
        assert b["health_state"] == "retrying"

    def test_repeated_empty_polls_keep_the_board_alive(self):
        b = _verdict_after_repeated(ok=True, n=12)
        assert b["is_active"] == 1, "an empty-but-alive board must never be deactivated"
        assert b["consecutive_failures"] == 0
        assert b["last_status"] == "empty"
        assert b["poll_tier"] == "dormant", "it should be PARKED on the slow cadence, not killed"


@pytest.fixture
def http(monkeypatch):
    """Stub the module's HTTP helpers. `None` means transport failure (what the real
    helpers return on error); anything else is a response that genuinely arrived."""
    def apply(json_ret=None, text_ret=None, post_ret=None):
        monkeypatch.setattr(ats, "_get_json", lambda *a, **k: json_ret)
        monkeypatch.setattr(ats, "_get_text", lambda *a, **k: text_ret)
        monkeypatch.setattr(ats, "_post_json_body", lambda *a, **k: post_ret)
    return apply


_KEKA_HTML = "portal 12345678-1234-1234-1234-123456789abc"


class TestEmptyVsUnreachable:
    """Each India-native fetcher must distinguish the two. Empty -> (name, [], etag)."""

    def test_keka_empty_board_is_alive(self, http):
        http(json_ret=[], text_ret=_KEKA_HTML)
        res = ats.fetch_keka("acme")
        assert res is not None, "empty Keka board must not be reported as unhealthy"
        assert res[1] == []

    def test_keka_transport_failure_is_unhealthy(self, http):
        http(json_ret=None, text_ret=_KEKA_HTML)
        assert ats.fetch_keka("acme") is None

    def test_keka_dead_careers_page_is_unhealthy(self, http):
        http(json_ret=[], text_ret=None)
        assert ats.fetch_keka("acme") is None

    def test_zoho_empty_board_is_alive(self, http):
        http(json_ret={"data": []})
        res = ats.fetch_zoho("acme")
        assert res is not None and res[1] == []

    def test_zoho_transport_failure_is_unhealthy(self, http):
        http(json_ret=None)
        assert ats.fetch_zoho("acme") is None

    def test_greythr_empty_board_is_alive(self, http):
        http(post_ret={"data": []})
        res = ats.fetch_greythr("acme")
        assert res is not None and res[1] == []

    def test_greythr_transport_failure_is_unhealthy(self, http):
        http(post_ret=None)
        assert ats.fetch_greythr("acme") is None

    def test_zappyhire_empty_board_is_alive(self, http):
        http(json_ret={"results": {"hits": []}})
        res = ats.fetch_zappyhire("acme")
        assert res is not None and res.jobs == []

    def test_zappyhire_transport_failure_is_unhealthy(self, http):
        http(json_ret=None)
        assert ats.fetch_zappyhire("acme") is None


class TestMalformedElementsAreSkippedNotFatal:
    """One junk element must cost that posting, not the board."""

    def test_keka_null_entry(self, http):
        http(text_ret=_KEKA_HTML,
             json_ret=[{"title": "A", "id": "1"}, None, {"title": "C", "id": "3"}])
        res = ats.fetch_keka("acme")
        assert res is not None and len(res[1]) == 2

    def test_zoho_null_entry(self, http):
        http(json_ret={"data": [{"Posting_Title": "A", "id": "1"}, None]})
        res = ats.fetch_zoho("acme")
        assert res is not None and len(res[1]) == 1

    def test_greythr_null_entry(self, http):
        http(post_ret={"data": [{"title": "A", "slug": "a"}, None]})
        res = ats.fetch_greythr("acme")
        assert res is not None and len(res[1]) == 1

    def test_zappyhire_null_entry(self, http):
        http(json_ret={"results": {"hits": [
            {"_source": {"title": "A", "job": 1}, "sort": [1_750_000_000_000]}, None]}})
        point = datetime.fromtimestamp(1_750_000_000, tz=timezone.utc)
        res = ats.fetch_zappyhire("acme", now=point + timedelta(hours=1))
        assert res is not None and len(res.jobs) == 1


class TestGlobalFetchersUnchanged:
    """The 6 global fetchers already separated shape from emptiness -- don't regress them."""

    def test_greenhouse_empty(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda *a, **k: ({"jobs": []}, "e1", "changed", None, None))
        monkeypatch.setattr(ats, "_get_json", lambda *a, **k: {"name": "Acme"})
        res = ats.fetch_greenhouse("acme")
        assert res is not None and res.jobs == []

    def test_greenhouse_transport_failure(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda *a, **k: (None, None, "failed", "transient", None))
        result = ats.fetch_greenhouse("acme")
        assert result.outcome == "failed" and result.failure_kind == "transient"

    def test_lever_empty(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda *a, **k: ([], "e1", "changed", None, None))
        result = ats.fetch_lever("acme")
        assert result.outcome == "changed" and result.jobs == []


class TestWorkdayUnreachableIsDistinct:
    class _Dead:
        def post(self, *a, **k):
            raise ConnectionError("down")

    class _Non200:
        def post(self, *a, **k):
            class R:
                status_code = 503

                def json(self):
                    return {}
            return R()

    class _EmptyOk:
        def post(self, *a, **k):
            class R:
                status_code = 200

                def json(self):
                    return {"total": 0, "jobPostings": []}
            return R()

    def test_total_failure_raises(self):
        with pytest.raises(wd.BoardUnreachable):
            wd._fetch(self._Dead(), "h", "t", "s", pages=3)

    def test_non_200_raises(self):
        with pytest.raises(wd.BoardUnreachable):
            wd._fetch(self._Non200(), "h", "t", "s", pages=3)

    def test_live_board_with_zero_jobs_does_not_raise(self):
        jobs, total = wd._fetch(self._EmptyOk(), "h", "t", "s", pages=3)
        assert jobs == [] and total == 0

    def test_later_page_failure_keeps_what_we_got(self):
        class Flaky:
            def __init__(self):
                self.n = 0

            def post(self, *a, **k):
                self.n += 1
                if self.n > 1:
                    raise ConnectionError("dropped")

                class R:
                    status_code = 200

                    def json(self):
                        return {"total": 500, "jobPostings": [
                            {"title": "E", "externalPath": "/job/1", "locationsText": "Pune"}]}
                return R()

        jobs, total = wd._fetch(Flaky(), "h", "t", "s", pages=3)
        assert len(jobs) == 1 and total == 500, "page 1 succeeded -> board is alive"

    def test_null_posting_is_skipped_not_fatal(self):
        class S:
            def post(self, *a, **k):
                class R:
                    status_code = 200

                    def json(self):
                        return {"total": 3, "jobPostings": [
                            {"title": "A", "externalPath": "/job/a", "locationsText": "Pune"},
                            None,
                            {"title": "C", "externalPath": "/job/c", "locationsText": "Pune"}]}
                return R()

        jobs, _t = wd._fetch(S(), "h", "t", "s", pages=1)
        assert len(jobs) == 2


class TestNaiveIsoIsUtc:
    """A naive timestamp has no offset, and .astimezone() would resolve it against the
    MACHINE's local zone -- so the same payload parsed to different instants on the IST dev
    box and the UTC prod box (5h30 apart; a date-only value landed on the previous day)."""

    def test_naive_datetime_is_utc(self):
        from datetime import datetime, timezone
        from src.sources.ats import _epoch_or_iso
        assert _epoch_or_iso("2026-07-20T10:00:00") == datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)

    def test_date_only_is_utc_midnight(self):
        from datetime import datetime, timezone
        from src.sources.ats import _epoch_or_iso
        assert _epoch_or_iso("2026-07-20") == datetime(2026, 7, 20, 0, 0, tzinfo=timezone.utc)

    def test_naive_matches_explicit_z(self):
        from src.sources.ats import _epoch_or_iso
        assert _epoch_or_iso("2026-07-20T10:00:00") == _epoch_or_iso("2026-07-20T10:00:00Z")

    def test_explicit_offset_is_honoured(self):
        from datetime import datetime, timezone
        from src.sources.ats import _epoch_or_iso
        assert _epoch_or_iso("2026-07-20T10:00:00+05:30") == datetime(2026, 7, 20, 4, 30, tzinfo=timezone.utc)

    def test_epoch_paths_unaffected(self):
        from datetime import datetime, timezone
        from src.sources.ats import _epoch_or_iso
        assert _epoch_or_iso(1_750_000_000_000) == _epoch_or_iso(1_750_000_000)
        assert _epoch_or_iso(None) is None and _epoch_or_iso("nonsense") is None
