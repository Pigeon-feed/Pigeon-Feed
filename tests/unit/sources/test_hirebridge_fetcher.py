"""HireBridge (`hb`) in src.sources.ats: the listing API fetcher.

The answer shape is copied from live companies (2026-10-03: Kibo Commerce, Veracode, Bronco
Energy, Menard). What a single company can never show, and is pinned here:

  1. the answer is JSON encoded twice, and with some Accept headers it is wrapped in XML;
  2. the country code is written `us` or `US`, and an India place can be only a code
     (`IND- MH- Pune`) with no city;
  3. an unknown company id and a company with no opening give the same answer;
  4. a broken read is never an empty board.

No network is touched.
"""
import json
from datetime import datetime, timezone
from xml.sax.saxutils import escape

import pytest

from src.sources import ats

CID = "7648"


def _row(jid="609236", title="DevOps Engineer", country="IN", name="IND- MH- Pune", city="",
         state="", public="4/2/2026", remote=False, url=True, extra=None, **fields):
    row = {"companyid": CID, "companyname": "Kibo Commerce", "joblistid": jid,
           "jobtitle": title, "joblocname": name, "jobloccity": city, "jobloccountry": country,
           "jobtypename": "Full Time", "jobindeedremotetypename": "",
           "description": "<p>Run the CI platform. 5+ years of experience with Kubernetes.</p>",
           "skills": "<p>WHAT YOU'LL NEED: Terraform</p>",
           "url": (f"https://recruit.hirebridge.com/v3/careercenter/v2/details.aspx"
                   f"?jid={jid}&cid={CID}&locvalue=1076&bid=1") if url else None,
           "modifydate": "9/16/2026", "createdate": "3/31/2026", "publicdate": public,
           "location": {"name": name, "city": city, "state": state, "statename": "",
                        "country": country, "countryname": "", "isremote": remote},
           "additionalLocations": extra}
    row.update(fields)
    return row


def _double(rows):
    """The plain answer: a JSON string whose text is the JSON list."""
    return json.dumps(json.dumps(rows))


def _wrapped(rows):
    """The answer to a browser Accept header: the same string inside an XML element."""
    return ('<string xmlns="http://schemas.microsoft.com/2003/10/Serialization/">'
            + escape(json.dumps(rows)) + "</string>")


@pytest.fixture
def api(monkeypatch):
    calls = []

    def make(answer):
        def _get_text_typed(url, *, headers=None, timeout=20):
            calls.append(url)
            return answer if isinstance(answer, tuple) else (answer, "changed", None, None)
        monkeypatch.setattr(ats, "_get_text_typed", _get_text_typed)
        return calls
    return make


class TestRequest:
    def test_the_whole_board_is_one_request_to_the_listing_api(self, api):
        calls = api(_double([_row()]))
        ats.fetch_hirebridge(CID)
        assert calls == ["https://hbapi.hirebridge.com/careercenter/v2/GetJobListings"
                         "?cid=7648&language=en&startrow=1&endrow=5000"]

    @pytest.mark.parametrize("slug", ["", "kibo", "76 48", "7648/x"])
    def test_a_board_id_that_is_not_a_number_is_a_catalog_error(self, api, slug):
        calls = api(_double([_row()]))
        result = ats.fetch_hirebridge(slug)
        assert result.outcome == "failed" and result.failure_kind == "configuration"
        assert calls == []

    @pytest.mark.parametrize("encode", [_double, _wrapped, json.dumps])
    def test_every_encoding_of_the_answer_is_read(self, api, encode):
        api(encode([_row(), _row(jid="611463", title="Incident Manager")]))
        result = ats.fetch_hirebridge(CID)
        assert [job["id"] for job in result.jobs] == ["609236", "611463"]
        assert result.company == "Kibo Commerce"


class TestRow:
    def test_an_api_row_becomes_a_complete_row(self, api):
        api(_double([_row()]))
        job = ats.fetch_hirebridge(CID).jobs[0]
        assert job["id"] == "609236" and job["title"] == "DevOps Engineer"
        assert job["location"] == "IND- MH- Pune"
        assert job["structured_places"] == [{"name": "IND- MH- Pune", "country": "IN"}]
        assert job["url"].startswith("https://recruit.hirebridge.com/v3/careercenter/v2/"
                                     "details.aspx?jid=609236&cid=7648")
        assert job["job_type"] == "Full Time" and job["work_mode"] is None
        assert "Run the CI platform" in job["role_evidence_raw"]
        assert "Terraform" in job["role_evidence_raw"]           # the skills part too
        assert job["role_evidence_source"] == "hirebridge_description"
        assert "_detail_spec" not in job

    def test_the_date_is_publicdate_month_first(self, api):
        """`createdate` is the requisition, `modifydate` moves with every edit."""
        api(_double([_row(public="8/17/2026")]))
        job = ats.fetch_hirebridge(CID).jobs[0]
        assert job["published"] == datetime(2026, 8, 17, tzinfo=timezone.utc)
        assert job["source_posted_value"] == "8/17/2026"
        assert job["publication_precision"] == "day"
        assert job["publication_provenance"] == "hirebridge.publicdate"

    @pytest.mark.parametrize("public", ["", None, "2026-08-17", "13/1/2026", "2/30/2026"])
    def test_a_missing_or_broken_date_is_no_date_never_now(self, api, public):
        api(_double([_row(public=public)]))
        job = ats.fetch_hirebridge(CID).jobs[0]
        assert job["published"] is None and job["source_posted_value"] is None

    def test_a_lower_case_country_code_is_upper_cased(self, api):
        """Measured on Veracode: 40 rows say `us` and 2 say `US`."""
        api(_double([_row(country="us", name="Burlington, MA", city="Burlington", state="MA")]))
        place = ats.fetch_hirebridge(CID).jobs[0]["structured_places"][0]
        assert place == {"name": "Burlington, MA", "city": "Burlington", "state": "MA",
                         "country": "US"}

    def test_a_row_without_a_location_object_keeps_its_code_and_country(self, api):
        api(_double([_row(location=None)]))
        job = ats.fetch_hirebridge(CID).jobs[0]
        assert job["structured_places"] == [{"name": "IND- MH- Pune", "country": "IN"}]

    def test_additional_locations_are_places_too(self, api):
        api(_double([_row(country="US", name="US-TX-Austin", extra=[
            {"name": "IND- KA- Bengaluru", "city": "Bengaluru", "country": "IN"}])]))
        places = ats.fetch_hirebridge(CID).jobs[0]["structured_places"]
        assert [place["country"] for place in places] == ["US", "IN"]

    def test_a_remote_location_is_remote_work(self, api):
        api(_double([_row(remote=True)]))
        assert ats.fetch_hirebridge(CID).jobs[0]["work_mode"] == "remote"

    def test_a_row_without_a_url_gets_one_from_its_id(self, api):
        api(_double([_row(url=False)]))
        assert ats.fetch_hirebridge(CID).jobs[0]["url"] == (
            "https://recruit.hirebridge.com/v3/careercenter/v2/details.aspx?jid=609236&cid=7648")

    def test_a_row_without_url_or_id_gets_no_url(self, api):
        api(_double([_row(url=False, jid=None)]))
        assert ats.fetch_hirebridge(CID).jobs[0]["url"] == ""


