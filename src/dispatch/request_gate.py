"""Charge hidden sequential board requests to the dispatcher's persisted route gates."""
from contextlib import contextmanager
from contextvars import ContextVar


_before_request = ContextVar("source_before_request", default=None)
_decoded_budget = ContextVar("source_decoded_budget", default=None)


def before_request():
    callback = _before_request.get()
    if callback is not None:
        callback()


class DecodedBudgetExceeded(ValueError):
    pass


def note_decoded_bytes(amount):
    """Charge bytes while they are read, before a client can retain another response body."""
    state = _decoded_budget.get()
    if state is None:
        return
    state["used"] += max(0, int(amount or 0))
    if state["used"] > state["limit"]:
        raise DecodedBudgetExceeded(
            f"work unit decoded {state['used']} bytes; limit is {state['limit']}"
        )


@contextmanager
def request_scope(callback, *, first_already_admitted=True, decoded_limit=None):
    """Install a per-worker hook; the outer dispatcher already paid for request one."""
    remaining = [1 if first_already_admitted else 0]

    def gated():
        if remaining[0]:
            remaining[0] -= 1
            return
        callback()

    token = _before_request.set(gated)
    byte_token = _decoded_budget.set(
        {"used": 0, "limit": max(1, int(decoded_limit))}
        if decoded_limit is not None else None
    )
    try:
        yield
    finally:
        _decoded_budget.reset(byte_token)
        _before_request.reset(token)
