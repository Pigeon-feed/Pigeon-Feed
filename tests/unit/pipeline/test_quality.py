"""quality_tier: a source-trust label (verified_ats | likely_real). No ghost, no reposts."""
import pytest

from src.pipeline.quality import is_ats_source, quality_tier, DELIVERABLE_TIERS


class TestIsAtsSource:
    @pytest.mark.parametrize("source", [
        "greenhouse.io", "boards.greenhouse.io", "lever.co", "ashbyhq.com",
        "workable.com", "smartrecruiters.com", "keka.com", "zohorecruit.com",
        "greythr.com", "breezy.hr", "myworkdayjobs.com", "oracle.com", "zappyhire.com",
        "oraclecloud.com", "icims.com", "taleo.net", "trakstar.com", "hirebridge.com",
    ])
    def test_ats_domains(self, source):
        assert is_ats_source(source) is True

    @pytest.mark.parametrize("source", [
        "indeed.com", "naukri.com", "linkedin.com", "glassdoor.com", "google.com",
        "unstop.com", "internshala.com", "wellfound",
    ])
    def test_aggregators_are_not_ats(self, source):
        assert is_ats_source(source) is False

    def test_empty_source(self):
        assert is_ats_source("") is False
        assert is_ats_source(None) is False


class TestQualityTier:
    def test_ats_is_verified(self):
        assert quality_tier("greenhouse.io") == "verified_ats"

    def test_aggregator_is_likely_real(self):
        assert quality_tier("indeed.com") == "likely_real"

    def test_native_is_likely_real(self):
        assert quality_tier("naukri.com") == "likely_real"

    def test_empty_is_likely_real(self):
        assert quality_tier("") == "likely_real"
        assert quality_tier(None) == "likely_real"


def test_deliverable_tiers():
    assert set(DELIVERABLE_TIERS) == {"verified_ats", "likely_real"}
