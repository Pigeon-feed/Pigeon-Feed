"""What a FAILED poll costs, by KIND of failure. Shared by both schedulers. No I/O, no clock.

Both queues in this package -- the board registry (`tiering.py`) and the listing queue
(`listing_tiers.py`) -- used to answer that question from a single boolean `ok`. That is the
defect this module exists to remove, and it is worth writing down what it cost.

--------------------------------------------------------------------------------------
The incident
--------------------------------------------------------------------------------------
2026-08-29, Indeed. python-jobspy raised `ReadTimeout: HTTPSConnectionPool(host=
'apis.indeed.com', port=443): Read timed out. (read timeout=10)` -- a ten-second network
blip. Two independent bugs turned it into a two-day outage:

  1. The source called it BROKEN ("our code is wrong") instead of a transport fault, because
     the raised-exception path used a two-token check while the logged-failure path next to it
     read the same failure through proper marker lists. Fixed in src/sources/jobspy.py.
  2. `listing_tiers.apply_result` then parked the target for **48 hours** -- it based the
     backoff on the FLOOR tier (24h) and doubled it, so the very first failure of a target on a
     1-hour cadence cost two days, and the module's own promise that "every page gets fetched at
     least once a day, whatever its history" was broken by its own failure path.

Measured in production: Indeed decayed from ~100 rows/hour to 1-11 as each target came due,
failed and was parked; sat there for ~34 hours; and snapped back at exactly T+48h -- on our
timer, not Indeed's. Indeed itself had recovered long before. Nothing in the logs said "we are
the reason this is still down", because from the queue's point of view everything was working.

--------------------------------------------------------------------------------------
The vocabulary
--------------------------------------------------------------------------------------
Four outcomes, because there are exactly four different things to DO about a poll:

    OK          it answered. Rows or a healthy empty -- the tier controller takes it.
    BLOCKED     the board refused us (429/403/406/captcha). The IP or the pattern was
                declined. Clears on its own, or with a new IP; retrying soon is fine and
                site-level cooldown handles the rest.
    TRANSPORT   we never reached the board -- timeout, dead proxy, DNS, TLS. Says NOTHING
                about the target. The blip is usually over before the next tick.
    BROKEN      our config, or the site's shape changed under us. Will NOT fix itself, and
                it alerts a human. This is the only outcome that deserves a long sleep.

--------------------------------------------------------------------------------------
The policy
--------------------------------------------------------------------------------------
BLOCKED and TRANSPORT back off from the target's OWN cadence, doubling, and are clamped to the
daily floor -- so a blip costs one cycle, something persistently unreachable converges to once
a day after ~6 failures, and the daily-sweep guarantee holds by construction rather than by
hoping no target ever fails.

BROKEN starts AT the floor and may exceed it, which is the one case where "we are not going to
learn anything by asking again soon" is true.

A caller that has not been taught the vocabulary and passes a bare `ok=False` is treated as
TRANSPORT. That direction is deliberate: mistaking a real shape change for a blip costs a few
wasted requests a day, while mistaking a blip for a shape change is what took Indeed down.
"""

OK = "ok"
BLOCKED = "blocked"
TRANSPORT = "transport"
BROKEN = "broken"

OUTCOMES = (OK, BLOCKED, TRANSPORT, BROKEN)

# Source-layer verdicts (src/sources/jobspy.py) -> pacing outcomes. The source layer classifies
# because only it can see the exception and the board's own log line; the registry paces. This
# map is the seam between them, and it lives here so a new source has one obvious place to join.
VERDICT_OUTCOME = {
    "ok": OK,
    "empty": OK,            # a real, healthy "nothing new" is not a failure
    "blocked": BLOCKED,
    "proxy_error": TRANSPORT,
    "broken": BROKEN,
    # The outcomes map to themselves, so a caller that already speaks this vocabulary can pass
    # its own value through the same function instead of branching on which one it holds.
    TRANSPORT: TRANSPORT,
}


def outcome_for_verdict(verdict, default=TRANSPORT):
    """Map a source verdict onto a pacing outcome. Unknown verdicts pace as TRANSPORT."""
    return VERDICT_OUTCOME.get(verdict, default)


def normalize(outcome, ok=None):
    """Accept either the vocabulary or a legacy `ok` boolean -> an outcome.

    Callers still migrating pass `ok`; both queues keep working while they do.
    """
    if outcome in OUTCOMES:
        return outcome
    if ok:
        return OK
    return TRANSPORT


def failure_backoff(outcome, failures, *, base_seconds, floor_seconds, max_seconds):
    """Seconds to wait before retrying a target that just FAILED.

    base_seconds:  the target's own cadence -- what it would have waited if it had succeeded.
    floor_seconds: the slowest normal cadence (the daily sweep).
    max_seconds:   the hard ceiling, only reachable by BROKEN.

    `failures` is the consecutive-failure count INCLUDING this one, so the first failure costs
    exactly one normal cycle rather than double it.
    """
    failures = max(1, int(failures or 1))
    # Cap the exponent before it is used: 2 ** 400 is a 120-digit int that min() would still
    # happily compare, but building it is pointless work on a box with 1 GB of RAM.
    steps = 2 ** min(failures - 1, 12)
    if outcome == BROKEN:
        return int(min(floor_seconds * steps, max_seconds))
    return int(min(base_seconds * steps, floor_seconds))
