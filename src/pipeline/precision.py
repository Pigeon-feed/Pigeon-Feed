"""How precise is a job's `published_time`? One vocabulary, produced where the date is PARSED.

Every source states a posting time. Not one of them states it to the same resolution, and until
now we threw that difference away and rendered all of them as a wall clock. Measured over 7 days
of production:

    indeed.com        62% of cards read "Posted: 10:30 AM IST"
    workable.com     100% of cards read "Posted: 5:30 AM IST"
    zohorecruit.com  100% of cards read "Posted: 5:30 AM IST"

None of those clocks exist. Indeed rounds `datePublished` to midnight US-Eastern (measured: of
380 live jobs, 84.7% land exactly on 00:00 UTC-05, and 334 of them carry zero milliseconds);
Workable and Zoho publish a bare `YYYY-MM-DD`. 10:30 AM IST is midnight in New York and 5:30 AM
IST is midnight UTC. We were inventing a time of day and then computing "12h ago" from it.

**Precision is per ROW, not per source.** `parse_relative_date` turns "3 days ago" into
`now - 3 days`, which carries TODAY's time of day -- so it looks exact and is not, and it is
reached from LinkedIn, Workday and Internshala. Indeed is exact on the 37% of rows where
`datePublished` and `dateOnIndeed` agree and rounded on the rest. So the tier has to be decided
at each parse site, next to the format that produced it, and travel with the value -- the same
shape as `experience` / `experience_source`.

--------------------------------------------------------------------------------------
The tiers
--------------------------------------------------------------------------------------
    EXACT   a real clock reading from the source (Naukri's `createdDate`, an ISO datetime).
    HOUR    relative text with an hour or minute unit: "4 hours ago".
    DAY     a DATE and nothing more: Indeed's midnight-ET stamp, Zoho/Workable's bare date,
            "3 days ago", LinkedIn's `datetime=` attribute fallback.
    None    the source published no date at all. NOT a tier -- there is no time to qualify.
            `published_time` stays None (guardrail #4: never stamp now()); such a row is
            handled separately by the delivery worker, and its card says "Found", not "Posted".

A parse site that does not name a tier is treated as DAY, never EXACT. Assuming precision we do
not have is the bug this module exists to end, so the default has to fail toward honesty.
"""

EXACT = "exact"
HOUR = "hour"
DAY = "day"

TIERS = (EXACT, HOUR, DAY)

_DAY_SECONDS = 86400

# How much benefit of the doubt the delivery gate gives a row: the largest amount by which its
# stated time could OVERSTATE the job's age.
#
# DAY is 24h because rounding to the start of a day can only ever move the stamp BACKWARDS -- a
# job posted 18:00 stamped 00:00 reads 18 hours older than it is. Measured against the live
# gate: this recovers ~22 Indeed jobs a day, plus ~8 a fortnight each on Workable and Zoho.
#
# HOUR is deliberately 0, not 3600. The uncertainty is real but the gate is 24 hours wide, and
# measured over 7 days of production the hour-precision sources lose nothing to it: LinkedIn had
# ZERO rows dropped as stale-on-arrival and Internshala ~4 a fortnight. Widening the gate for
# them would change no outcome, so the blast radius stays on the three date-only platforms.
# If that ever stops being true this is one number.
WINDOW_SECONDS = {EXACT: 0, HOUR: 0, DAY: _DAY_SECONDS}


def normalize(precision):
    """Any inbound value -> a tier. Unknown or missing means DAY, never EXACT."""
    return precision if precision in TIERS else DAY


def window_seconds(precision):
    """Seconds of benefit-of-the-doubt the freshness gate owes a row at this precision."""
    return WINDOW_SECONDS.get(normalize(precision), _DAY_SECONDS)


def for_relative_unit(unit):
    """The tier a `parse_relative_date` match implies, from the UNIT it matched.

    "45 minutes ago" is a real reading; "3 days ago" is a date wearing a timestamp.
    """
    if unit in ("minute", "second"):
        return EXACT
    if unit == "hour":
        return HOUR
    return DAY


def for_raw_date(value):
    """The tier a RAW date value implies, before it is parsed.

    An epoch is an instant by construction, so it is EXACT however round it looks. A string is
    EXACT only if it actually carries a clock; a bare "2026-07-20" is a DAY that merely parses
    to midnight, and telling those two apart AFTER parsing is impossible -- both are just a
    datetime at 00:00.
    """
    if isinstance(value, bool):
        return DAY
    if isinstance(value, (int, float)):
        return EXACT
    s = str(value or "")
    if s.isdigit():
        return EXACT
    return EXACT if (":" in s) else DAY
