from src.registry.outcomes import FailureKind, FetchOutcome, bounded_retry_at, normalize_result


def test_typed_success_cannot_retain_a_failure_kind():
    result = normalize_result(outcome="not_modified", failure_kind="schema")
    assert result.outcome is FetchOutcome.NOT_MODIFIED
    assert result.failure_kind is None
    assert result.complete


def test_deferred_is_not_an_attempt():
    result = normalize_result(outcome="deferred", failure_kind="capacity")
    assert result.failure_kind is FailureKind.CAPACITY
    assert not result.attempted


def test_retry_ladder_is_one_sided_and_bounded():
    now = 1_800_000_000
    first = bounded_retry_at("target-a", now=now, failures=1,
                             failure_kind="transient")
    sixth = bounded_retry_at("target-a", now=now, failures=6,
                             failure_kind="transient")
    assert now + 270 <= first <= now + 300
    assert now + int(20 * 3600 * .9) <= sixth <= now + 20 * 3600


def test_rate_limit_honours_later_retry_after():
    now = 1_800_000_000
    assert bounded_retry_at("x", now=now, failures=1, failure_kind="rate_limited",
                            retry_after_at=now + 900) == now + 900
