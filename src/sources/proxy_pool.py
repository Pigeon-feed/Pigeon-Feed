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


_pool = None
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


def reset_pool():
    """Test hook: drop the cached pool so the next get_pool() re-reads config."""
    global _pool
    with _pool_lock:
        _pool = None
