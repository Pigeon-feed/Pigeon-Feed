"""How precise is a `published_time`, and what does the answer change?

Three sources publish a DATE and we rendered it to users as a wall clock. Measured over 7 days
of production: 62% of Indeed cards read "Posted: 10:30 AM IST" (midnight in New York) and 100%
of Workable and Zoho Recruit cards read "5:30 AM IST" (midnight UTC). Nobody ever published
those times.

The fix is a tier produced at each PARSE SITE and carried with the value. These tests pin the
vocabulary, the per-source assignment, and the one rule that makes it survive a new platform:
silence means `day`, never `exact`.
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.pipeline import precision as P

NOW = datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)


class TestSilenceMeansCoarse:
    def test_an_adapter_that_says_nothing_gets_day(self):
        """THE rule that makes a new platform safe. Assuming a precision we do not have is the
        entire bug -- so the default has to fail toward honesty, not toward a pretty card."""
        assert P.normalize(None) == P.DAY
        assert P.normalize("") == P.DAY
        assert P.normalize("something_invented_later") == P.DAY

    def test_a_declared_tier_is_respected(self):
        for tier in P.TIERS:
            assert P.normalize(tier) == tier


class TestTheWindow:
    def test_only_a_date_widens_the_freshness_gate(self):
        assert P.window_seconds(P.DAY) == 86400
        assert P.window_seconds(P.EXACT) == 0
        assert P.window_seconds(P.HOUR) == 0

    def test_an_unknown_tier_is_given_the_widest_window(self):
        """Consistent with normalize(): unknown is treated as a date."""
        assert P.window_seconds("nonsense") == 86400


class TestReadingTheRawValue:
    """After parsing, "midnight because that is the date" and "midnight because that is the
    time" are the same datetime. The tier has to be read BEFORE that."""

    @pytest.mark.parametrize("raw,tier", [
        ("2026-09-04", P.DAY),                    # Workable's published_on
        ("2026-09-04T10:30:00Z", P.EXACT),
        ("2026-09-04T10:30:00+05:30", P.EXACT),
        (1788584400000, P.EXACT),                 # epoch millis: an instant by construction
        ("1788584400000", P.EXACT),
        (None, P.DAY),
    ])
    def test_raw_dates_are_classified(self, raw, tier):
        assert P.for_raw_date(raw) == tier


class TestRelativeTextIsADateInDisguise:
    """`parse_relative_date` answers "3 days ago" with `now - 3 days`, which carries TODAY's
    time of day. LinkedIn, Workday and Internshala all reach it, so the value looks exact on
    every one of them and is not."""

    @pytest.mark.parametrize("text,tier", [
        ("just now", P.EXACT),
        ("45 minutes ago", P.EXACT),
        ("an hour ago", P.HOUR),
        ("4 hours ago", P.HOUR),
        ("Posted today", P.DAY),
        ("yesterday", P.DAY),
        ("Posted 3 Days Ago", P.DAY),
        ("2 weeks ago", P.DAY),
    ])
    def test_the_unit_decides_the_tier(self, text, tier):
        from src.pipeline.ghost import parse_relative_date_precise
        when, got = parse_relative_date_precise(text, NOW)
        assert when is not None and got == tier

    def test_unparseable_text_yields_no_date_and_no_tier(self):
        from src.pipeline.ghost import parse_relative_date_precise
        assert parse_relative_date_precise("sometime recently", NOW) == (None, None)

    def test_the_old_single_value_helper_still_agrees(self):
        """`parse_relative_date` is called in per-job loops that are not individually guarded;
        its contract must not have moved."""
        from src.pipeline.ghost import parse_relative_date, parse_relative_date_precise
        for t in ("just now", "4 hours ago", "3 days ago", "gibberish"):
            assert parse_relative_date(t, NOW) == parse_relative_date_precise(t, NOW)[0]


class TestIndeedRoundsToMidnightInNewYork:
    """Measured over 380 live jobs (2026-09-05, temp_files/indeed_dates/): testing every whole
    hour offset, midnight at UTC-05 explains 84.7% of `datePublished` and no other offset
    explains more than 1.3%."""

    def _p(self, published, on_indeed=None):
        from src.sources.jobspy import _indeed_precision
        return _indeed_precision(published, on_indeed)

    def test_midnight_us_eastern_is_a_date_not_a_time(self):
        assert self._p(datetime(2026, 9, 4, 5, 0, tzinfo=timezone.utc)) == P.DAY

    def test_a_real_clock_reading_stays_exact(self):
        assert self._p(datetime(2026, 9, 4, 10, 17, 42, tzinfo=timezone.utc)) == P.EXACT

    def test_a_listing_published_at_that_instant_keeps_its_precision(self):
        """37% of a live fetch: `datePublished` and `dateOnIndeed` agree, which proves the
        stamp is a real reading and not the day rounded down."""
        t = datetime(2026, 9, 4, 5, 0, tzinfo=timezone.utc)
        assert self._p(t, t) == P.EXACT

    def test_a_refresh_hours_later_does_not_rescue_a_rounded_stamp(self):
        t = datetime(2026, 9, 4, 5, 0, tzinfo=timezone.utc)
        assert self._p(t, t + timedelta(hours=9)) == P.DAY

    def test_no_capture_at_all_is_a_date(self):
        """Without the raw capture jobspy hands us its own `date_posted`, which it built with
        strftime("%Y-%m-%d")."""
        assert self._p(None, None) == P.DAY


class TestItSurvivesTheTripToMongo:
    def _raw(self, **kw):
        from src.adapters.base import RawJob
        return RawJob(title="SE", url="https://x/1", source="indeed.com", **kw)

    def _schema(self, raw):
        from src.pipeline.pipeline import to_schema
        return to_schema(raw, "software engineering and development", status="processed",
                         expire_at=NOW + timedelta(days=10), now=NOW)

    def test_a_declared_tier_reaches_the_document(self):
        s = self._schema(self._raw(published=NOW, published_precision=P.EXACT))
        assert s.published_precision == P.EXACT

    def test_an_adapter_that_forgot_is_written_as_day_never_exact(self):
        s = self._schema(self._raw(published=NOW))
        assert s.published_precision == P.DAY

    def test_no_date_means_no_tier_to_state(self):
        """`published_time` stays None (guardrail #4 -- never stamp now()), so there is no
        instant for a precision to qualify."""
        s = self._schema(self._raw(published=None))
        assert s.published_time is None and s.published_precision is None

    def test_the_delivery_payload_carries_it(self):
        from src.delivery.bot_client import job_payload
        p = job_payload({"_id": "j", "published_time": NOW, "published_precision": P.DAY})
        assert p["published_precision"] == P.DAY
