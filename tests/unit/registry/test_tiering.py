"""Unit tests for the Hybrid Priority Scheduler (HPS) logic (no DB, no clock)."""
from src.registry import tiering as T

NOW = 1_000_000_000
DAY = 86400


# ---------------------------------------------------------------- HPS signal helpers
def test_velocity_zero_empty():
    assert T.compute_job_velocity(0) == 0

def test_velocity_one_some():
    assert T.compute_job_velocity(1) == 1
    assert T.compute_job_velocity(9) == 1

def test_velocity_two_many():
    assert T.compute_job_velocity(10) == 2
    assert T.compute_job_velocity(100) == 2


def test_hiring_window_recent():
    assert T.compute_hiring_window(NOW - 3 * DAY, NOW) == 2

def test_hiring_window_old():
    assert T.compute_hiring_window(NOW - 10 * DAY, NOW) == 0

def test_hiring_window_none():
    assert T.compute_hiring_window(None, NOW) == 0


def test_hps_empty_board():
    # velocity=0, window=0, tech_heavy=False → 1
    assert T.compute_hps(0, None, NOW) == 1

def test_hps_some_jobs_recent():
    # velocity=1, window=2, tech_heavy=False → 4
    assert T.compute_hps(5, NOW - 2 * DAY, NOW) == 4

def test_hps_many_jobs_recent_tech_heavy():
    # velocity=2, window=2, tech_heavy=True → 5 (clamped)
    assert T.compute_hps(20, NOW - 1 * DAY, NOW, tech_heavy=True) == 5

def test_hps_clamped_max_5():
    assert T.compute_hps(100, NOW, NOW, tech_heavy=True) == 5

def test_hps_clamped_min_1():
    assert T.compute_hps(0, None, NOW) == 1


# ---------------------------------------------------------------- queue mapping
def test_hps_to_queue_fast():
    assert T.hps_to_queue(5) == "fast"
    assert T.hps_to_queue(4) == "fast"

def test_hps_to_queue_medium():
    assert T.hps_to_queue(3) == "medium"

def test_hps_to_queue_slow():
    assert T.hps_to_queue(2) == "slow"

def test_hps_to_queue_floor():
    assert T.hps_to_queue(1) == "floor"

def test_hps_to_queue_clamped():
    assert T.hps_to_queue(0) == "floor"
    assert T.hps_to_queue(99) == "fast"


# ---------------------------------------------------------------- intervals / jitter
def test_queue_interval_seconds():
    assert T.queue_interval_seconds("fast") == 3 * 3600
    assert T.queue_interval_seconds("medium") == 6 * 3600
    assert T.queue_interval_seconds("slow") == 12 * 3600
    assert T.queue_interval_seconds("floor") == 24 * 3600
    assert T.queue_interval_seconds("new") == 3 * 3600
    assert T.queue_interval_seconds("garbage") == 24 * 3600  # falls back to floor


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


# ---------------------------------------------------------------- apply_result: success path
def test_india_found_snaps_to_fast():
    board = {"id": "gh:x", "poll_tier": "floor", "last_india_seen": NOW - 80 * DAY,
             "probation_checks": 2, "consecutive_failures": 1, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=15, ok=True, total=30, now=NOW, tech_heavy=True)
    assert u["poll_tier"] == "fast"  # velocity=2 + window=0 + th=1 + base=1 → HPS=4
    assert u["last_india_seen"] == NOW
    assert u["has_india"] == 1
    assert u["probation_checks"] == 0
    assert u["consecutive_failures"] == 0
    # fast = 3h, +-10%
    assert NOW < u["next_poll_at"] <= NOW + int(3 * 3600 * 1.1)


def test_india_found_medium_pace():
    # velocity=1, window=0 (old last_india_seen), tech_heavy=False → HPS=2 → slow
    board = {"id": "gh:y", "poll_tier": "slow", "last_india_seen": NOW - 20 * DAY,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=1, ok=True, total=5, now=NOW)
    assert u["poll_tier"] == "slow"  # velocity=1 + window=0 + th=0 + base=1 → HPS=2
    assert u["last_india_seen"] == NOW
    assert u["has_india"] == 1


def test_new_board_no_india_counts_down_then_dormant():
    board = {"id": "gh:new", "poll_tier": "new", "last_india_seen": None,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 0, "etag": None}
    u1 = T.apply_result(board, india_count=0, ok=True, total=5, now=NOW)
    assert u1["poll_tier"] == "new" and u1["probation_checks"] == 1
    board.update(u1)
    u2 = T.apply_result(board, india_count=0, ok=True, total=5, now=NOW)
    assert u2["probation_checks"] == 2 and u2["poll_tier"] == "new"
    board.update(u2)
    u3 = T.apply_result(board, india_count=0, ok=True, total=5, now=NOW)
    # probation exhausted with no India ever -> dormant (rare 7d re-check), not floor
    assert u3["probation_checks"] == 3 and u3["poll_tier"] == "dormant"
    # dormant cadence = POLL_DORMANT_H (default 7d), +-10%
    assert NOW + int(168 * 3600 * 0.9) <= u3["next_poll_at"] <= NOW + int(168 * 3600 * 1.1)


