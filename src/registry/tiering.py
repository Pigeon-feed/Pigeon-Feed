"""Hybrid Priority Scheduler (HPS) for the board registry (no I/O, no DB).

HPS = 1 + velocity + hiring_window + tech_heavy, clamped 1-5.
Four pace queues (not five tiers): fast=3h, medium=6h, slow=12h, floor=24h.
Probation boards ("new") get a one-shot 3h check; HPS determines their real queue
after the first scrape.

Two independent axes:
  1. HPS (dynamic)       -> normal cadence: fast / medium / slow / floor.
  2. Failure backoff     -> exponential backoff on fetch errors; deactivate after
     POLL_MAX_BOARD_FAILURES consecutive failures.

Deterministic hash-based jitter keeps a 50k bulk insert from all coming due at once.
"""
import hashlib

from src.config import Config
from src.registry import pacing

_DAY = 86400
_MAX_BACKOFF = 14 * _DAY


def _f(name, default):
    return float(getattr(Config, name, default))


def _i(name, default):
    return int(getattr(Config, name, default))


def _stable_hash(s):
    """Salt-free, cross-process-stable hash (Python's built-in hash() is randomized)."""
    return int(hashlib.md5((s or "").encode("utf-8")).hexdigest()[:8], 16)


# --- HPS signal helpers (called by adapters) ---

def compute_job_velocity(india_tech_count):
    """0 = empty / zero jobs, 1 = some, 2 = 10+."""
    if india_tech_count >= 10:
        return 2
    if india_tech_count >= 1:
        return 1
    return 0


def compute_hiring_window(last_india_seen, now):
    """+2 if the board yielded an India job within the last 7 days."""
    if last_india_seen and (now - last_india_seen) <= 7 * _DAY:
        return 2
    return 0


def compute_hps(india_tech_count, last_india_seen, now, *, tech_heavy=False):
    """Hiring Priority Score: 1 + velocity + hiring_window + tech_heavy, clamped 1-5."""
    velocity = compute_job_velocity(india_tech_count)
    window = compute_hiring_window(last_india_seen, now)
    th = 1 if tech_heavy else 0
    return max(1, min(5, 1 + velocity + window + th))


# --- Queue mapping ---

_HPS_TO_QUEUE = {
    5: "fast", 4: "fast",
    3: "medium",
    2: "slow",
    1: "floor",
}

# "new" = probation board; maps to floor (24h) but bootstrap seeds it with a 3h spread.
# The adapter sets next_poll_at to now+3h for new boards via the spread offset.
_QUEUE_INTERVALS = {
    "fast": lambda: _f("POLL_FAST_H", 3),
    "medium": lambda: _f("POLL_MEDIUM_H", 6),
    "slow": lambda: _f("POLL_SLOW_H", 12),
    "floor": lambda: _f("POLL_FLOOR_H", 24),
    "new": lambda: _f("POLL_NEW_H", 3),
    # 'dormant' = alive but yields no India jobs -> re-check rarely (default 7d) so tens of
    # thousands of dead-for-India boards don't consume the daily poll budget. hps_to_queue
    # never returns it; apply_result assigns it directly after repeated empty checks.
    "dormant": lambda: _f("POLL_DORMANT_H", 168),
}


def hps_to_queue(hps):
    return _HPS_TO_QUEUE.get(max(1, min(5, hps)), "floor")


def queue_interval_seconds(queue):
    """Base poll interval (seconds) for a pace queue."""
    fn = _QUEUE_INTERVALS.get(queue, _QUEUE_INTERVALS["floor"])
    return int(fn() * 3600)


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


# --- Main result applier ---

