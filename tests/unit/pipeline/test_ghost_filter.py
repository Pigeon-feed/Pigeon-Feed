"""Scam + date helpers in src.pipeline.ghost: parse_relative_date, hard_reject.

(The ghost_tier heuristics were removed as unreliable — framework §9.5. Scams are the only
hard drop; repost/age-laundering is the gap-aware seen_jobs ledger.)
"""
from datetime import datetime, timezone, timedelta

from src.pipeline.ghost import parse_relative_date, hard_reject, dedup_key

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

    def test_hours_ago_lands_in_the_MIDDLE_of_the_hour_the_board_named(self):
        """A board floors a relative hour: "5 hours ago" is shown from 5h00m to 5h59m, so the
        true age is somewhere in that hour. Measured on LinkedIn over 2,458 rows scraped while
        under an hour old, the displayed minute runs the full 0-59 range before flipping to
        "1 hour ago" -- a board that rounded would never show a value above 29.

        Landing on the bare hour therefore called every such job up to 59 minutes NEWER than it
        was, always in the same direction. The midpoint removes that bias."""
        assert parse_relative_date("5 hours ago", NOW) == NOW - timedelta(hours=5, minutes=30)

    def test_plus_days(self):
        assert parse_relative_date("30+ days ago", NOW) == NOW - timedelta(days=30)

    def test_empty_returns_none(self):
        assert parse_relative_date("", NOW) is None

    def test_garbage_returns_none(self):
        # Never guesses now() for unparseable input (would break the freshness gate)
        assert parse_relative_date("sometime recently", NOW) is None

    # --- singular hour: used to fall into the "a few hours" bucket and get aged 3h ---
    def test_an_hour_ago_is_one_hour(self):
        assert parse_relative_date("an hour ago", NOW) == NOW - timedelta(hours=1, minutes=30)

    def test_about_an_hour_ago_is_one_hour(self):
        assert parse_relative_date("about an hour ago", NOW) == NOW - timedelta(hours=1,
                                                                               minutes=30)

    def test_a_few_hours_still_three(self):
        assert parse_relative_date("a few hours ago", NOW) == NOW - timedelta(hours=3)

    def test_bare_hours_ago_still_three(self):
        # no digit to read -> the deliberate 3h "recent" guess stays
        assert parse_relative_date("hours ago", NOW) == NOW - timedelta(hours=3)

    # --- TOTAL BY CONTRACT: an absurd count must never raise. It used to throw
    # OverflowError out of timedelta, and because adapters/workday.py calls this inside a
    # ThreadPoolExecutor whose list(ex.map(...)) re-raises, ONE such string discarded every
    # board's jobs and skipped record_board_results() for the whole run.
    def test_absurd_days_returns_none_not_overflow(self):
        assert parse_relative_date("Posted 999999999 Days Ago", NOW) is None

    def test_absurd_years_returns_none_not_overflow(self):
        assert parse_relative_date("Posted 99999999999999 Years Ago", NOW) is None

    def test_absurd_months_returns_none_not_overflow(self):
        assert parse_relative_date("Posted 3000000 Months Ago", NOW) is None

    def test_never_raises_on_hostile_input(self):
        for bad in ["", "   ", None, "\x00\x01", "a" * 5000, "🙂", 12345,
                    "9" * 400 + " days ago", "0 days ago", "Posted -5 Days Ago"]:
            parse_relative_date(bad, NOW)   # must not raise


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


class TestMinutesArePreserved:
    """Every "X minutes ago" used to collapse to exactly now, discarding up to 59 minutes."""

    def test_45_minutes(self):
        assert parse_relative_date("45 minutes ago", NOW) == NOW - timedelta(minutes=45)

    def test_1_minute(self):
        assert parse_relative_date("1 minute ago", NOW) == NOW - timedelta(minutes=1)

    def test_abbreviated_min(self):
        assert parse_relative_date("30 mins ago", NOW) == NOW - timedelta(minutes=30)

    def test_bare_minutes_still_means_now(self):
        assert parse_relative_date("a few minutes ago", NOW) == NOW
        assert parse_relative_date("minutes ago", NOW) == NOW

    def test_absurd_minutes_do_not_raise(self):
        assert parse_relative_date("99999999999999 minutes ago", NOW) is None

    def test_hours_and_days_unaffected(self):
        assert parse_relative_date("5 hours ago", NOW) == NOW - timedelta(hours=5, minutes=30)
        assert parse_relative_date("an hour ago", NOW) == NOW - timedelta(hours=1, minutes=30)
        # DAYS are deliberately NOT shifted: half a day can move the value onto the previous
        # calendar date, and a day-precision row is rendered to the user AS a date.
        assert parse_relative_date("Posted 3 Days Ago", NOW) == NOW - timedelta(days=3)


class TestDedupKeyDoesNotEatRealWords:
    """_CITY_RE is applied to the TITLE only. Two-letter state codes (in/ap/up/hr/ts/...)
    are ordinary English words there, and stripping them FALSE-MERGED distinct roles --
    the second posting then gets dropped as a repost, i.e. silent recall loss."""

    def test_up_is_not_stripped(self):
        assert dedup_key("Manager, Supply Chain UP", "acme") != dedup_key("Manager, Supply Chain", "acme")

    def test_scale_up_is_not_scale(self):
        assert dedup_key("Scale Up Engineer", "acme") != dedup_key("Scale Engineer", "acme")

    def test_in_is_not_stripped(self):
        assert dedup_key("Engineer In Test", "acme") != dedup_key("Engineer Test", "acme")

    def test_hr_is_not_stripped(self):
        assert dedup_key("HR Systems Analyst", "acme") != dedup_key("Systems Analyst", "acme")

    def test_ap_is_not_stripped(self):
        assert dedup_key("AP Clerk Analyst", "acme") != dedup_key("Clerk Analyst", "acme")

    # ...while real city names must STILL collapse (location is a separate key component)
    def test_city_name_still_collapses(self):
        assert dedup_key("Backend Engineer Bangalore", "acme") == dedup_key("Backend Engineer", "acme")

    def test_india_still_collapses(self):
        assert dedup_key("Backend Engineer India", "acme") == dedup_key("Backend Engineer", "acme")

    def test_remote_still_collapses(self):
        assert dedup_key("Backend Engineer (Remote)", "acme") == dedup_key("Backend Engineer", "acme")

    def test_the_reqid_still_collapses(self):
        assert dedup_key("Backend Engineer REQ-1234", "acme") == dedup_key("Backend Engineer", "acme")

    def test_seniority_is_left_alone(self):
        """CHANGED 2026-08-14. This used to assert that "Senior Backend Engineer" and
        "Backend Engineer" were one key -- which also made Senior and JUNIOR one key, so the
        junior posting was dropped as a repost and never delivered.

        Seniority is now simply not touched. Different titles are different jobs, full stop:
        "Senior" and "Sr" are two keys and the user receives both. That is the intended
        behaviour, not a regression -- an extra delivery is a far smaller harm than a posting
        nobody ever sees."""
        assert dedup_key("Senior Backend Engineer", "acme") != dedup_key("Backend Engineer", "acme")
        assert dedup_key("Senior Backend Engineer", "acme") != dedup_key("Sr Backend Engineer", "acme")
        assert dedup_key("Senior Backend Engineer", "acme") != dedup_key("Junior Backend Engineer", "acme")

    def test_location_is_not_part_of_the_key(self):
        """See test_dedup.py: it split one posting far more often than it separated two."""
        assert dedup_key("Engineer", "acme", "bangalore") == dedup_key("Engineer", "acme", "hyderabad")
