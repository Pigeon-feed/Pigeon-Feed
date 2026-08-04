"""The FEED half of the feed<->bot experience contract.

`experience_required` is written here and parsed by the BOT, which turns it back into a
(min_years, max_years) range and scores it against the user's own band. The two live in separate
repos with nothing between them but this string, and that gap is where the tier's whole point
went missing: the feed emitted "Entry-level" (hyphen) while the bot's fresher keywords listed
"entry level" (space), so the string matched nothing, fell through to the bot's "any experience"
fallback of (0, 100), and every internship scored a PERFECT experience match for an eight-year
engineer. "0+ years" -- Internshala's "0 year(s)" chip -- failed identically.

So there are two halves to pin, and this is the half that says "the feed only ever emits strings
from the agreed vocabulary". The other half lives in the bot repo as
tests/unit/test_experience_contract.py and says "the bot parses every one of them correctly".
Both must be updated together; the shared list is duplicated on purpose, so that a one-sided
change fails a test instead of silently mis-targeting jobs.
"""
import pytest

from src.pipeline.normalize import (CANONICAL_EXPERIENCE_RE, normalize_experience,
                                    experience_band)


# The agreed vocabulary. Keep in step with STANDARDIZED_EXPERIENCE / ENTRY_LEVEL_KEYWORDS
# in the bot repo (telegram_service/constants.py).
CANONICAL_SAMPLES = ["Entry-level", "Senior-level", "0-1 years", "1-3 years", "3-5 years",
                     "1+ years", "5+ years", "10+ years"]

# Every way the live sources say "this role is for a fresher". Unstop tags internships and
# carries a "Fresher" eligibility filter; Internshala renders "No experience required" on 29 of
# the 50 cards of a typical jobs page and "0 year(s)" elsewhere; Cutshort sends expRange.min = 0.
FRESHER_PHRASINGS = [
    "Entry-level", "Fresher", "Freshers", "fresher", "Intern", "Internship", "Interns",
    "Graduate", "Trainee", "New Grad", "Campus", "Entry Level", "entry-level",
    "No experience required", "No experience", "no prior experience", "No work experience",
    "0 year(s)", "0 years", "0+ years", "0 yrs", "0-0 years",
]


class TestFresherInputsSurviveAsFresher:
    """The one that actually bit. Anything meaning "fresher" must come out as the ONE string the
    bot recognises as the fresher band -- not as free text, and never as an open-ended "0+"."""

    @pytest.mark.parametrize("raw", FRESHER_PHRASINGS)
    def test_normalizes_to_entry_level(self, raw):
        assert normalize_experience(raw, "") == "Entry-level"

    @pytest.mark.parametrize("raw", FRESHER_PHRASINGS)
    def test_bands_as_entry(self, raw):
        assert experience_band(normalize_experience(raw, "")) == "entry"

    def test_zero_plus_years_is_never_emitted(self):
        """"0+ years" reads as "zero or MORE" -- the bot parses it to (0, 100), i.e. "any
        experience", which scores 1.00 for every user including the most senior band."""
        for raw in ("0 year(s)", "0 years", "0+ years", "0 yrs"):
            assert normalize_experience(raw, "") != "0+ years"


class TestEmittedVocabulary:
    @pytest.mark.parametrize("s", CANONICAL_SAMPLES)
    def test_samples_are_canonical(self, s):
        assert CANONICAL_EXPERIENCE_RE.match(s), f"{s!r} is not in the agreed vocabulary"

    @pytest.mark.parametrize("raw,title", [
        ("2-4 yrs", ""), ("2 to 4 years", ""), ("5+ years", ""), ("3 years", ""),
        ("1 year(s)", ""), ("min 2 years", ""), ("4-2 years", ""),
        ("", "Senior Backend Engineer"), ("", "Data Science Intern"),
        ("Not disclosed", "Software Engineer Trainee"), ("null", "Lead Architect"),
    ])
    def test_structured_inputs_emit_canonical_strings(self, raw, title):
        out = normalize_experience(raw, title)
        assert out is None or CANONICAL_EXPERIENCE_RE.match(out), \
            f"{raw!r}/{title!r} produced {out!r}, which the bot cannot parse"

    def test_unparseable_free_text_is_still_allowed_through(self):
        """Deliberately NOT canonical: an unrecognised string is kept for display rather than
        thrown away. The bot reads it as "any experience", which is the honest reading of text
        we could not interpret -- unlike a fresher phrase, which has a right answer."""
        assert normalize_experience("Depends on the candidate", "") == "Depends on the candidate"

    def test_missing_everything_stays_none(self):
        """None means "unknown", which the bot scores as neutral. That is the correct answer for
        absent data and must not be confused with the fresher band."""
        assert normalize_experience("", "Software Engineer") is None


class TestSeniorEndStillGates:
    """The senior half always worked; pin it so a fix to the entry half can't break it."""

    def test_senior_is_canonical(self):
        assert normalize_experience("Senior", "") == "Senior-level"
        assert normalize_experience("", "Principal Engineer") == "Senior-level"

    def test_entry_and_senior_are_different_strings(self):
        assert normalize_experience("Fresher", "") != normalize_experience("Senior", "")