def apply_result(board, *, india_count, ok=None, total=0, now, last_india_seen=None,
                 tech_heavy=False, etag_changed=True, outcome=None):
    """Given the current board row (dict) + a scrape outcome, return the dict of polling
    columns to UPDATE. Pure — no DB, no clock.

    board: the row from get_due_boards (needs id, last_india_seen, poll_tier,
           consecutive_failures, probation_checks, etag).
    india_count: jobs from this scrape that passed the India filter.
    ok: True if the fetch itself succeeded (even with 0 jobs); False on error.
    outcome: the pacing vocabulary (src/registry/pacing.py), when the caller can tell a
             transport blip from a refusal from a real shape change. Preferred over `ok`,
             which paces every failure the same way.
    total: total jobs the board returned this scrape (for last_status ok-vs-empty).
    tech_heavy: True if board meets the tech-heavy heuristic (≥30% tech AND ≥5 tech jobs).
    etag_changed: False when ETag matched (304) — skip re-classification, keep tier,
                  just advance next_poll_at.
    """
    bid = board.get("id", "")
    outcome = pacing.normalize(outcome, ok)
    ok = outcome == pacing.OK

    # --- ETag 304: no change detected ---
    if ok and not etag_changed:
        queue = hps_to_queue(_hps_from_board(board, now))
        next_q = queue_interval_seconds(queue)
        return {
            "consecutive_failures": 0, "is_active": 1, "last_checked_at": now,
            "total_count": int(total or 0), "india_count": 0,
            "has_india": 1 if board.get("has_india") else 0,
            "last_status": "not_modified",
            "next_poll_at": now + jitter(bid, next_q),
        }

    # --- Fetch error ---
    if not ok:
        failures = int(board.get("consecutive_failures") or 0) + 1
        is_active = 0 if failures >= _i("POLL_MAX_BOARD_FAILURES", 8) else 1
        queue = hps_to_queue(_hps_from_board(board, now))
        # Same policy as the listing queue next door, for the same reason: how long a board
        # sleeps has to depend on WHY it failed. A board unreachable for ten seconds is not a
        # board whose API changed shape, and only the second one gains anything from a long
        # sleep. This queue was never as badly mis-scaled as the listing one -- it at least
        # started from the board's own cadence -- but it still punished all three the same.
        backoff = pacing.failure_backoff(
            outcome, failures, base_seconds=queue_interval_seconds(queue),
            floor_seconds=queue_interval_seconds("floor"), max_seconds=_MAX_BACKOFF)
        return {"consecutive_failures": failures, "is_active": is_active,
                "next_poll_at": now + jitter(bid, backoff),
                "last_checked_at": now, "last_status": outcome}

    # --- Fetch succeeded (full response, ETag changed or non-cacheable) ---
    updates = {
        "consecutive_failures": 0, "is_active": 1, "last_checked_at": now,
        "total_count": int(total or 0), "india_count": int(india_count or 0),
        "has_india": 1 if india_count > 0 else 0,
    }

    if india_count > 0:
        # Self-correcting: snap last_india_seen to the newest job's pub date (or now);
        # compute HPS from the OLD last_india_seen (the hiring_window signal reflects
        # prior activity, not this scrape).
        prev_seen = board.get("last_india_seen")
        seen_time = last_india_seen or now
        updates["last_india_seen"] = seen_time
        hps = compute_hps(india_count, prev_seen, now, tech_heavy=tech_heavy)
        queue = hps_to_queue(hps)
        updates["poll_tier"] = queue
        updates["probation_checks"] = 0
        updates["last_status"] = "ok"
    else:
        # No India jobs this scrape. Count consecutive empties; a board that stays empty and
        # has no RECENT India goes 'dormant' (re-checked every POLL_DORMANT_H, default 7d) so
        # dead-for-India boards stop consuming the daily poll budget. Any India job (the
        # branch above) resets probation_checks and re-tiers it into a live queue.
        updates["last_status"] = "empty" if not total else "ok"
        checks = int(board.get("probation_checks") or 0) + 1
        updates["probation_checks"] = checks
        last_seen = board.get("last_india_seen")
        if last_seen and (now - last_seen) <= 7 * _DAY:
            # Yielded India within the hiring window -> keep it warm; HPS decays as it ages.
            updates["poll_tier"] = hps_to_queue(compute_hps(0, last_seen, now, tech_heavy=tech_heavy))
        elif checks >= _i("POLL_PROBATION_CHECKS", 3):
            # Sustained empties (never-India probation exhausted, OR long gone cold) -> dormant.
            updates["poll_tier"] = "dormant"
        elif last_seen:
            # Had India before but not recently -> let HPS decay it (floor-ish); don't re-probe
            # as aggressively as a brand-new board.
            updates["poll_tier"] = hps_to_queue(compute_hps(0, last_seen, now, tech_heavy=tech_heavy))
        else:
            # Never had India, still inside the initial probe window -> keep probing ('new').
            updates["poll_tier"] = "new"

    next_q = queue_interval_seconds(updates["poll_tier"])
    updates["next_poll_at"] = now + jitter(bid, next_q)
    return updates


def _hps_from_board(board, now):
    """Derive a board's current HPS from its stored state (for ETag-304 and error paths).

    tech_heavy is RECOMPUTED from the persisted counts using the same formula the adapters
    apply on a full fetch, instead of the old `poll_tier == "fast"` guess. That guess was
    circular -- the tier is itself derived from the HPS it was feeding -- and it mattered:
    tech_heavy flips the resulting queue in 26 of 36 (india_count, age) state combinations,
    so a genuinely tech-heavy board that had decayed to `medium` lost the bonus on every 304
    and kept decaying. india_count and total_count are already stored, so no schema change
    and no guessing is needed.
    """
    india_count = int(board.get("india_count") or 0)
    total = int(board.get("total_count") or 0)
    last_seen = board.get("last_india_seen")
    th = total >= 5 and india_count >= 5 and (india_count / max(total, 1)) >= 0.30
    return compute_hps(india_count, last_seen, now, tech_heavy=th)


# --- Backward-compat aliases for boards.py imports ---
def compute_tier(_last_india_seen, _now):
    """Deprecated: use compute_hps + hps_to_queue. Kept for bootstrap_from_mongo."""
    return "new"


def tier_interval_seconds(queue):
    """Deprecated: use queue_interval_seconds. Kept for bootstrap_from_mongo."""
    return queue_interval_seconds(queue)
