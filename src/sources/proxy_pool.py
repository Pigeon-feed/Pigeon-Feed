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
                 "requests", "blocks", "errors", "latency_ms", "latency_n")

    def __init__(self, url, rank):
        self.url = url
        self.rank = rank            # 0 = highest priority
        self.failures = 0
        self.cooldown_until = 0.0
        self.last_used = 0.0
        self.requests = 0
        self.blocks = 0
        self.errors = 0
        # Exponentially-weighted mean round trip, so a phone that degrades is noticed within a
        # few requests instead of being averaged against an hour of history.
        self.latency_ms = None
        self.latency_n = 0

    def note_latency(self, ms):
        if not ms or ms <= 0:
            return
        self.latency_n += 1
        self.latency_ms = float(ms) if self.latency_ms is None else (
            0.7 * self.latency_ms + 0.3 * float(ms))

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
        """The proxy to use: priority order, unless the preferred one is MUCH slower.

        `exclude` is the label of a proxy that just failed this exact request, so the caller can
        ask for "anything but that one" to retry. Returns (label, url) or (None, None).

        **Why priority is the default.** PROXY_URL_1 is the founder's own phone and PROXY_URL_2
        belongs to a friend. That ordering is a social constraint, not a performance one, and it
        is right almost all of the time.

        **Why it cannot be absolute.** Priority is only sensible while the preferred phone is
        merely *slower*, not pathological. Both were measured live on 2026-08-07 and they were
        not close: proxy_1 median 1.3 s, proxy_2 median 11.9 s -- a 9x spread. Reversed, strict
        priority would spend the whole sweep on an 11.9 s link while a 1.3 s one sat idle, and
        this source is limited by the tick's wall clock, so that is not a small loss:

            both fast (1.3 s)                    ~16 targets/tick   sweep 1.2 h
            preferred slow, other fast, STRICT    ~3 targets/tick   sweep 6.5 h
            preferred slow, other fast, THIS      ~16 targets/tick  sweep 1.2 h

        So the preferred phone keeps the work unless it is measurably worse by more than
        PROXY_PREFER_FASTER_RATIO, over at least PROXY_LATENCY_MIN_SAMPLES requests. A modest
        difference changes nothing; only a pathological one does.
        """
        now = now if now is not None else time.time()
        ratio = float(_cfg("PROXY_PREFER_FASTER_RATIO", 3.0))
        min_n = int(_cfg("PROXY_LATENCY_MIN_SAMPLES", 5))
        with self._lock:
            usable = [p for p in self._proxies
                      if p.label != exclude and p.healthy(now)]
            if not usable:
                return None, None
            best = usable[0]                        # already in priority order
            # Optional: spread concurrent work across every healthy phone.
            #
            # This is worth a real number. The pace is PER PHONE, so two targets running through
            # ONE phone now queue behind the same interval and concurrency buys nothing at all.
            # Two phones are two independent rate budgets: 38 req/min each, 76 combined, which
            # halves the sweep -- 2.7h to 1.35h on the current 912-target matrix.
            #
            # It is OFF by default because it is not a performance decision. PROXY_URL_2 is a
            # friend's phone, and spreading load means it carries about half the traffic instead
            # of being a fallback. That is the founder's call, not the scheduler's.
            if _cfg("PROXY_SPREAD_LOAD", False) and len(usable) > 1:
                return min(usable, key=lambda p: p.last_used).label,                     min(usable, key=lambda p: p.last_used).url
            if best.latency_ms and best.latency_n >= min_n:
                for p in usable[1:]:
                    if (p.latency_ms and p.latency_n >= min_n
                            and best.latency_ms > p.latency_ms * ratio):
                        logger.info("Preferring the faster proxy", extra={
                            "event": "proxy_latency_switch", "service": "ProxyPool",
                            "from": best.label, "from_ms": int(best.latency_ms),
                            "to": p.label, "to_ms": int(p.latency_ms), "ratio": ratio})
                        best = p
                        break
            return best.label, best.url

    def stats(self, now=None):
        """Per-proxy health, for logging and the admin alert. No URLs -- they hold credentials."""
        now = now if now is not None else time.time()
        with self._lock:
            return [{"proxy": p.label, "healthy": p.healthy(now), "failures": p.failures,
                     "cooldown_s": max(0, int(p.cooldown_until - now)),
                     "requests": p.requests, "blocks": p.blocks, "errors": p.errors,
                     # What `choose` actually reads. A big gap here explains a slow sweep far
                     # faster than reading tick timings.
                     "latency_ms": int(p.latency_ms) if p.latency_ms else None}
                    for p in self._proxies]

    def all_benched(self, now=None):
        """True when every configured proxy is cooling down. The caller degrades to the
        boards that need no proxy rather than failing the run."""
        now = now if now is not None else time.time()
        with self._lock:
            return bool(self._proxies) and not any(p.healthy(now) for p in self._proxies)

    # ------------------------------------------------------------------ writes

    def report(self, label, outcome, now=None, latency_ms=None):
        """Record how a request through `label` went, and bench it if it has failed enough.

        `latency_ms` feeds the per-proxy round-trip average that `choose` consults. Only OK
        requests count: a failure's duration is a timeout, which says nothing about how fast the
        link is when it works, and letting it in would make a benched phone look slow forever.
        """
        now = now if now is not None else time.time()
        with self._lock:
            p = next((x for x in self._proxies if x.label == label), None)
            if p is None:
                return
            p.requests += 1
            if outcome == OK:
                p.note_latency(latency_ms)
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
