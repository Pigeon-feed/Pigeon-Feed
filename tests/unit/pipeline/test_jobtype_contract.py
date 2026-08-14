"""The FEED half of the feed<->bot job-type contract (M1).

`job_types` (a canonical LIST) is written here and read by the BOT's job-type gate
(common/jobtype_utils.py). The raw corpus spells the same type 41 ways -- "Full-time" vs
"fulltime" vs "Permanent" vs "Full Time Salaried Employee - FT" -- and some values are not
employment types at all ("Mid-Senior Level" is seniority, "Hybrid" is a work mode). The gate
can only compare like with like, so the feed emits the canonical vocabulary below and the bot
must read exactly that vocabulary.

The 41 rows below are the DISTINCT job_type values measured in the production corpus
(counts/sources in IMPLEMENTATION-PLAN.md §12.2). Any new spelling an adapter produces should
be added here (and to the bot's mirror) rather than guessed at in one repo alone.

This is the half that says "the feed only ever emits the agreed vocabulary — sorted in
CANONICAL_JOB_TYPE_ORDER, 'unknown' only when nothing maps". The other half lives in the bot
repo as tests/unit/test_jobtype_contract.py. Both must be updated together; the table is
duplicated on purpose, so a one-sided change fails a test instead of silently mis-gating jobs.
"""
import pytest

from src.pipeline.normalize import (CANONICAL_JOB_TYPE_ORDER, canonical_job_types,
                                    _classify_jobtype_part)


# The agreed vocabulary. Keep in step with bot/common/jobtype_utils.py.
CANONICAL_JOB_TYPES = set(CANONICAL_JOB_TYPE_ORDER)

# Every distinct employment-type value seen in the production corpus -> its canonical set.
# Expected lists are sorted in CANONICAL_JOB_TYPE_ORDER regardless of the source's spelling
# order ("parttime, fulltime" and "Full-time or Part-time" both end up ["full_time", "part_time"]).
PROD_JOB_TYPES = {
    "Full-time": ["full_time"],
    "Internship": ["internship"],
    "fulltime": ["full_time"],
    "Full time": ["full_time"],
    "Contract": ["contract"],
    "Full-Time": ["full_time"],
    "FullTime": ["full_time"],
    "Part-time": ["part_time"],
    "Permanent": ["full_time"],
    "Full Time": ["full_time"],
    "Fulltime": ["full_time"],
    "Employee": ["full_time"],
    "fulltime, internship": ["full_time", "internship"],
    "Full Time Employee": ["full_time"],
    "Full-time Employment": ["full_time"],
    "Mid-Senior Level": ["unknown"],          # seniority, not a type
    "parttime, fulltime": ["full_time", "part_time"],
    "internship": ["internship"],
    "Intern": ["internship"],
    "On-roll": ["full_time"],
    "EE Full-Time": ["full_time"],
    "Fixed term": ["contract"],
    "Full Time Salaried Employee - FT": ["full_time"],
    "Part-Time": ["part_time"],
    "Full-Time | Remote": ["full_time"],      # work-mode half discarded, type kept
    "F - Full Time": ["full_time"],
    "Apprentice": ["apprenticeship"],
    "Full Time Reg | F": ["full_time"],
    "parttime": ["part_time"],
    "Employee: Full Time": ["full_time"],
    "Hybrid": ["unknown"],                    # work mode, not a type
    "Contingent Worker": ["contract"],
    "Contract Full time": ["full_time", "contract"],
    "Mid Level": ["unknown"],                 # seniority, not a type
    "Independent Contractor - C2C": ["contract"],
    "Full-time or Part-time": ["full_time", "part_time"],
    "Regular Full-Time": ["full_time"],
    "Employee India": ["full_time"],
    "Elevate by TISS (Graduate Recruitment)": ["unknown"],
    "volunteer, internship": ["internship"],  # unclassifiable half dropped, intern kept
    "parttime, fulltime, internship": ["full_time", "internship", "part_time"],
    "Other": ["unknown"],
}

# A lot of these arrive with an intern-y title; the canonical result must be the same whichever
# way the type was spelled. Titles are only consulted when the raw value maps to nothing.
TITLE_INTERN_SAMPLES = [
    ("Software Engineer Intern", "Full-time"),
    ("Data Science Internship", ""),
    ("ML Interns", "Contract"),
    ("Frontend Internships", "Permanent"),
]


class TestFeedOnlyEmitsTheAgreedVocabulary:
    @pytest.mark.parametrize("raw,expected", sorted(PROD_JOB_TYPES.items()))
    def test_prod_spellings_map_to_the_agreed_canonical_set(self, raw, expected):
        assert canonical_job_types(raw, "") == expected

    @pytest.mark.parametrize("raw,expected", sorted(PROD_JOB_TYPES.items()))
    def test_every_token_is_from_the_vocabulary(self, raw, expected):
        out = canonical_job_types(raw, "")
        assert set(out) <= (CANONICAL_JOB_TYPES | {"unknown"}), f"{raw!r} emitted {out!r}"

    def test_unknown_only_when_nothing_maps(self):
        for raw, expected in PROD_JOB_TYPES.items():
            out = canonical_job_types(raw, "")
            if "unknown" in out:
                assert expected == ["unknown"], f"{raw!r} must only be 'unknown', got {out!r}"

    def test_output_is_sorted_in_canonical_order(self):
        rank = {t: i for i, t in enumerate(CANONICAL_JOB_TYPE_ORDER)}
        for raw in PROD_JOB_TYPES:
            out = canonical_job_types(raw, "")
            assert all(rank[a] <= rank[b] for a, b in zip(out, out[1:])), f"{raw!r} -> {out!r}"

    @pytest.mark.parametrize("title,raw", TITLE_INTERN_SAMPLES)
    def test_intern_title_wins_over_the_raw_value(self, title, raw):
        out = canonical_job_types(raw, title)
        assert out == ["internship"], f"{title!r}/{raw!r} -> {out!r}"


class TestTokenClassifierSanity:
    """The classifier is the shared rule core; pin the tricky tokens directly so a rewrite of
    the regexes is caught against the cases that actually bite."""

    @pytest.mark.parametrize("token,expected", [
        ("intern", ["internship"]),
        ("interns", ["internship"]),
        ("internship", ["internship"]),
        ("internships", ["internship"]),
        ("apprentice", ["apprenticeship"]),
        ("apprenticeship", ["apprenticeship"]),
        ("apprenticeships", ["apprenticeship"]),
        ("part time", ["part_time"]),
        ("part-time", ["part_time"]),
        ("pt", ["part_time"]),
        ("contractor", ["contract"]),
        ("c2c", ["contract"]),
        ("contingent", ["contract"]),
        ("fixed term", ["contract"]),
        ("permanent", ["full_time"]),
        ("employee", ["full_time"]),
        ("on-roll", ["full_time"]),
        ("reg", ["full_time"]),
        ("ft", ["full_time"]),
        ("senior", []),
        ("hybrid", []),
        ("volunteer", []),
        ("", []),
    ])
    def test_single_tokens(self, token, expected):
        assert _classify_jobtype_part(token) == expected

    def test_intern_never_matches_internal_or_international(self):
        assert _classify_jobtype_part("internal") == []
        assert _classify_jobtype_part("international") == []