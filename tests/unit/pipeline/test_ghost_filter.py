"""Scam + date helpers in src.pipeline.ghost: parse_relative_date, hard_reject.

(The ghost_tier heuristics were removed as unreliable — framework §9.5. Scams are the only
hard drop; repost/age-laundering is the gap-aware seen_jobs ledger.)
"""
from datetime import datetime, timezone, timedelta

from src.pipeline.ghost import parse_relative_date, hard_reject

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
