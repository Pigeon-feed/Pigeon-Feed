"""Per-(phone, board) hourly budgets and an adaptive rate inside each budget.

Why per board.  Each job site blocks on its own rule.  Naukri refuses on CUMULATIVE volume per
IP (trouble above ~1,200/h on one IP).  LinkedIn refuses BURSTS, which the per-phone start gap
handles.  Wellfound sits behind DataDome.  One shared per-phone total mixed these: extra
traffic to one site silently took capacity from another.  So each (phone, board) pair gets its
own hourly budget (``Config.PHONE_BOARD_HOURLY_BUDGET``).  The rules that come from the phone
itself stay shared: one request in flight, and a minimum gap between starts.

Why adaptive.  The budget is a ceiling set from each site's measured limits.  Below it, the
rate follows what the phone and the site can take right now (AIMD):

  * a block (429, captcha, 403, Naukri's 406) multiplies the rate by
    ``PHONE_RATE_BLOCK_FACTOR`` (0.5);
  * a transport error or timeout multiplies it by ``PHONE_RATE_ERROR_FACTOR`` (0.7);
  * the rate never falls below ``PHONE_RATE_FLOOR_SHARE`` (10%) of the budget;
  * after ``PHONE_RATE_GROW_INTERVAL_S`` (600 s) with no cut, a successful request with a
    healthy latency average adds ``PHONE_RATE_GROW_STEP_SHARE`` (10%) of the budget;
  * the rate is never above the budget.

A block only changes the rate of the board that refused.  A transport error names a board when
the caller knows it; with no board it cuts every board on that phone (the link is shared).

The per-phone latency average (EWMA) also stretches the phone's start gap: see
``effective_gap``.  All state is in memory, like the proxy pool's health; a restart starts every
rate at its budget.
"""
from __future__ import annotations

import threading
import time

from src.config import Config

MODE_PER_BOARD = "per_board"
MODE_SHARED = "shared"


def _cfg(name, default):
    return getattr(Config, name, default)


def budget_mode():
    """``shared`` only when explicitly asked for; anything else is ``per_board``."""
    raw = str(_cfg("DISPATCH_PHONE_BUDGET_MODE", MODE_PER_BOARD) or "").strip().lower()
    return MODE_SHARED if raw == MODE_SHARED else MODE_PER_BOARD


def board_budget(board):
    """Hourly starts one phone may spend on ``board``.  0 = the board gets no phone starts."""
    budgets = _cfg("PHONE_BOARD_HOURLY_BUDGET", {}) or {}
    try:
        return max(0.0, float(budgets.get(str(board or "").lower(), 0.0)))
    except (TypeError, ValueError):
        return 0.0


def wellfound_route():
    """``phone`` only when explicitly asked for; anything else keeps the server IP."""
    raw = str(_cfg("WELLFOUND_ROUTE", "direct") or "").strip().lower()
    return "phone" if raw == "phone" else "direct"


def class_inputs():
    """(per-phone total, Naukri share) for the dispatcher's LinkedIn/Naukri class split.

    ``shared`` mode: the old DISPATCH_PHONE_REQUESTS_PER_HOUR total and protected share.
    ``per_board`` mode: the LinkedIn and Naukri per-phone budgets.  With the default budgets
    (403.75 + 71.25 = 475, Naukri 71.25 / 475 = 0.15) both give identical numbers, so the
    LinkedIn search/detail split, the 5% search floor and the Naukri reservation are unchanged.
    Wellfound is not part of this split: it has its own budget and never takes LinkedIn or
    Naukri capacity.
    """
    if budget_mode() == MODE_SHARED:
        return (int(_cfg("DISPATCH_PHONE_REQUESTS_PER_HOUR", 475)),
                float(_cfg("DISPATCH_NAUKRI_PROTECTED_SHARE", 0.15)))
    linkedin = board_budget("linkedin")
    naukri = board_budget("naukri")
    total = linkedin + naukri
    if total <= 0:
        return 0, 0.0
    # round(): 403.75 + 71.25 is exactly 475, but other float budgets must not lose a start
    # to truncation.
    return int(round(total)), naukri / total


def adaptive_enabled():
    return bool(_cfg("PHONE_RATE_ADAPTIVE", True))


class _Rate:
    __slots__ = ("rate", "changed_at", "blocks", "errors")

    def __init__(self, rate, now):
        self.rate = float(rate)
        self.changed_at = float(now)
        self.blocks = 0
        self.errors = 0


