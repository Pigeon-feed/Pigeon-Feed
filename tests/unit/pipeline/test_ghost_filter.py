"""Ghost/scam filter operations: parse_relative_date, hard_reject, ghost_tier.

Imported from src.services.ghost_filter for now; moves to src.jobs.pipeline in Stage D.
"""
from datetime import datetime, timezone, timedelta

from src.services.ghost_filter import parse_relative_date, hard_reject, ghost_tier

NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)


class TestParseRelativeDate:
    def test_today(self):
        assert parse_relative_date("Posted today", NOW) == NOW

    def test_just_now(self):
        assert parse_relative_date("just now", NOW) == NOW

    def test_yesterday(self):
        assert parse_relative_date("Yesterday", NOW) == NOW - timedelta(days=1)

    def test_days_ago(self):
        assert parse_relative_date("Posted 3 Days Ago", NOW) == NOW - timedelta(days=3)

    def test_weeks_ago(self):
        assert parse_relative_date("2 weeks ago", NOW) == NOW - timedelta(days=14)

    def test_months_ago(self):
        assert parse_relative_date("1 month ago", NOW) == NOW - timedelta(days=30)

    def test_hours_ago(self):
        assert parse_relative_date("5 hours ago", NOW) == NOW - timedelta(hours=5)

    def test_plus_days(self):
        assert parse_relative_date("30+ days ago", NOW) == NOW - timedelta(days=30)

    def test_empty_returns_none(self):
        assert parse_relative_date("", NOW) is None

    def test_garbage_returns_none(self):
        # Never guesses now() for unparseable input (would break the freshness gate)
        assert parse_relative_date("sometime recently", NOW) is None


class TestHardReject:
    def test_registration_fee(self):
        assert hard_reject("Pay registration fee of Rs 500 to apply")

    def test_security_deposit(self):
        assert hard_reject("Refundable security deposit required")

    def test_whatsapp_only(self):
        assert hard_reject("WhatsApp your resume to this number to apply")

    def test_pay_to_get_job(self):
        assert hard_reject("Pay Rs 2000 for onboarding")

    def test_clean_job_not_rejected(self):
        assert not hard_reject("Senior Software Engineer at Google")


class TestGhostTier:
    def test_fresh_clean_job_is_likely_real(self):
        tier, score, reasons = ghost_tier("Software Engineer", NOW, NOW)
        assert tier == "likely_real"
        assert score == 0

    def test_data_entry_is_category_risk(self):
        tier, score, reasons = ghost_tier("Data Entry Operator", NOW, NOW)
        assert "category-risk" in reasons
        assert tier == "caution"

    def test_evergreen_flagged(self):
        _, _, reasons = ghost_tier("Always hiring backend developers", NOW, NOW)
        assert "evergreen" in reasons

    def test_old_posting_adds_age_score(self):
        _, score, reasons = ghost_tier("Software Engineer", NOW - timedelta(days=100), NOW)
        assert "age>90d" in reasons
        assert score == 3

    def test_category_risk_plus_old_is_ghost(self):
        tier, score, _ = ghost_tier("Data Entry", NOW - timedelta(days=100), NOW)
        assert score >= 4
        assert tier == "likely_ghost"

    def test_staffing_poster_flagged(self):
        _, _, reasons = ghost_tier("Software Engineer", NOW, NOW, is_staffing=True)
        assert "staffing-poster" in reasons

    def test_fresher_title_with_senior_requirement(self):
        _, _, reasons = ghost_tier("Intern", NOW, NOW, description="8+ years experience required")
        assert "fresher-title-senior-reqs" in reasons
