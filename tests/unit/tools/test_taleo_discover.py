"""tools/taleo_discover.py — what reaches the catalog, and what is rejected.

A phantom board burns a poll slot for ever, and a board seeded with a wrong `has_india` sits on
the wrong queue. So this pins the pair extraction, the verdicts, the one-board-per-zone rule and
the exact catalog document. No network is touched.
"""
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "tools"))

import taleo_discover as td  # noqa: E402


class TestPairs:
    def test_a_captured_url_names_the_zone_and_the_section(self):
        text = "\n".join([
            "https://hyatt.taleo.net/careersection/1/jobsearch.ftl?lang=en",
            "http://worleyparsons.taleo.net:80/careersection/ext/jobdetail.ftl?job=MUM02T3",
            "https://cu.taleo.net/careersection/2/moresearch.ftl",
            "https://HYATT.taleo.net/careersection/1/jobdetail.ftl?job=PUN1",
        ])
        assert td.pairs_in(text) == {"hyatt/1", "worleyparsons/ext", "cu/2"}

    def test_the_api_path_and_assets_are_not_sections(self):
        text = "\n".join([
            "https://hyatt.taleo.net/careersection/rest/jobboard/searchjobs?lang=en",
            "https://hyatt.taleo.net/careersection/theme/231/1/en/theme.css",
            "https://hyatt.taleo.net/careersection/careersection/1/jobsearch.ftl",
        ])
        assert td.pairs_in(text) == set()

    def test_taleo_business_edition_is_a_different_product(self):
        """`chk.tbe.taleo.net` has two labels in front of taleo.net."""
        text = "https://chk.tbe.taleo.net/careersection/1/jobsearch.ftl"
        assert td.pairs_in(text) == set()

    def test_other_hosts_are_ignored(self):
        assert td.pairs_in("https://example.com/careersection/1/jobsearch.ftl") == set()


def _answer(total, rows=1, india=None):
    values = [{"id": "1", "text": "United States", "quantity": "1,418", "level": 1}]
    if india is not None:
        values.append({"id": "2", "text": "India", "quantity": str(india), "level": 1})
        values.append({"id": "3", "text": "Indiana", "quantity": "53", "level": 2})
    return {"requisitionList": [{"jobId": i} for i in range(rows)],
            "pagingData": {"pageSize": 25, "totalCount": total},
            "facetResults": [{"id": "LOCATION", "facetValueResults": values}]}


@pytest.fixture
def section(monkeypatch):
    def make(*, site=("460210089", ""), failure=None, search=None):
        def _taleo_site(slug):
            if site is None:
                return None, failure
            return {"portal": site[0], "company": site[1], "facet": {}}, None

        def _post_json_typed(url, payload, *, headers=None, timeout=20):
            if isinstance(search, tuple):
                return search
            return search, "changed", None, None

        monkeypatch.setattr("src.sources.ats._taleo_site", _taleo_site)
        monkeypatch.setattr("src.sources.ats._post_json_typed", _post_json_typed)
    return make


class TestVerdicts:
    """`check_pair` must fail CLOSED."""

    def test_a_section_with_no_portal_code_is_not_a_board(self, section):
        section(site=None, failure="configuration")
        assert td.check_pair("hyatt/2")[0] == "no_portal"

    def test_an_unreachable_zone_is_not_a_board(self, section):
        section(site=None, failure="transient")
        assert td.check_pair("nozone/1")[0] == "unreadable"

    def test_a_failing_jobs_api_is_not_a_board(self, section):
        section(search=(None, "failed", "transient", None))
        assert td.check_pair("hyatt/1")[0] == "unreadable"

    def test_an_answer_without_the_row_list_is_not_a_board(self, section):
        section(search={"pagingData": {"totalCount": 9}})
        assert td.check_pair("hyatt/1")[0] == "unreadable"

    def test_zero_postings_is_rejected(self, section):
        section(search=_answer(0, rows=0))
        assert td.check_pair("hyatt/1")[0] == "empty"

    def test_a_live_section_is_accepted_with_its_india_count(self, section):
        section(search=_answer(3387, india=409))
        assert td.check_pair("hyatt/1") == ("board", 3387, 409, "Hyatt")

    def test_a_named_section_page_gives_the_company(self, section):
        section(site=("101430233", "University of Colorado"), search=_answer(727))
        assert td.check_pair("cu/2") == ("board", 727, 0, "University of Colorado")


class TestIndiaIsMeasured:
    def test_no_india_value_means_zero(self):
        assert td.india_count(_answer(727)) == 0

    def test_indiana_is_not_india(self):
        data = _answer(473)
        data["facetResults"][0]["facetValueResults"] = [
            {"id": "3", "text": "INDIANA", "quantity": "53", "level": 2}]
        assert td.india_count(data) == 0

    def test_the_count_is_the_zones_own_number(self):
        assert td.india_count(_answer(3387, india="1,409")) == 1409

    def test_an_unreadable_count_is_zero_not_a_guess(self):
        assert td.india_count(_answer(3387, india="many")) == 0


class TestOneBoardPerZone:
    def test_the_public_section_with_the_most_postings_wins(self, tmp_path):
        store = td.Store(str(tmp_path / "taleo.db"))
        store.add_pairs(["hyatt/1", "hyatt/campus", "hyatt/2", "cu/2"])
        store.record("hyatt/1", "board", 3387, 409, "Hyatt")
        store.record("hyatt/campus", "board", 40, 12, "Hyatt")
        store.record("hyatt/2", "no_portal", None, 0, None)
        store.record("cu/2", "board", 727, 0, "University of Colorado")
        assert store.boards() == [("hyatt/1", 3387, 409, "Hyatt"),
                                  ("cu/2", 727, 0, "University of Colorado")]
        assert store.unchecked() == []


class TestCatalogDocument:
    def test_a_board_is_written_in_the_ats_catalog_shape(self):
        now = datetime(2026, 10, 3, tzinfo=timezone.utc)
        query, update = td.catalog_updates([("worleyparsons/ext", 1124, 153, "Worley")], now)[0]
        assert query == {"_id": "tl:worleyparsons/ext"}
        assert update["$set"] == {
            "ats": "tl", "slug": "worleyparsons/ext",
            "board_url": "https://worleyparsons.taleo.net/careersection/ext/jobsearch.ftl",
            "total_count": 1124, "india_count": 153, "has_india": True,
            "source": "taleo_discover", "updated_at": now}
        assert update["$setOnInsert"] == {
            "company_name": "Worley", "is_active": True, "added_at": now}

    def test_upsert_bumps_the_catalog_version_and_keeps_a_corrected_name(self, mock_db):
        db = mock_db.db
        td.upsert(db, [("hyatt/1", 3387, 409, "Hyatt"), ("cu/2", 727, 0, "Cu")])
        assert db["ats_boards"].find_one({"_id": "tl:hyatt/1"})["has_india"] is True
        assert db["ats_boards"].find_one({"_id": "tl:cu/2"})["has_india"] is False
        assert db["registry_meta"].find_one({"_id": "ats_boards_version"})["version"] > 0
        db["ats_boards"].update_one({"_id": "tl:cu/2"},
                                    {"$set": {"company_name": "University of Colorado"}})
        td.upsert(db, [("cu/2", 730, 0, "Cu")])
        doc = db["ats_boards"].find_one({"_id": "tl:cu/2"})
        assert doc["company_name"] == "University of Colorado" and doc["total_count"] == 730
