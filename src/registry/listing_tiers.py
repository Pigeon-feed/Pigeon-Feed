"""Pace policy for listing targets (aggregator pages / queries). No I/O, no DB, no clock.

The board registry next door tiers by *hiring signal* — how much India-relevant work a
company board produces. A listing target is different: it is a slice of someone else's
index, and the only question is how often a NEW job appears in that slice.

Five queues, most to least frequent:

    hot 1h · fast 2h · medium 4h · slow 8h · floor 24h

`floor` is a hard product requirement, not a tuning knob: every page gets fetched at least
once a day, whatever its history. It is also the safety net under the seen-cache — if that
cache ever wrongly reports "already seen", a daily sweep still re-checks everything.

--------------------------------------------------------------------------------------
Why targets carry their OWN floor
--------------------------------------------------------------------------------------
The obvious signal is "new rows per visit", and for an UNORDERED listing it is actively
wrong: new jobs land on a random page, so visiting more often mechanically lowers new-rows-
per-visit, which demotes the page, which is the opposite of what freshness wants. The
control loop fights itself.

So ordering is a property of the SOURCE, and it decides how low a target may sink:

  * Unordered (Unstop, Internshala /jobs/, Cutshort skill pages) — a new posting can appear
    on any page, so every page must be swept at the freshness target. These are seeded with
    `floor_tier="fast"` and never decay below 2h. That is simply what an unsorted index
    costs; no clever policy avoids it.
  * Recency-ordered (Internshala /internships/) — new postings arrive on page 1 and push
    older ones down. Page 1 earns `hot` on its own merits and the deep pages genuinely have
    nothing to offer, so they are allowed to decay all the way to the 24h floor.

--------------------------------------------------------------------------------------
The controller
--------------------------------------------------------------------------------------
Step-wise with hysteresis, rather than a computed rate: produced anything -> one step
faster, produced nothing -> one step slower, clamped to the target's own floor. A page that
produces intermittently oscillates around its true cadence instead of flapping between the
extremes, and a single quiet visit cannot crash a good page to the floor.
"""
import hashlib

from src.config import Config

_HOUR = 3600
_DAY = 86400
_MAX_BACKOFF = 3 * _DAY

# most frequent -> least frequent. Index order IS the demotion path.
TIERS = ("hot", "fast", "medium", "slow", "floor")

_DEFAULT_HOURS = {"hot": 1.0, "fast": 2.0, "medium": 4.0, "slow": 8.0, "floor": 24.0}


def _f(name, default):
    return float(getattr(Config, name, default))


def _i(name, default):
    return int(getattr(Config, name, default))


def _stable_hash(s):
    """Salt-free, cross-process-stable hash (Python's built-in hash() is randomized)."""
    return int(hashlib.md5((s or "").encode("utf-8")).hexdigest()[:8], 16)


def tier_interval_seconds(tier):
    """Seconds between visits for a pace queue. Each is individually overridable."""
    tier = tier if tier in _DEFAULT_HOURS else "floor"
    hours = _f(f"LISTING_TIER_{tier.upper()}_H", _DEFAULT_HOURS[tier])
    return max(60, int(hours * _HOUR))


def jitter(target_id, base_seconds):
    """base_seconds with a deterministic ±10% wobble keyed on the target id.

    Without this, every page seeded in the same batch comes due in the same second forever,
    which reproduces exactly the burst this design exists to remove.
    """
    frac = ((_stable_hash(target_id) % 2001) - 1000) / 10000.0   # -0.10 .. +0.10
    return max(1, int(base_seconds * (1 + frac)))


def spread_offset(target_id, window_seconds):
    """A deterministic offset in [0, window) — spreads a bulk seed across a window so a cold
    start does not fire every target at once."""
    window = int(window_seconds)
    if window <= 0:
        return 0
    return _stable_hash(target_id) % window


def _clamp(tier, floor_tier):
    """Never slower than the target's own floor (and never slower than `floor`)."""
    floor_tier = floor_tier if floor_tier in TIERS else "floor"
    i = TIERS.index(tier if tier in TIERS else "floor")
    return TIERS[min(i, TIERS.index(floor_tier))]


def next_tier(current, floor_tier, new_rows):
    """One step faster when the target produced something, one step slower when it did not."""
    cur = current if current in TIERS else "fast"
    i = TIERS.index(cur)
    i = max(0, i - 1) if int(new_rows or 0) > 0 else min(len(TIERS) - 1, i + 1)
    return _clamp(TIERS[i], floor_tier)


def apply_result(target, *, ok, rows_seen, new_rows, exhausted, now):
    """Current target row (dict) + one fetch outcome -> the polling columns to UPDATE.

    Pure: no DB, no clock, no network. `exhausted` means the fetch proved this page is past
    the end of its listing (zero cards), which is different from "returned nothing new" —
    the first deactivates the target, the second only slows it down.
    """
    tid = target.get("id", "")
    floor_tier = target.get("floor_tier") or "floor"

    if not ok:
        failures = int(target.get("consecutive_failures") or 0) + 1
        # A listing page is not a company board: a page that 404s or times out repeatedly is
        # far more likely to be a transient block than a permanent removal, so back off hard
        # but keep it active. Only `exhausted` (a clean, empty answer) retires a target.
        backoff = min(tier_interval_seconds("floor") * (2 ** min(failures, 6)), _MAX_BACKOFF)
        return {"consecutive_failures": failures, "is_active": 1,
                "last_checked_at": now, "last_status": "error",
                "next_poll_at": now + jitter(tid, backoff)}

    if exhausted:
        # Past the end of the listing. Deactivate rather than delete: if the listing grows
        # again, the page BEFORE this one comes back full and re-activates it, so the queue
        # tracks the real depth in both directions without anyone hardcoding it.
        return {"consecutive_failures": 0, "is_active": 0,
                "last_checked_at": now, "last_status": "exhausted",
                "rows_seen": 0, "new_rows": 0,
                "next_poll_at": now + jitter(tid, tier_interval_seconds("floor"))}

    tier = next_tier(target.get("poll_tier"), floor_tier, new_rows)
    return {"consecutive_failures": 0, "is_active": 1,
            "last_checked_at": now,
            "last_status": "ok" if new_rows else "no_new",
            "poll_tier": tier,
            "rows_seen": int(rows_seen or 0),
            "new_rows": int(new_rows or 0),
            "total_new": int(target.get("total_new") or 0) + int(new_rows or 0),
            "visits": int(target.get("visits") or 0) + 1,
            "next_poll_at": now + jitter(tid, tier_interval_seconds(tier))}


def seed_next_poll_at(target_id, now, window_seconds=None):
    """First poll for a freshly seeded target, spread across a window so a cold start
    trickles instead of stampeding."""
    window = window_seconds if window_seconds is not None else _i("LISTING_SEED_WINDOW_S", 1800)
    return now + spread_offset(target_id, window)
