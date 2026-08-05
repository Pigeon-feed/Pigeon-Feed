"""Proxy selection and health for the proxied job boards.

These are Proxidize **mobile** proxies -- real phones, not a datacenter pool -- and every rule
here follows from that:

  * **Priority, never round-robin.** PROXY_URL_1 is the founder's own phone; PROXY_URL_2 belongs
    to a friend and is a fallback, not a co-worker. python-jobspy's own `RotatingProxySession`
    builds `cycle([...])` over whatever list it is given, so handing it both would put the second
    phone on half the traffic. We pick ONE and pass only that.
  * **Serial.** A mobile proxy is a single IP. Concurrent requests through it look like a burst
    from one phone, which is exactly what gets an IP flagged.
  * **Patient.** Mobile links are slow and jittery. Short timeouts manufacture failures that look
    like blocks.
  * **A block rests longer than an error.** A dropped connection is the phone losing signal; a
    429 or a recaptcha means the IP itself was flagged, and retrying it soon only deepens that.

Health lives in memory. The scheduler is one long-lived process, so ticks share it; a restart
starts everyone healthy, which is the right default (a restart is also the cheapest way to clear
a stuck state).

Indeed never asks for a proxy -- it works from a plain IP -- so phone capacity is spent only on
LinkedIn and Naukri, the boards that actually need it.
"""
import threading
import time

from src.config import Config, logger

# Outcomes the caller reports back. `blocked` is the one that matters: it means the IP was
# flagged, not that the network hiccuped.
OK = "ok"
BLOCKED = "blocked"
ERROR = "error"


def _cfg(name, default):
    return getattr(Config, name, default)


class _Proxy:
    __slots__ = ("url", "rank", "failures", "cooldown_until", "last_used",
                 "requests", "blocks", "errors")

    def __init__(self, url, rank):
        self.url = url
        self.rank = rank            # 0 = highest priority
        self.failures = 0
        self.cooldown_until = 0.0
        self.last_used = 0.0
        self.requests = 0
        self.blocks = 0
        self.errors = 0

    @property
    def label(self):
        """A stable name for logs that never leaks the credentials in the URL."""
        return f"proxy_{self.rank + 1}"

    def healthy(self, now):
        return now >= self.cooldown_until


class ProxyPool:
    """Priority-ordered pool with per-proxy health. Thread-safe; callers may run on the
    scheduler's worker threads."""

    def __init__(self, urls=None):
        urls = urls if urls is not None else _cfg("PROXY_URLS", [])
        self._proxies = [_Proxy(u, i) for i, u in enumerate(urls) if u]
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ reads

    def __len__(self):
        return len(self._proxies)

    @property
    def configured(self):
        return bool(self._proxies)

    def choose(self, exclude=None, now=None):
        """The healthiest proxy in PRIORITY order, or None when every one is benched.

        `exclude` is the label of a proxy that just failed this exact request, so the caller can
        ask for "anything but that one" to retry. Returns (label, url) or (None, None).
        """
        now = now if now is not None else time.time()
        with self._lock:
            for p in self._proxies:                 # already in priority order
                if p.label == exclude:
                    continue
                if p.healthy(now):
                    return p.label, p.url
        return None, None

    def stats(self, now=None):
        """Per-proxy health, for logging and the admin alert. No URLs -- they hold credentials."""
        now = now if now is not None else time.time()
        with self._lock:
            return [{"proxy": p.label, "healthy": p.healthy(now), "failures": p.failures,
                     "cooldown_s": max(0, int(p.cooldown_until - now)),
                     "requests": p.requests, "blocks": p.blocks, "errors": p.errors}
                    for p in self._proxies]

    def all_benched(self, now=None):
        """True when every configured proxy is cooling down. The caller degrades to the
        boards that need no proxy rather than failing the run."""
        now = now if now is not None else time.time()
        with self._lock:
            return bool(self._proxies) and not any(p.healthy(now) for p in self._proxies)

    # ------------------------------------------------------------------ writes

    def report(self, label, outcome, now=None):
        """Record how a request through `label` went, and bench it if it has failed enough."""
        now = now if now is not None else time.time()
        with self._lock:
            p = next((x for x in self._proxies if x.label == label), None)
            if p is None:
                return
            p.requests += 1
            if outcome == OK:
                p.failures = 0
                return
            p.failures += 1
            if outcome == BLOCKED:
                p.blocks += 1
                # Bench a blocked IP immediately. Waiting for a failure count would spend the
                # remaining tries deepening the block.
                cooldown = float(_cfg("PROXY_BLOCKED_COOLDOWN_S", 3600))
            else:
                p.errors += 1
                if p.failures < int(_cfg("PROXY_MAX_FAILURES", 3)):
                    return                     # transient; let it try again
                cooldown = float(_cfg("PROXY_ERROR_COOLDOWN_S", 300))
            p.cooldown_until = now + cooldown
            logger.warning("Proxy benched", extra={
                "event": "proxy_benched", "service": "ProxyPool", "proxy": p.label,
                "outcome": outcome, "failures": p.failures, "cooldown_s": int(cooldown)})

    def pace(self, label, now=None):
        """Sleep so two requests never leave the same phone back to back.

        Returns the seconds waited. Called by the fetcher before each proxied request; this is
        the serial-access rule made concrete.
        """
        gap = float(_cfg("JOBSPY_PROXY_PACE_SECONDS", 2.0))
        if gap <= 0:
            return 0.0
        now = now if now is not None else time.time()
        with self._lock:
            p = next((x for x in self._proxies if x.label == label), None)
            if p is None:
                return 0.0
            wait = max(0.0, (p.last_used + gap) - now)
            p.last_used = now + wait
        if wait:
            time.sleep(wait)
        return wait


