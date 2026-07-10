"""Quality gate (Phase 2 L1): source-trust + ghost verdict -> quality_tier."""
import pytest

from src.pipeline.quality import is_ats_source, quality_tier, DELIVERABLE_TIERS


class TestIsAtsSource:
    @pytest.mark.parametrize("source", [
        "greenhouse.io", "boards.greenhouse.io", "lever.co", "ashbyhq.com",
        "workable.com", "smartrecruiters.com", "keka.com", "zohorecruit.com",
        "greythr.com", "breezy.hr", "myworkdayjobs.com", "oracle.com",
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
    def test_ats_clean_is_verified(self):
        tier, reasons = quality_tier("greenhouse.io", "likely_real")
        assert tier == "verified_ats"
        assert "ats-origin" in reasons

    def test_aggregator_clean_is_likely_real(self):
        tier, _ = quality_tier("indeed.com", "likely_real")
        assert tier == "likely_real"

    def test_ghost_stays_ghost(self):
        tier, _ = quality_tier("greenhouse.io", "likely_ghost")
        assert tier == "likely_ghost"  # even an ATS ghost is a ghost

    def test_ats_caution_still_deliverable(self):
        tier, _ = quality_tier("lever.co", "caution")
        assert tier == "likely_real"

    def test_aggregator_caution_is_low_signal(self):
        tier, _ = quality_tier("naukri.com", "caution")
        assert tier == "low_signal"

    def test_age_laundered_ats_demoted(self):
        tier, reasons = quality_tier("greenhouse.io", "likely_real", laundered=True)
        assert tier == "low_signal"
        assert "age-laundered" in reasons

    def test_frequent_repost_demoted(self):
        tier, reasons = quality_tier("ashbyhq.com", "likely_real", repost_count=4)
        assert tier == "low_signal"
        assert "frequent-repost" in reasons

    def test_light_repost_not_demoted(self):
        tier, _ = quality_tier("ashbyhq.com", "likely_real", repost_count=1)
        assert tier == "verified_ats"


def test_deliverable_tiers():
    assert set(DELIVERABLE_TIERS) == {"verified_ats", "likely_real"}
    assert "low_signal" not in DELIVERABLE_TIERS
    assert "likely_ghost" not in DELIVERABLE_TIERS
