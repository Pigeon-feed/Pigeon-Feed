"""Pure backoff-polling logic for the board registry (no I/O, no DB).

Two independent axes (see spec §6/§14):
  1. India-recency tier  -> normal cadence: new / active / cooling / cold / inactive,
     keyed off how long ago the board last yielded an India job. Self-correcting:
     any scrape that finds an India job snaps the board back to `active`.
  2. Failure backoff     -> on a fetch ERROR (timeout/4xx/5xx), exponential backoff;
     after POLL_MAX_BOARD_FAILURES in a row the board is deactivated (dead/renamed).

Deterministic hash-based jitter (not `random`) keeps a 50k bulk insert from all coming
due at once, while staying exactly reproducible in tests.
"""
import hashlib

from src.config import Config

_DAY = 86400
_MAX_BACKOFF = 14 * _DAY


def _f(name, default):
    return float(getattr(Config, name, default))


def _i(name, default):
    return int(getattr(Config, name, default))


def _stable_hash(s):
    """Salt-free, cross-process-stable hash (Python's built-in hash() is randomized)."""
    return int(hashlib.md5((s or "").encode("utf-8")).hexdigest()[:8], 16)


def compute_tier(last_india_seen, now):
    """India-recency tier from `last_india_seen` (epoch secs, or None/0 = never)."""
    if not last_india_seen:
        return "new"
    age_days = (now - last_india_seen) / _DAY
    if age_days <= _i("POLL_COOLING_DAYS", 14):
        return "active"
    if age_days <= _i("POLL_COLD_DAYS", 45):
        return "cooling"
    if age_days <= _i("POLL_INACTIVE_DAYS", 90):
        return "cold"
    return "inactive"


def tier_interval_seconds(tier):
    """Base poll interval (seconds) for a tier."""
    hours = {
        "new": _f("POLL_NEW_H", 2), "active": _f("POLL_ACTIVE_H", 3),
        "cooling": _f("POLL_COOLING_H", 24), "cold": _f("POLL_COLD_H", 72),
        "inactive": _f("POLL_INACTIVE_H", 336),
    }.get(tier, _f("POLL_ACTIVE_H", 3))
    return int(hours * 3600)


def jitter(board_id, base_seconds):
    """base_seconds with a deterministic ±10% wobble keyed on the board id."""
    frac = ((_stable_hash(board_id) % 2001) - 1000) / 10000.0   # -0.10 .. +0.10
    return max(1, int(base_seconds * (1 + frac)))


def spread_offset(board_id, window_seconds):
    """A deterministic offset in [0, window) — spreads a bulk insert across a window so
    freshly-seeded boards don't all come due simultaneously (thundering herd)."""
    window = int(window_seconds)
    if window <= 0:
        return 0
    return _stable_hash(board_id) % window


def apply_result(board, *, india_count, ok, total=0, now):
    """Given the current board row (dict) + a scrape outcome, return the dict of polling
    columns to UPDATE. Pure — no DB, no clock. Handles both the recency and failure axes.

    board: the row from get_due_boards (needs id, last_india_seen, poll_tier,
           consecutive_failures, probation_checks).
    india_count: jobs from this scrape that passed the India filter.
    ok: True if the fetch itself succeeded (even with 0 jobs); False on error.
    total: total jobs the board returned this scrape (for last_status ok-vs-empty).
    """
    bid = board.get("id", "")

    if not ok:
        failures = int(board.get("consecutive_failures") or 0) + 1
        is_active = 0 if failures >= _i("POLL_MAX_BOARD_FAILURES", 8) else 1
        tier = board.get("poll_tier") or compute_tier(board.get("last_india_seen"), now)
        backoff = min(tier_interval_seconds(tier) * (2 ** failures), _MAX_BACKOFF)
        return {"consecutive_failures": failures, "is_active": is_active, "poll_tier": tier,
                "next_poll_at": now + jitter(bid, backoff),
                "last_checked_at": now, "last_status": "error"}

    updates = {
        "consecutive_failures": 0, "is_active": 1, "last_checked_at": now,
        "total_count": int(total or 0), "india_count": int(india_count or 0),
        "has_india": 1 if india_count > 0 else 0,
    }
    if india_count > 0:
        # self-correcting: any India job snaps back to active + resets probation.
        updates.update({"last_india_seen": now, "poll_tier": "active",
                        "probation_checks": 0, "last_status": "ok"})
    else:
        updates["last_status"] = "empty" if not total else "ok"
        if not board.get("last_india_seen"):
            # never yielded India -> count down probation, then demote to inactive.
            checks = int(board.get("probation_checks") or 0) + 1
            updates["probation_checks"] = checks
            updates["poll_tier"] = ("inactive" if checks >= _i("POLL_PROBATION_CHECKS", 3)
                                    else "new")
        else:
            # had India before -> let the recency tier decay naturally.
            updates["poll_tier"] = compute_tier(board.get("last_india_seen"), now)

    updates["next_poll_at"] = now + jitter(bid, tier_interval_seconds(updates["poll_tier"]))
    return updates
