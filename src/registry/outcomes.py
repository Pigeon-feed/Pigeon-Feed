"""Bounded result vocabulary shared by every durable acquisition queue.

The registry must distinguish a legitimate empty response from an incomplete response and
from work that never made a request.  Collapsing those states to ``ok: bool`` caused both
coverage-watermark loss and false failure/backoff.  This module is intentionally free of I/O so
the same transition vocabulary can be used by boards, aggregator targets, and the dispatcher.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
from typing import Optional


class FetchOutcome(str, Enum):
    CHANGED = "changed"
    EMPTY = "empty"
    NOT_MODIFIED = "not_modified"
    PARTIAL = "partial"
    FAILED = "failed"
    DEFERRED = "deferred"


class FailureKind(str, Enum):
    TRANSIENT = "transient"
    RATE_LIMITED = "rate_limited"
    ABSENT = "absent"
    POLICY = "policy"
    SCHEMA = "schema"
    CONFIGURATION = "configuration"
    CAPACITY = "capacity"
    UNKNOWN = "unknown"


COMPLETE_OUTCOMES = frozenset({
    FetchOutcome.CHANGED, FetchOutcome.EMPTY, FetchOutcome.NOT_MODIFIED,
})
SUCCESS_OUTCOMES = COMPLETE_OUTCOMES


@dataclass(frozen=True)
class NormalizedResult:
    outcome: FetchOutcome
    failure_kind: Optional[FailureKind] = None
    retry_after_at: Optional[int] = None

    @property
    def attempted(self) -> bool:
        return self.outcome is not FetchOutcome.DEFERRED

    @property
    def complete(self) -> bool:
        return self.outcome in COMPLETE_OUTCOMES

    @property
    def successful(self) -> bool:
        return self.outcome in SUCCESS_OUTCOMES


def _enum(value, enum_type):
    if value is None or isinstance(value, enum_type):
        return value
    try:
        return enum_type(str(value))
    except ValueError:
        return None


def normalize_result(*, outcome=None, failure_kind=None, ok=None, empty=False,
                     not_modified=False, partial=False, deferred=False,
                     retry_after_at=None) -> NormalizedResult:
    """Normalize a typed or legacy result without guessing failure scope.

    ``ok`` remains accepted during the migration so old callers do not change semantics in the
    same release that introduces the durable columns.  New callers must send ``outcome`` and a
    bounded ``failure_kind``.
    """
    parsed = _enum(outcome, FetchOutcome)
    failure = _enum(failure_kind, FailureKind)
    if parsed is None:
        if deferred:
            parsed = FetchOutcome.DEFERRED
            failure = failure or FailureKind.CAPACITY
        elif partial:
            parsed = FetchOutcome.PARTIAL
        elif not_modified:
            parsed = FetchOutcome.NOT_MODIFIED
        elif ok:
            parsed = FetchOutcome.EMPTY if empty else FetchOutcome.CHANGED
        else:
            parsed = FetchOutcome.FAILED
    if parsed in SUCCESS_OUTCOMES:
        failure = None
    elif parsed is FetchOutcome.DEFERRED:
        failure = failure or FailureKind.CAPACITY
    else:
        failure = failure or FailureKind.UNKNOWN
    return NormalizedResult(parsed, failure, _positive_int_or_none(retry_after_at))


def _positive_int_or_none(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


_RETRY_LADDER_SECONDS = (5 * 60, 20 * 60, 60 * 60, 6 * 3600, 12 * 3600, 20 * 3600)


def bounded_retry_at(identity: str, *, now: int, failures: int,
                     failure_kind: FailureKind | str | None,
                     retry_after_at: int | None = None) -> int:
    """Return a deterministic retry deadline that never exceeds its policy stage.

    The one-sided stagger subtracts up to ten percent.  Unlike positive jitter it can spread a
    retry cohort without extending the 20-hour freshness deadline.
    """
    kind = _enum(failure_kind, FailureKind) or FailureKind.UNKNOWN
    failures = max(1, int(failures or 1))
    if kind is FailureKind.ABSENT:
        base = 6 * 3600 if failures == 1 else 7 * 86400
    elif kind in (FailureKind.SCHEMA, FailureKind.CONFIGURATION):
        base = 24 * 3600
    else:
        base = _RETRY_LADDER_SECONDS[min(failures - 1, len(_RETRY_LADDER_SECONDS) - 1)]
    digest = int(hashlib.sha256((identity or "").encode("utf-8")).hexdigest()[:8], 16)
    stagger = int(base * ((digest % 1001) / 10000.0))
    local_deadline = int(now) + max(1, base - stagger)
    if kind is FailureKind.RATE_LIMITED and retry_after_at:
        return max(local_deadline, int(retry_after_at))
    return local_deadline

