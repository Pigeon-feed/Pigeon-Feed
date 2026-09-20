"""Hybrid Priority Scheduler (HPS) for the board registry (no I/O, no DB).

HPS = 1 + velocity + hiring_window + tech_heavy, clamped 1-5.
Four pace queues (not five tiers): fast=3h, medium=6h, slow=12h, floor=24h.
Probation boards ("new") get a one-shot 3h check; HPS determines their real queue
after the first scrape.

Two independent axes:
  1. HPS (dynamic)       -> normal cadence: fast / medium / slow / floor.
  2. Failure state       -> typed retry ladder and health state. Fetch failures never change
     catalog membership; only catalog/admin decisions do.

Deterministic hash-based jitter keeps a 50k bulk insert from all coming due at once.
"""
import hashlib

from src.config import Config
from src.registry.outcomes import (FailureKind, FetchOutcome, bounded_retry_at,
                                   normalize_result)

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
    # 'dormant' = alive but yields no India jobs. hps_to_queue never returns it;
    # apply_result assigns it directly after repeated empty checks.
    # A15: every dormant tenant must be observed while a newly opened job can still be
    # delivered. Twenty hours leaves four hours for retry, ingestion and delivery.
    "dormant": lambda: min(_f("POLL_DORMANT_H", 20), 20.0),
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


def deadline_safe_jitter(board_id, base_seconds):
    """Spread a cohort without ever extending the configured maximum deadline."""
    frac = (_stable_hash(board_id) % 1001) / 10000.0
    return max(1, int(base_seconds * (1 - frac)))


def spread_offset(board_id, window_seconds):
    """A deterministic offset in [0, window) — spreads a bulk insert across a window so
    freshly-seeded boards don't all come due simultaneously (thundering herd)."""
    window = int(window_seconds)
    if window <= 0:
        return 0
    return _stable_hash(board_id) % window


# --- Main result applier ---

def apply_result(board, *, india_count, ok, total=0, now, last_india_seen=None,
                 tech_heavy=False, etag_changed=True, result=None, failure_kind=None,
                 retry_after_at=None):
    """Given the current board row (dict) + a scrape outcome, return the dict of polling
    columns to UPDATE. Pure — no DB, no clock.

    board: the row from get_due_boards (needs id, last_india_seen, poll_tier,
           consecutive_failures, probation_checks, etag).
    india_count: jobs from this scrape that passed the India filter.
    ok: True if the fetch itself succeeded (even with 0 jobs); False on error.
    total: total jobs the board returned this scrape (for last_status ok-vs-empty).
    tech_heavy: True if board meets the tech-heavy heuristic (≥30% tech AND ≥5 tech jobs).
    etag_changed: False when ETag matched (304) — skip re-classification, keep tier,
                  just advance next_poll_at.
    """
    bid = board.get("id", "")
    result = result or normalize_result(
        outcome=(FetchOutcome.NOT_MODIFIED if ok and not etag_changed else None),
        failure_kind=failure_kind, ok=ok, empty=bool(ok and not total),
        retry_after_at=retry_after_at,
    )

    if result.outcome is FetchOutcome.DEFERRED:
        return {"fetch_outcome": result.outcome.value,
                "failure_kind": result.failure_kind.value,
                "last_status": "deferred",
                "next_poll_at": max(now + 60, int(result.retry_after_at or 0))}

    # --- ETag 304: no change detected ---
    if result.outcome is FetchOutcome.NOT_MODIFIED:
        # Preserve the aggregate snapshot. A known zero-India representation may progress
        # probation on each valid 304; a productive snapshot keeps its earned state.
        checks = int(board.get("probation_checks") or 0)
        if not board.get("has_india"):
            checks += 1
            queue = ("dormant" if checks >= _i("POLL_PROBATION_CHECKS", 3)
                     else board.get("poll_tier") or "new")
        else:
            queue = hps_to_queue(_hps_from_board(board, now))
        next_q = queue_interval_seconds(queue)
        return {
            "consecutive_failures": 0, "is_active": 1, "last_checked_at": now,
            "total_count": int(board.get("total_count") or 0),
            "india_count": int(board.get("india_count") or 0),
            "has_india": 1 if board.get("has_india") else 0,
            "last_india_seen": board.get("last_india_seen"),
            "probation_checks": checks, "poll_tier": queue,
            "last_status": "not_modified",
            "fetch_outcome": result.outcome.value, "failure_kind": None,
            "health_state": "closed", "last_success_at": now,
            "recovery_pending": 0,
            "first_observed_at": board.get("first_observed_at") or now,
            "retry_after_at": None,
            "next_poll_at": now + (deadline_safe_jitter(bid, next_q)
                                    if queue == "dormant" else jitter(bid, next_q)),
        }

    # --- Fetch error ---
    if result.outcome in (FetchOutcome.FAILED, FetchOutcome.PARTIAL):
        failures = int(board.get("consecutive_failures") or 0) + 1
        retry_at = bounded_retry_at(
            bid, now=now, failures=failures, failure_kind=result.failure_kind,
            retry_after_at=result.retry_after_at,
        )
        health_state = "retrying"
        if result.failure_kind is FailureKind.CONFIGURATION:
            health_state = "config_quarantined"
            retry_at = 2 ** 31 - 1  # a catalog/configuration change explicitly releases it
        elif result.failure_kind is FailureKind.ABSENT and failures > 1:
            health_state = "absent"
        return {"consecutive_failures": failures, "is_active": 1,
                "next_poll_at": retry_at, "retry_after_at": retry_at,
                "last_checked_at": now,
                "last_status": "partial" if result.outcome is FetchOutcome.PARTIAL else "error",
                "fetch_outcome": result.outcome.value,
                "failure_kind": result.failure_kind.value,
                "health_state": health_state}

    # --- Fetch succeeded (full response, ETag changed or non-cacheable) ---
    updates = {
        "consecutive_failures": 0, "is_active": 1, "last_checked_at": now,
        "total_count": int(total or 0), "india_count": int(india_count or 0),
        "has_india": 1 if india_count > 0 else 0,
        "fetch_outcome": result.outcome.value, "failure_kind": None,
        "health_state": "closed", "last_success_at": now, "retry_after_at": None,
        "recovery_pending": 0,
        "first_observed_at": board.get("first_observed_at") or now,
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
        # has no RECENT India goes 'dormant' (observed within the 20h freshness deadline). Any India job (the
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
    updates["next_poll_at"] = now + (deadline_safe_jitter(bid, next_q)
                                     if updates["poll_tier"] == "dormant"
                                     else jitter(bid, next_q))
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
