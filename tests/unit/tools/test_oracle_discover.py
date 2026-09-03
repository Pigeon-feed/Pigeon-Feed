"""tools/oracle_discover.py — the filters that decide what reaches the catalog.

A discovery tool's bugs are expensive in a way a fetcher's are not: a phantom board is written
once and then burns a poll slot forever, and a board seeded with the wrong `has_india` sits on
the wrong queue indefinitely. So the two things pinned here are what gets REJECTED and how
`has_india` is decided — not the happy path.

No network is touched.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "tools"))

import oracle_discover as od  # noqa: E402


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
        """The filter must not eat real pods. `iaadnf`, `ibwwjb` and friends contain no
        substring that should trip it, and a company legitimately named e.g. Trendyol or
        Devon must survive — the pattern is delimiter-anchored for exactly that reason."""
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


class TestVerdicts:
    """`check_host` must fail CLOSED. Every path that cannot prove a board returns something
    other than 'board'."""

    def _patch(self, monkeypatch, *, site=None, probe=None, loc=None, india=None):
        from src.sources import oracle
        monkeypatch.setattr(oracle, "active_site",
                            lambda h, **k: site() if callable(site) else site)
        calls = {"probe": 0}

        def _probe(host, s, location_id=None):
            calls["probe"] += 1
            if location_id is not None:
                return (True, india)
            if callable(probe):
                return probe()
            return probe

        monkeypatch.setattr(oracle, "probe", _probe)
        monkeypatch.setattr(oracle, "resolve_location_id", lambda h, s, n="India", **k: loc)
        return calls

    def test_no_active_site_is_not_a_board(self, monkeypatch):
        self._patch(monkeypatch, site=None)
        assert od.check_host("h")[0] == "no_site"

    def test_unreadable_jobs_api_is_not_a_board(self, monkeypatch):
        self._patch(monkeypatch, site="CX_1", probe=(False, None))
        assert od.check_host("h")[0] == "unreadable"

    def test_a_raising_site_lookup_is_not_a_board(self, monkeypatch):
        def boom():
            raise RuntimeError("network")
        self._patch(monkeypatch, site=boom)
        assert od.check_host("h")[0] == "unreadable"

    def test_zero_postings_is_rejected(self, monkeypatch):
        """The same deliberate trade-off as the SmartRecruiters and Workable predicates: a real
        board with no open roles today is rejected, because we cannot prove it is one."""
        self._patch(monkeypatch, site="CX_1", probe=(True, 0))
        assert od.check_host("h")[0] == "empty"

    def test_a_live_board_is_accepted(self, monkeypatch):
        self._patch(monkeypatch, site="CX_1", probe=(True, 42), loc="300", india=7)
        verdict, site, total, india = od.check_host("h")
        assert (verdict, site, total, india) == ("board", "CX_1", 42, 7)


class TestIndiaIsMeasured:
    """The registry seeds `has_india=1` onto the aggressive `new` tier and everything else
    straight onto the 7-day dormant cadence, so a blanket True would put a catalog full of US
    universities and school districts on the fast queue forever."""

    def test_no_india_facet_means_zero_not_assumed(self, monkeypatch):
        from src.sources import oracle
        monkeypatch.setattr(oracle, "active_site", lambda h, **k: "CX_1")
        monkeypatch.setattr(oracle, "probe", lambda h, s, location_id=None: (True, 500))
        monkeypatch.setattr(oracle, "resolve_location_id", lambda *a, **k: None)
        assert od.check_host("h")[3] == 0

    def test_a_failing_india_probe_seeds_dormant_not_fast(self, monkeypatch):
        from src.sources import oracle
        monkeypatch.setattr(oracle, "active_site", lambda h, **k: "CX_1")
        monkeypatch.setattr(oracle, "probe", lambda h, s, location_id=None: (True, 500))

        def boom(*a, **k):
            raise RuntimeError("facet lookup failed")

        monkeypatch.setattr(oracle, "resolve_location_id", boom)
        verdict, _site, total, india = od.check_host("h")
        assert verdict == "board" and total == 500
        assert india == 0, "unknown India must never be recorded as India"
