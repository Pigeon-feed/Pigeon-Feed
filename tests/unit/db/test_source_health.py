"""Source health + circuit breaker (Phase 3): failure-streak tracking, trip, cooldown,
recovery. Against mongomock."""


def test_success_resets_streak_and_cooldown(mock_db):
    mock_db.record_source_health("ats", ok=False)                      # 1 failure
    r = mock_db.record_source_health("ats", ok=True, counts={"written": 5})
    assert r["consecutive_failures"] == 0 and r["tripped"] is False
    doc = mock_db.source_health.find_one({"_id": "ats"})
    assert doc["ok"] is True and doc["consecutive_failures"] == 0 and doc["disabled_until"] is None


def test_breaker_trips_at_threshold(mock_db):
    r1 = mock_db.record_source_health("ats", ok=False, fail_threshold=3)
    r2 = mock_db.record_source_health("ats", ok=False, fail_threshold=3)
    r3 = mock_db.record_source_health("ats", ok=False, fail_threshold=3, cooldown_minutes=60)
    assert (r1["tripped"], r2["tripped"], r3["tripped"]) == (False, False, True)
    assert r3["consecutive_failures"] == 3
    assert mock_db.is_source_in_cooldown("ats") is True


def test_breaker_trips_only_once_while_open(mock_db):
    for _ in range(3):
        mock_db.record_source_health("ats", ok=False, fail_threshold=3)
    r4 = mock_db.record_source_health("ats", ok=False, fail_threshold=3)   # already open
    assert r4["tripped"] is False                                          # no re-trip / re-alert


def test_healthy_source_not_in_cooldown(mock_db):
    mock_db.record_source_health("ats", ok=True)
    assert mock_db.is_source_in_cooldown("ats") is False


def test_recovery_clears_cooldown(mock_db):
    for _ in range(3):
        mock_db.record_source_health("ats", ok=False, fail_threshold=3)
    assert mock_db.is_source_in_cooldown("ats") is True
    mock_db.record_source_health("ats", ok=True)                          # a success reopens the source
    assert mock_db.is_source_in_cooldown("ats") is False


def test_unknown_source_not_in_cooldown(mock_db):
    assert mock_db.is_source_in_cooldown("never_seen") is False


def test_degraded_run_preserves_existing_failure_streak(mock_db):
    mock_db.record_source_health("jobspy", ok=False)
    result = mock_db.record_source_health(
        "jobspy", ok=True, outcome="degraded", counts={"written": 4},
    )
    assert result["consecutive_failures"] == 1
    doc = mock_db.source_health.find_one({"_id": "jobspy"})
    assert doc["outcome"] == "degraded" and doc["consecutive_failures"] == 1
