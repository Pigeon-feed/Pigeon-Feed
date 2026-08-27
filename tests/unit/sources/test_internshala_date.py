"""Internshala's posted-date phrase. (2026-08-27 audit)

`_IS_DATE_RE` decides whether the card carries a date to hand to `parse_relative_date`. It did
not list **"Just now"**, and that is the phrase on every freshly posted card.

Internshala's internship listing is recency-ordered, so the feed meets a new posting at the top
of page 1 within minutes -- while it still reads "Just now". The row was written with
`published_time = None`; the delivery query filters `published_time: {"$gte": cutoff}` and Mongo
`$gte` skips nulls, so the job was invisible to delivery for its whole life. It never recovered
either: by the time the card reads "1 day ago" its URL is in the seen-cache and is not parsed
again.

Measured in the 10-day corpus: **710 of 808 Internshala rows had no date and 0 were delivered**.
Re-run against three live listing pages after the fix: 150 of 150 cards carry a real date.
"""
import pytest

from src.sources.niche import _IS_DATE_RE, _pub


class TestTheCardDatePhrase:
    @pytest.mark.parametrize("phrase", [
        "Just now", "Just now Be an early applicant",
        "Just now Be an early applicant Part time",
        "Just now Be an early applicant Fresher  Job",
        "just posted", "Today", "Today Be an early applicant", "Yesterday",
        "1 week ago", "6 days ago", "2 days ago", "few hours ago", "an hour ago",
        "45 minutes ago", "a few seconds ago", "3 months ago", "moments ago",
    ])
    def test_recognised_as_a_date(self, phrase):
        assert _IS_DATE_RE.search(phrase), phrase

    @pytest.mark.parametrize("phrase", [
        "Be an early applicant", "Fresher Job", "Part time", "", "Actively hiring",
    ])
    def test_not_a_date(self, phrase):
        assert _IS_DATE_RE.search(phrase) is None, phrase

    @pytest.mark.parametrize("phrase", [
        "Just now", "Today", "Yesterday", "1 week ago", "6 days ago", "45 minutes ago",
        "few hours ago",
    ])
    def test_the_phrase_parses_to_a_real_datetime(self, phrase):
        m = _IS_DATE_RE.search(phrase)
        assert m and _pub(m.group(0)) is not None, phrase

    def test_an_unreadable_phrase_still_yields_none_rather_than_a_guess(self):
        """Guardrail #4: never fake now(). A wide regex here is safe precisely because
        `parse_relative_date` is the authority and returns None on anything it cannot read."""
        assert _pub("sometime last quarter") is None
        assert _pub("") is None