def test_dormant_board_reactivates_on_india():
    # a dormant board that suddenly yields India snaps back into a live queue
    board = {"id": "gh:dorm", "poll_tier": "dormant", "last_india_seen": None,
             "probation_checks": 5, "consecutive_failures": 0, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=3, ok=True, total=6, now=NOW)
    assert u["poll_tier"] in ("slow", "medium", "fast")   # HPS >= 2
    assert u["probation_checks"] == 0
    assert u["last_india_seen"] == NOW


def test_established_board_no_india_decays():
    board = {"id": "gh:old", "poll_tier": "medium", "last_india_seen": NOW - 20 * DAY,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 5, "etag": None}
    u = T.apply_result(board, india_count=0, ok=True, total=3, now=NOW)
    # stale: velocity=0, window=0 (20d old), th=0 → HPS=1 → floor
    assert u["poll_tier"] == "floor"
    assert u["last_status"] == "ok"
    assert "last_india_seen" not in u  # unchanged


def test_ok_with_zero_total_is_empty_status():
    board = {"id": "gh:empty", "poll_tier": "medium", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=0, ok=True, total=0, now=NOW)
    assert u["last_status"] == "empty"


# ---------------------------------------------------------------- apply_result: ETag 304
def test_etag_304_keeps_existing_tier():
    board = {"id": "gh:etag", "poll_tier": "fast", "last_india_seen": NOW - 1 * DAY,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 5,
             "has_india": 1, "etag": "v1"}
    u = T.apply_result(board, india_count=0, ok=True, total=0, now=NOW, etag_changed=False)
    assert u["last_status"] == "not_modified"
    assert u["india_count"] == 0  # no re-count
    assert u["has_india"] == 1    # preserved
    # next_poll_at advanced by fast interval
    assert NOW < u["next_poll_at"] <= NOW + int(3 * 3600 * 1.1)


# ---------------------------------------------------------------- apply_result: failure axis
def test_error_increments_failures_and_backs_off():
    board = {"id": "gh:err", "poll_tier": "medium", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=0, ok=False, now=NOW)
    assert u["consecutive_failures"] == 1
    assert u["is_active"] == 1
    # A bare `ok=False` from a caller that cannot say why paces as TRANSPORT -- the forgiving
    # direction. The FIRST failure costs one normal cycle, not double one: medium(6h), +-10%.
    assert u["last_status"] == "transport"
    assert NOW + int(6 * 3600 * 0.9) <= u["next_poll_at"] <= NOW + int(6 * 3600 * 1.1)


def test_a_shape_change_sleeps_far_longer_than_a_timeout():
    """The whole point of the vocabulary: an API that changed shape will not fix itself and
    alerts a human, so it may sleep. A board we could not reach for ten seconds may not."""
    board = {"id": "gh:why", "poll_tier": "medium", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 0, "etag": None}
    blip = T.apply_result(board, india_count=0, outcome="transport", now=NOW)
    shape = T.apply_result(board, india_count=0, outcome="broken", now=NOW)
    assert blip["next_poll_at"] < shape["next_poll_at"]
    assert blip["next_poll_at"] <= NOW + int(6 * 3600 * 1.1), "a blip costs one cycle"
    assert shape["next_poll_at"] >= NOW + int(24 * 3600 * 0.9), "a shape change costs a day"


def test_error_deactivates_after_threshold():
    board = {"id": "gh:dead", "poll_tier": "medium", "last_india_seen": NOW - 2 * DAY,
             "probation_checks": 0, "consecutive_failures": 7, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=0, ok=False, now=NOW)
    assert u["consecutive_failures"] == 8
    assert u["is_active"] == 0  # POLL_MAX_BOARD_FAILURES default 8


def test_error_backoff_capped_at_14_days():
    board = {"id": "gh:capped", "poll_tier": "floor", "last_india_seen": None,
             "probation_checks": 0, "consecutive_failures": 20, "india_count": 0, "etag": None}
    u = T.apply_result(board, india_count=0, ok=False, now=NOW)
    assert u["next_poll_at"] <= NOW + int(14 * DAY * 1.1)


def test_india_found_with_old_date_decays():
    board = {"id": "gh:x", "poll_tier": "new", "last_india_seen": None,
             "probation_checks": 0, "consecutive_failures": 0, "india_count": 0, "etag": None}
    old_time = NOW - 30 * DAY
    u = T.apply_result(board, india_count=1, ok=True, total=5, now=NOW, last_india_seen=old_time)
    # velocity=1, window=0 (old), th=0 → HPS=2 → slow
    assert u["poll_tier"] == "slow"
    assert u["last_india_seen"] == old_time
    assert u["has_india"] == 1
