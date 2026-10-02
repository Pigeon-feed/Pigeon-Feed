"""tools/oracle_discover.py — the filters that decide what reaches the catalog.

A discovery tool's bugs are expensive in a way a fetcher's are not: a phantom board is written
once and then burns a poll slot forever, and a board seeded with the wrong `has_india` sits on
the wrong queue. So the things pinned here are what gets REJECTED, how `has_india` is decided,
and the exact catalog document — not the happy path.

No network is touched.
"""
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "tools"))

import oracle_discover as od  # noqa: E402

HOST = "jpmc.fa.oraclecloud.com"


class TestNonProdFilter:
    """Oracle's own dev/test pods answer the jobs API perfectly and serve TEST data — one
    `-dev13-` host advertised 6,221 postings. Nothing downstream can tell them from a real
    employer, so the hostname is the only place to catch them."""

    @pytest.mark.parametrize("host", [
        "efpv-dev10.fa.ocs.oraclecloud.com",
        "egpa-dev7.fa.ocs.oraclecloud.com",
        "fa-efds-dev16-saasfaprod1.fa.ocs.oraclecloud.com",
        "fa-ejis-dev13-saasfaprod1.fa.ocs.oraclecloud.com",
        "acme-test.fa.us2.oraclecloud.com",
        "acme-uat2.fa.us2.oraclecloud.com",
        "acme.stage.fa.us2.oraclecloud.com",
        "demo-iaaaaa.fa.ocs.oraclecloud.com",
    ])
    def test_non_production_pods_are_rejected(self, host):
        assert od._NONPROD.search(host), f"{host} should be filtered as non-production"

    @pytest.mark.parametrize("host", [
        "eeho.fa.us2.oraclecloud.com",
        "jpmc.fa.oraclecloud.com",
        "fa-ewjt-saasfaprod1.fa.ocs.oraclecloud.com",
        "alleghenycollege-ibwwjb.fa.ocs.oraclecloud.com",
        "cargolux-iajigs.fa.ocs.oraclecloud.com",
        "bankbtn-hcis-iaadnf.fa.ocs.oraclecloud.com",
    ])
    def test_real_tenants_are_not_rejected(self, host):
        assert not od._NONPROD.search(host), f"{host} is a real tenant"

    def test_company_names_containing_a_keyword_survive(self):
        """Substring matching would eat these. The pattern requires a `.` or `-` boundary."""
        for host in ("devoteam-iaaaaa.fa.ocs.oraclecloud.com",
                     "trendyol-ibbbbb.fa.ocs.oraclecloud.com",
                     "testalonia-iaaccc.fa.ocs.oraclecloud.com"):
            assert not od._NONPROD.search(host), host


class TestHostShape:
    def test_accepts_the_three_known_families(self):
        for h in ("eeho.fa.us2.oraclecloud.com",
                  "jpmc.fa.oraclecloud.com",
                  "fa-ewjt-saasfaprod1.fa.ocs.oraclecloud.com"):
            assert od._HOST_RE.match(h)

    def test_rejects_other_domains(self):
        assert not od._HOST_RE.match("careers.example.com")
        assert not od._HOST_RE.match("oraclecloud.com.evil.test")


def _site(number, status="ORA_ACTIVE", name="Acme Careers", sequence=None):
    return {"SiteNumber": number, "StatusCode": status, "SiteName": name,
            "SequenceNumber": sequence}


def _rows(n, country="IN"):
    return [{"Id": str(i), "PrimaryLocation": "somewhere", "PrimaryLocationCountry": country,
             "secondaryLocations": []} for i in range(n)]


@pytest.fixture
def api(monkeypatch):
    """Answer the sites API, the unscoped listing and the India-scoped listing."""
    def make(*, sites=None, listing=(42, 1), india=(7, 7), india_country="IN"):
        def _get_json(url, timeout=20, retries=0, etag=None):
            if callable(sites) and "recruitingCESites" in url:
                return sites()
            if "recruitingCESites" in url:
                return None if sites is None else {"items": sites}
            answer = india if "location=India" in url else listing
            if answer is None:
                return None
            total, n = answer
            country = india_country if "location=India" in url else "US"
            return {"items": [{"TotalJobsCount": total, "requisitionList": _rows(n, country)}]}
        monkeypatch.setattr("src.sources.ats._get_json", _get_json)
    return make


class TestActiveSite:
    def test_only_an_active_site_counts(self, api):
        """Measured on Oracle's own tenant: 6 sites, 1 active. The retired ones still answer
        the jobs API, so only the status code separates them."""
        api(sites=[_site("CX_1", "ORA_INACTIVE", "Oracle Modern FOR REFERENCE ONLY"),
                   _site("CX_45001", name="Oracle")])
        assert od.active_site(HOST) == ("CX_45001", "Oracle")

    def test_the_choice_between_several_active_sites_is_stable(self, api):
        api(sites=[_site("CX_2001", name="Alumni Career Site", sequence="3"),
                   _site("CX_1002", name="Chase- Candidate Experience page", sequence="2"),
                   _site("CX_1001", name="JPMC Candidate Experience page", sequence="1")])
        assert od.active_site(HOST)[0] == "CX_1001"

    def test_no_active_site_is_none(self, api):
        api(sites=[_site("CX_1", "ORA_INACTIVE")])
        assert od.active_site(HOST) is None

    def test_an_unreadable_sites_api_raises(self, api):
        api(sites=None)
        with pytest.raises(RuntimeError):
            od.active_site(HOST)


