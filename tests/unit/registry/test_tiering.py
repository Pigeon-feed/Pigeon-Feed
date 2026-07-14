"""Unit tests for the pure backoff-polling logic (no DB, no clock)."""
from src.registry import tiering as T

NOW = 1_000_000_000
DAY = 86400


# ---------------------------------------------------------------- compute_tier
def test_tier_new_when_never_seen():
    assert T.compute_tier(None, NOW) == "new"
    assert T.compute_tier(0, NOW) == "new"


def test_tier_boundaries():
    assert T.compute_tier(NOW - 13 * DAY, NOW) == "active"
    assert T.compute_tier(NOW - 14 * DAY, NOW) == "active"     # inclusive
    assert T.compute_tier(NOW - 20 * DAY, NOW) == "cooling"
    assert T.compute_tier(NOW - 45 * DAY, NOW) == "cooling"    # inclusive
    assert T.compute_tier(NOW - 60 * DAY, NOW) == "cold"
    assert T.compute_tier(NOW - 90 * DAY, NOW) == "cold"       # inclusive
    assert T.compute_tier(NOW - 120 * DAY, NOW) == "inactive"


# ---------------------------------------------------------------- intervals / jitter
def test_tier_interval_seconds():
    assert T.tier_interval_seconds("active") == 3 * 3600
    assert T.tier_interval_seconds("cooling") == 24 * 3600
    assert T.tier_interval_seconds("inactive") == 336 * 3600
    assert T.tier_interval_seconds("garbage") == 3 * 3600      # falls back to active


def test_jitter_deterministic_and_bounded():
    a = T.jitter("gh:stripe", 1000)
    assert a == T.jitter("gh:stripe", 1000)                    # reproducible
    assert 900 <= a <= 1100                                     # within +-10%
    # different ids generally land on different offsets
    assert T.jitter("gh:stripe", 10000) != T.jitter("lv:acme", 10000)


def test_spread_offset_within_window_and_deterministic():
    off = T.spread_offset("gh:stripe", 3600)
    assert 0 <= off < 3600
    assert off == T.spread_offset("gh:stripe", 3600)
    assert T.spread_offset("x", 0) == 0


# ---------------------------------------------------------------- apply_result: recency axis
def test_india_found_snaps_to_active():
    board = {"id": "gh:x", "poll_tier": "cold", "last_india_seen": NOW - 80 * DAY,
             "probation_checks": 2, "consecutive_failures": 1}
    u = T.apply_result(board, india_count=4, ok=True, total=10, now=NOW)
    assert u["poll_tier"] == "active"
    assert u["last_india_seen"] == NOW
    assert u["has_india"] == 1
    assert u["probation_checks"] == 0
    assert u["consecutive_failures"] == 0
    assert NOW < u["next_poll_at"] <= NOW + int(3 * 3600 * 1.1)


def test_new_board_no_india_counts_down_then_demotes():
    board = {"id": "gh:new", "poll_tier": "new", "last_india_seen": None,
             "probation_checks": 0, "consecutive_failures": 0}
    u1 = T.apply_result(board, india_count=0, ok=True, total=5, now=NOW)
    assert u1["poll_tier"] == "new" and u1["probation_checks"] == 1
    board.update(u1)
    u2 = T.apply_result(board, india_count=0, ok=True, total=5, now=NOW)
    assert u2["probation_checks"] == 2 and u2["poll_tier"] == "new"
    board.update(u2)
    u3 = T.apply_result(board, india_count=0, ok=True, total=5, now=NOW)
    assert u3["probation_checks"] == 3 and u3["poll_tier"] == "inactive"


def test_established_board_no_india_decays_by_recency():
    board = {"id": "gh:old", "poll_tier": "active", "last_india_seen": NOW - 20 * DAY,
             "probation_checks": 0, "consecutive_failures": 0}
    u = T.apply_result(board, india_count=0, ok=True, total=3, now=NOW)
    assert u["poll_tier"] == "cooling"          # 20d -> cooling
    assert u["last_status"] == "ok"             # fetched jobs, just no India ones
    assert "last_india_seen" not in u           # unchanged


def test_ok_with_zero_total_is_empty_status():
    board = {"id": "gh:empty", "poll_tier": "active", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 0}
    u = T.apply_result(board, india_count=0, ok=True, total=0, now=NOW)
    assert u["last_status"] == "empty"


# ---------------------------------------------------------------- apply_result: failure axis
def test_error_increments_failures_and_backs_off():
    board = {"id": "gh:err", "poll_tier": "active", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 0}
    u = T.apply_result(board, india_count=0, ok=False, now=NOW)
    assert u["consecutive_failures"] == 1
    assert u["is_active"] == 1
    assert u["last_status"] == "error"
    # backoff = active(3h) * 2^1 = 6h, +-10%
    assert NOW + int(6 * 3600 * 0.9) <= u["next_poll_at"] <= NOW + int(6 * 3600 * 1.1)


def test_error_deactivates_after_threshold():
    board = {"id": "gh:dead", "poll_tier": "active", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 7}
    u = T.apply_result(board, india_count=0, ok=False, now=NOW)
    assert u["consecutive_failures"] == 8
    assert u["is_active"] == 0                  # POLL_MAX_BOARD_FAILURES default 8


def test_error_backoff_capped_at_14_days():
    board = {"id": "gh:capped", "poll_tier": "inactive", "last_india_seen": None,
             "probation_checks": 0, "consecutive_failures": 20}
    u = T.apply_result(board, india_count=0, ok=False, now=NOW)
    assert u["next_poll_at"] <= NOW + int(14 * DAY * 1.1)