class Throttle:
    """Finds how much the phones can actually take, instead of us guessing it.

    The coverage matrix is set by the product requirement, so this is the only thing that adapts
    to capacity. Classic AIMD: back off multiplicatively on trouble, ramp up additively while
    clean. Multiplicative down and additive up because being wrong costs differently in the two
    directions -- overshooting burns a personal phone, undershooting only means a slower sweep.

    **What counts as trouble was measured, not assumed.** Across ~60 LinkedIn calls through one
    mobile proxy on 2026-08-05, at concurrency 1 through 6, the board issued ZERO blocks. Not one.
    What actually varied -- enormously -- was the mobile link: one session ran 20 calls with a
    single error, and half an hour later 12 of 12 failed with connect and read timeouts, on the
    same phone and the same query set. Serial calls failed 5 times in 12 in that window too, so it
    was the link degrading rather than the load.

    So a throttle that only watched for blocks would sit at full rate through a total outage,
    which is exactly backwards. It backs off on the transport error RATE as well, and that is the
    signal that does the real work here. Blocks are still handled -- if LinkedIn ever does start
    refusing us, that must not need a code change to notice.
    """

    def __init__(self, start=None, floor=None):
        self.factor = float(start if start is not None else _cfg("PROXY_THROTTLE_START", 0.5))
        self.floor = float(floor if floor is not None else _cfg("PROXY_THROTTLE_FLOOR", 0.15))
        self.clean_ticks = 0
        self.best_seen = self.factor
        self._lock = threading.RLock()

    def budget(self, configured):
        """The number of proxied targets this tick may claim."""
        with self._lock:
            return max(1, int(round(float(configured) * self.factor)))

    def concurrency(self, configured):
        """How many proxied requests may be in flight at once.

        Driven by the same factor as the budget, so a degrading link narrows both at once. That
        matters: measured, extra concurrency on a healthy link roughly doubled throughput, and on
        a degraded link it took the failure rate from 42% to 100%. Dropping back to serial is the
        correct response to a bad link, not a penalty.
        """
        with self._lock:
            return max(1, int(round(float(configured) * self.factor)))

    def note_tick(self, blocked=False, attempts=0, errors=0):
        """One tick's proxied outcome. The single entry point the adapter uses."""
        if blocked:
            self.note_block()
            return
        rate = (float(errors) / attempts) if attempts else 0.0
        if attempts and rate >= float(_cfg("PROXY_ERROR_BACKOFF_RATE", 0.34)):
            self._back_off("errors", extra={"attempts": attempts, "errors": errors,
                                            "error_rate": round(rate, 2)})
            return
        self.note_clean_tick(attempts > 0)

    def note_block(self):
        self._back_off("block")

    def _back_off(self, why, extra=None):
        with self._lock:
            before = self.factor
            self.factor = max(self.floor, self.factor * 0.5)
            self.clean_ticks = 0
            if self.factor != before:
                logger.warning("Proxy throttle backed off", extra={
                    "event": "proxy_throttle_down", "service": "ProxyPool", "reason": why,
                    "from": round(before, 3), "to": round(self.factor, 3), **(extra or {})})

    def note_clean_tick(self, did_work):
        """A tick that used the proxies and saw no block. Ramps up slowly, and only after a few
        clean ticks in a row, so one lucky request cannot undo a real backoff."""
        if not did_work:
            return
        with self._lock:
            self.clean_ticks += 1
            need = int(_cfg("PROXY_THROTTLE_RAMP_TICKS", 5))
            if self.clean_ticks < need or self.factor >= 1.0:
                return
            before = self.factor
            self.factor = min(1.0, self.factor + 0.1)
            self.clean_ticks = 0
            self.best_seen = max(self.best_seen, self.factor)
            logger.info("Proxy throttle ramped up", extra={
                "event": "proxy_throttle_up", "service": "ProxyPool",
                "from": round(before, 3), "to": round(self.factor, 3),
                "best_seen": round(self.best_seen, 3)})

    def stats(self):
        with self._lock:
            return {"factor": round(self.factor, 3), "best_seen": round(self.best_seen, 3),
                    "clean_ticks": self.clean_ticks}


_pool = None
_throttle = None
_pool_lock = threading.Lock()


def get_pool():
    """Process-wide pool. Health has to be shared across ticks, or every tick would start by
    re-trying a proxy that is known to be benched."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProxyPool()
            logger.info("Proxy pool ready", extra={
                "event_category": "initialization", "service": "ProxyPool",
                "proxies": len(_pool)})
        return _pool


def get_throttle():
    """Process-wide throttle. Like proxy health, it has to survive across ticks -- a per-tick
    throttle would forget every block and re-discover the ceiling from scratch each time."""
    global _throttle
    with _pool_lock:
        if _throttle is None:
            _throttle = Throttle()
        return _throttle


def reset_pool():
    """Test hook: drop the cached pool + throttle so the next get_pool() re-reads config."""
    global _pool, _throttle
    with _pool_lock:
        _pool = None
        _throttle = None