class TestCompanyName:
    @pytest.mark.parametrize("site_name,expected", [
        ("JPMC Candidate Experience page", "JPMC"),
        ("EXL Talent Acquisition Team", "EXL"),
        ("Chase- Candidate Experience page", "Chase"),
        ("Marriott International Careers", "Marriott International"),
        ("Oracle", "Oracle"),
        ("Careers at Acme", "Careers at Acme"),     # nothing left to keep: use it whole
        ("", "jpmc"),                               # no site name: the host's first label
    ])
    def test_the_site_name_is_cleaned_and_never_left_empty(self, site_name, expected):
        assert od.company_name(site_name, HOST) == expected


class TestVerdicts:
    """`check_host` must fail CLOSED. Every path that cannot prove a board returns something
    other than 'board'."""

    def test_no_active_site_is_not_a_board(self, api):
        api(sites=[_site("CX_1", "ORA_INACTIVE")])
        assert od.check_host(HOST)[0] == "no_site"

    def test_an_unreadable_sites_api_is_not_a_board(self, api):
        api(sites=None)
        assert od.check_host(HOST)[0] == "unreadable"

    def test_a_raising_site_lookup_is_not_a_board(self, api):
        def boom():
            raise RuntimeError("network")
        api(sites=boom)
        assert od.check_host(HOST)[0] == "unreadable"

    def test_an_unreadable_jobs_api_is_not_a_board(self, api):
        api(sites=[_site("CX_1")], listing=None)
        assert od.check_host(HOST)[0] == "unreadable"

    def test_zero_postings_is_rejected(self, api):
        """The same deliberate trade-off as the SmartRecruiters and Workable predicates: a real
        board with no open roles today is rejected, because we cannot prove it is one."""
        api(sites=[_site("CX_1")], listing=(0, 0))
        assert od.check_host(HOST)[0] == "empty"

    def test_a_live_board_is_accepted(self, api):
        api(sites=[_site("CX_1001", name="JPMC Candidate Experience page")],
            listing=(7372, 25), india=(324, 25))
        assert od.check_host(HOST) == ("board", "CX_1001", 7372, 324, "JPMC")


class TestIndiaIsMeasured:
    """The registry seeds `has_india=1` on the `new` tier and everything else on the dormant
    cadence, so a blanket True would put a catalog full of US universities and school
    districts on the fast queue."""

    def test_an_ignored_scope_is_not_read_as_india(self, api):
        """A tenant that does not know the name answers with its whole board. Those rows are
        not in India, so the total must not be recorded as an India count."""
        api(sites=[_site("CX_1")], listing=(500, 25), india=(500, 25), india_country="US")
        assert od.check_host(HOST)[3] == 0

    def test_no_india_rows_means_zero(self, api):
        api(sites=[_site("CX_1")], listing=(500, 25), india=(0, 0))
        assert od.check_host(HOST)[3] == 0

    def test_a_failing_india_probe_seeds_dormant_not_fast(self, api):
        api(sites=[_site("CX_1")], listing=(500, 25), india=None)
        verdict, _site_number, total, india, _name = od.check_host(HOST)
        assert verdict == "board" and total == 500
        assert india == 0, "unknown India must never be recorded as India"


class TestCatalogDocument:
    def test_a_board_is_written_in_the_ats_catalog_shape(self):
        now = datetime(2026, 10, 2, tzinfo=timezone.utc)
        query, update = od.catalog_updates([(HOST, "CX_1001", 7372, 324, "JPMC")], now)[0]
        assert query == {"_id": f"oc:{HOST}"}
        assert update["$set"] == {
            "ats": "oc", "slug": HOST,
            "board_url": f"https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_1001",
            "total_count": 7372, "india_count": 324, "has_india": True,
            "source": "oracle_discover", "updated_at": now}
        assert update["$setOnInsert"] == {
            "company_name": "JPMC", "is_active": True, "added_at": now}

    def test_upsert_bumps_the_catalog_version_the_reconcile_reads(self, mock_db):
        db = mock_db.db
        result = od.upsert(db, [(HOST, "CX_1001", 7372, 324, "JPMC"),
                                ("exl.fa.ocs.oraclecloud.com", "CX_2", 2652, 0, "EXL")])
        assert result["total"] == 2
        assert db["ats_boards"].find_one({"_id": f"oc:{HOST}"})["has_india"] is True
        assert db["ats_boards"].find_one(
            {"_id": "oc:exl.fa.ocs.oraclecloud.com"})["has_india"] is False
        assert db["registry_meta"].find_one({"_id": "ats_boards_version"})["version"] > 0

    def test_a_hand_corrected_name_survives_a_second_run(self, mock_db):
        db = mock_db.db
        od.upsert(db, [(HOST, "CX_1001", 7372, 324, "JPMC")])
        db["ats_boards"].update_one({"_id": f"oc:{HOST}"},
                                    {"$set": {"company_name": "JPMorgan Chase"}})
        od.upsert(db, [(HOST, "CX_1001", 7400, 330, "JPMC")])
        doc = db["ats_boards"].find_one({"_id": f"oc:{HOST}"})
        assert doc["company_name"] == "JPMorgan Chase" and doc["india_count"] == 330