class PhoneRateController:
    """Thread-safe AIMD state per (phone, board) plus a latency average per phone."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rates = {}          # (label, board) -> _Rate
        self._latency = {}        # label -> EWMA seconds

    # ------------------------------------------------------------------ reads
    def rate(self, label, board, now=None):
        """Current allowed hourly starts for this (phone, board); never above the budget."""
        budget = board_budget(board)
        if budget <= 0:
            return 0.0
        if not adaptive_enabled():
            return budget
        with self._lock:
            state = self._rates.get((label, board))
            if state is None:
                return budget
            # The budget may have been lowered since the state was made.
            return max(0.0, min(budget, state.rate))

    def latency_s(self, label):
        with self._lock:
            return self._latency.get(label)

    def effective_gap(self, label, configured_gap):
        """The phone's start gap: max(configured gap, latency average), capped.

        A phone does one request at a time.  When its link is slow, starting the next request
        at the fast-link pace only queues more work on a struggling link.
        """
        gap = max(0.0, float(configured_gap))
        if not adaptive_enabled():
            return gap
        latency = self.latency_s(label)
        if latency is None:
            return gap
        cap = max(gap, float(_cfg("PHONE_GAP_LATENCY_MAX_S", 30.0)))
        return min(cap, max(gap, float(latency)))

    def snapshot(self):
        """[(label, board, rate, budget)] for metrics and the stats line."""
        with self._lock:
            items = list(self._rates.items())
        out = []
        for (label, board), state in items:
            budget = board_budget(board)
            out.append((label, board, max(0.0, min(budget, state.rate)), budget))
        return out

    # ------------------------------------------------------------------ writes
    def note(self, label, outcome, *, site=None, latency_ms=None, now=None, boards=None):
        """Feed one request outcome.  ``outcome`` is ``ok`` / ``blocked`` / ``error``.

        ``boards`` lists the boards to cut when ``site`` is None (the device-wide case); by
        default every board with a budget.
        """
        if not label:
            return
        now = time.time() if now is None else float(now)
        site = str(site).lower() if site else None
        with self._lock:
            if outcome == "ok":
                if latency_ms and latency_ms > 0:
                    alpha = min(1.0, max(0.0, float(_cfg("PHONE_LATENCY_EWMA_ALPHA", 0.3))))
                    sample = float(latency_ms) / 1000.0
                    old = self._latency.get(label)
                    self._latency[label] = sample if old is None else (
                        (1.0 - alpha) * old + alpha * sample)
                if site:
                    self._grow(label, site, now)
                return
            if outcome == "blocked":
                factor = float(_cfg("PHONE_RATE_BLOCK_FACTOR", 0.5))
            elif outcome == "error":
                factor = float(_cfg("PHONE_RATE_ERROR_FACTOR", 0.7))
            else:
                return
            targets = [site] if site else list(
                boards if boards is not None else (_cfg("PHONE_BOARD_HOURLY_BUDGET", {}) or {}))
            for board in targets:
                self._cut(label, str(board).lower(), factor, now, outcome)

    def _state(self, label, board, now):
        state = self._rates.get((label, board))
        if state is None:
            state = _Rate(board_budget(board), now)
            self._rates[(label, board)] = state
        return state

    def _cut(self, label, board, factor, now, outcome):
        budget = board_budget(board)
        if budget <= 0:
            return
        state = self._state(label, board, now)
        floor = budget * max(0.0, min(1.0, float(_cfg("PHONE_RATE_FLOOR_SHARE", 0.10))))
        state.rate = max(floor, min(budget, state.rate) * max(0.0, min(1.0, factor)))
        state.changed_at = now
        if outcome == "blocked":
            state.blocks += 1
        else:
            state.errors += 1

    def _grow(self, label, board, now):
        state = self._rates.get((label, board))
        budget = board_budget(board)
        if state is None or budget <= 0 or state.rate >= budget:
            return
        if now - state.changed_at < float(_cfg("PHONE_RATE_GROW_INTERVAL_S", 600.0)):
            return
        latency = self._latency.get(label)
        healthy = float(_cfg("PHONE_RATE_HEALTHY_LATENCY_S", 5.0))
        if latency is not None and latency > healthy:
            return
        step = budget * max(0.0, float(_cfg("PHONE_RATE_GROW_STEP_SHARE", 0.10)))
        state.rate = min(budget, state.rate + step)
        state.changed_at = now


_controller = None
_controller_lock = threading.Lock()


def get_controller():
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = PhoneRateController()
        return _controller


def reset_controller():
    """Test hook: forget every rate and latency average."""
    global _controller
    with _controller_lock:
        _controller = None