class TestTheGateReadsTheRow:
    def _verdict(self, api, **row):
        from src.pipeline.location_contract import parse_location
        api(_double([_row(**row)]))
        job = ats.fetch_hirebridge(CID).jobs[0]
        return parse_location(job["location"], structured_places=job["structured_places"],
                              work_mode=job["work_mode"]).india_eligibility

    def test_an_india_code_with_no_city_is_india(self, api):
        assert self._verdict(api) == "eligible"

    def test_a_foreign_code_is_foreign(self, api):
        assert self._verdict(api, country="us", name="US-TX-Austin", city="Austin",
                             state="TX") == "ineligible"

    def test_the_freshness_policy_is_the_48_hour_day_policy(self, api):
        from types import SimpleNamespace
        from src.pipeline.freshness import evaluate
        today = datetime.now(timezone.utc)
        api(_double([_row(public=f"{today.month}/{today.day}/{today.year}")]))
        job = ats.fetch_hirebridge(CID).jobs[0]
        facts = evaluate(SimpleNamespace(source="hirebridge.com", url=job["url"], **{
            key: job[key] for key in ("published", "source_posted_value",
                                      "publication_precision", "publication_provenance")}))
        assert facts.decision == "fresh" and facts.freshness_policy == "ats-calendar-day-48h"


class TestHealthVerdict:
    def test_no_rows_is_an_empty_success(self, api):
        """Also what an unknown company id answers; discovery must prove a row."""
        api('"[]"')
        result = ats.fetch_hirebridge(CID)
        assert result.outcome == "changed" and result.jobs == [] and result.company == ""

    @pytest.mark.parametrize("body", ["<html>Hirebridge ATS Error</html>", '"not a list"',
                                      '{"Message": "An error has occurred."}', ""])
    def test_an_answer_that_is_not_a_row_list_is_a_broken_read(self, api, body):
        api(body)
        result = ats.fetch_hirebridge(CID)
        assert result.outcome == "failed" and result.failure_kind == "schema"

    @pytest.mark.parametrize("failure", ["rate_limited", "absent", "policy", "transient",
                                         "capacity"])
    def test_a_failed_request_keeps_its_cause(self, api, failure):
        api((None, "failed", failure, 66))
        result = ats.fetch_hirebridge(CID)
        assert result.outcome == "failed" and result.failure_kind == failure
        assert result.retry_after_at == 66

    def test_a_board_at_the_row_cap_is_a_visible_partial(self, api, monkeypatch):
        monkeypatch.setattr(ats, "_HIREBRIDGE_MAX_ROWS", 3)
        api(_double([_row(jid=str(i)) for i in range(3)]))
        result = ats.fetch_hirebridge(CID)
        assert len(result.jobs) == 3
        assert result.outcome == "partial" and result.failure_kind == "capacity"


class TestArchive:
    def test_every_row_is_archived_before_any_filter(self, api, archive_spool):
        rows = [_row(jid="1", title="Pune role"),
                _row(jid="2", title="Austin role", country="US", name="US-TX-Austin")]
        api(_double(rows))
        ats.fetch_hirebridge(CID)
        stored = archive_spool.rows()
        assert [row["item"]["jobtitle"] for row in stored] == ["Pune role", "Austin role"]
        assert {row["board"] for row in stored} == {f"hb:{CID}"}
        assert {row["source"] for row in stored} == {"hirebridge.com"}


def test_hirebridge_is_registered_in_every_platform_table():
    from src.pipeline.freshness import POLICIES
    from src.pipeline.quality import is_ats_source
    from src.reporting.source_coverage import adapter_family
    from src.sources.description_capabilities import INLINE, description_capability

    assert ats.FETCHERS["hb"] is ats.fetch_hirebridge
    assert ats.ATS_NAME["hb"] == "hirebridge" and ats.ATS_SOURCE["hb"] == "hirebridge.com"
    assert "hb" not in ats.OFFSET_PAGED                  # pages do not keep one order
    assert POLICIES["hirebridge.com"].precision == "day"
    assert description_capability("hirebridge") == INLINE
    assert is_ats_source("hirebridge.com") is True
    assert adapter_family("hirebridge.com") == "ats"
