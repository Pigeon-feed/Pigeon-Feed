"""Charge hidden sequential board requests to the dispatcher's persisted route gates."""
from contextlib import contextmanager
from contextvars import ContextVar


_before_request = ContextVar("source_before_request", default=None)


def before_request():
    callback = _before_request.get()
    if callback is not None:
        callback()


@contextmanager
def request_scope(callback, *, first_already_admitted=True):
    """Install a per-worker hook; the outer dispatcher already paid for request one."""
    remaining = [1 if first_already_admitted else 0]

    def gated():
        if remaining[0]:
            remaining[0] -= 1
            return
        callback()

    token = _before_request.set(gated)
    try:
        yield
    finally:
        _before_request.reset(token)
