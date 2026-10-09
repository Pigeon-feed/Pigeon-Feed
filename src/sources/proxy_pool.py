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
  * **A block is PER BOARD; an error is per device.** A phone that cannot be reached cannot be
    reached by anyone, so a transport error benches it for every site. But "naukri.com refused
    this IP" says nothing about linkedin.com -- they are different hosts keeping different
    counters. Benching the device globally for a Naukri block took a phone away from LinkedIn
    for an hour over a problem LinkedIn did not have, and with two phones that is half the
    LinkedIn capacity gone. This matters more for Naukri than for LinkedIn: Naukri's refusal is
    a CUMULATIVE per-IP volume limit rather than a burst limit, so it is the one most likely to
    fire, and a mobile IP cannot be rotated on demand -- it needs airplane mode on a phone
    somebody is using.

Counters and latency live in memory; circuit state and its recovery-probe lease live in SQLite.
A restart therefore cannot erase a real cooldown, and an abandoned probe becomes claimable
again after its two-minute lease.

Indeed never asks for a proxy -- it works from a plain IP -- so phone capacity is spent only on
LinkedIn and Naukri, the boards that actually need it (and Wellfound when WELLFOUND_ROUTE=phone).
How many starts each board may take per phone is budgeted in phone_rates.py.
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
                 "requests", "blocks", "errors", "latency_ms", "latency_n", "site_cooldown",
                 "site_hits")

    def __init__(self, url, rank):
        self.url = url
        self.rank = rank            # 0 = highest priority
        self.failures = 0
        # Device-wide: set by a transport error, and by a block reported with no site.
        self.cooldown_until = 0.0
        # {site: until}. Set by a block that named its site. A phone cooling for Naukri is still
        # a perfectly good phone for LinkedIn.
        self.site_cooldown = {}
        # {site: [window_start, requests]} -- a rolling hour, so we can stop asking a board
        # BEFORE it stops answering. See site_capped().
        self.site_hits = {}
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

    def healthy(self, now, site=None):
        """Can this phone serve a request right now -- for `site`, if one is named?

        `site=None` asks the device-wide question, which is what `all_benched` and the stats
        line want. A caller that knows which board it is about to fetch should pass it.
        """
        if now < self.cooldown_until:
            return False
        if site is not None and now < self.site_cooldown.get(site, 0.0):
            return False
        if site is not None and self.site_capped(site, now):
            return False
        return True

    def site_cooldowns(self, now):
        """Remaining per-site cooldowns, for the stats line. Expired entries are dropped."""
        return {s: int(u - now) for s, u in self.site_cooldown.items() if u > now}

    def note_requests(self, site, n, now):
        """Count requests this phone spent on `site` inside the current rolling hour."""
        if not site or n <= 0:
            return
        w = self.site_hits.get(site)
        if w is None or now - w[0] >= 3600.0:
            self.site_hits[site] = [now, int(n)]
        else:
            w[1] += int(n)

    def site_rate(self, site, now):
        """Requests spent on `site` in the current rolling hour."""
        w = self.site_hits.get(site)
        if not w or now - w[0] >= 3600.0:
            return 0
        return w[1]

    def site_capped(self, site, now):
        """Have we voluntarily used up this phone's hourly allowance for this board?

        Naukri refuses on CUMULATIVE volume per IP, not on burst rate, and the refusal outlasts
        the tick that caused it -- a laptop pushed to ~1,200 requests/hour was still refused an
        hour later, while a phone that spent 400 in 20 minutes came back flapping after ~45.
        Since the founder cannot rotate a mobile IP on demand, stopping short is worth far more
        than recovering fast.

        The cap is a ceiling, not a target: production needs about **41 requests/hour/phone** for
        Naukri on two phones (147 targets, polled every ~1.9h, ~1 request each), so the default
        300 leaves roughly 7x headroom while still being a third of the rate that caused trouble.
        A board with no entry is uncapped, which is every other site -- LinkedIn's limit is a
        BURST limit and is handled by the pacer instead.
        """
        cap = (_cfg("PROXY_SITE_HOURLY_CAP", {}) or {}).get(site)
        if not cap:
            return False
        return self.site_rate(site, now) >= int(cap)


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

    def choose(self, exclude=None, now=None, site=None):
        """The healthy phone that can serve the next request SOONEST, or (None, None).

        **Strict priority was removed 2026-08-07.** It pinned every request to phone 1 even when
        phone 1 was the slow one, and the sweep is what the whole freshness promise rests on:
        measured, a slow preferred phone made a 1.35h sweep into a 6.5h one.

        Selection is now `available_at + latency`, which spreads load across every healthy phone
        and weights it toward the fast ones without needing a ratio or a threshold:

          * `available_at` is when the per-phone pacer will next let that device speak. Each
            phone has its OWN rate budget -- LinkedIn limits an IP -- so N phones are N budgets,
            and that is where the throughput actually comes from.
          * `+ latency` is what makes a fast phone take proportionally more. A 1.2s device frees
            up while a 4s one is still mid-request, so it is picked again sooner. No weighting
            constant to tune, and it self-corrects as a link degrades because the EWMA moves.

        A phone with no measurements yet scores optimistically, so a newly added device is tried
        rather than starved by ones that already have history.

        `exclude` is the label of a proxy that just failed this exact request, so a retry can ask
        for anything but that one.

        `site` skips phones that are cooling for THAT board only. Without it a Naukri block would
        hide a phone from LinkedIn as well.
        """
        now = now if now is not None else time.time()
        unknown = float(_cfg("PROXY_UNKNOWN_LATENCY_S", 1.0))
        with self._lock:
            from src.registry import health
            candidates = [p for p in self._proxies
                          if p.label != exclude and p.healthy(now, site)
                          and health.recovery_available("device", p.label, now=now)
                          and (not site or health.recovery_available(
                              "phone_route", f"{p.label}:{site}", now=now))]
            if not candidates:
                return None, None
            gap = float(_cfg("JOBSPY_PROXY_PACE_SECONDS", 1.6))

            def score(p):
                # 1. WHEN THIS PHONE MAY SPEAK NEXT. Latency is deliberately NOT added as a
                #    penalty here. A phone's rate budget is set by the pace, not by how long a
                #    request takes, so a slow device still contributes a full budget's worth of
                #    throughput -- and scoring it `+8s` starved it completely, which threw that
                #    capacity away. The weighting toward fast phones happens on its own: the
                #    caller runs one lane per phone, and a slow lane is blocked longer, so it
                #    comes back asking for work less often.
                ready = max(p.last_used + gap, now)
                # 2. Among phones free at the same moment, prefer the faster one -- it finishes
                #    sooner and frees its lane. A tiebreak, not a penalty.
                lat = (p.latency_ms / 1000.0) if p.latency_ms else unknown
                # 3. Then least-recently-used. Load-bearing rather than tidy: `min` settles ties
                #    by list order, so with three equally fast phones the first two absorbed
                #    everything and the third was never chosen at all. A device added to buy
                #    throughput would have sat idle.
                return (ready, lat, p.last_used)

            # Inspecting the candidates above is read-only. Reserve recovery probes only for
            # the phone actually selected; the old path claimed one probe for every phone it
            # inspected and then used only one, stranding the rest in half-open.
            for best in sorted(candidates, key=score):
                scopes = [("device", best.label)]
                if site:
                    scopes.append(("phone_route", f"{best.label}:{site}"))
                if health.claim_recovery_bundle(scopes, now=now):
                    return best.label, best.url
            return None, None

    def stats(self, now=None):
        """Per-proxy health, for logging and the admin alert. No URLs -- they hold credentials."""
        now = now if now is not None else time.time()
        with self._lock:
            from src.registry import health
            rows = []
            for p in self._proxies:
                durable = health.get("device", p.label) or {"state": "closed"}
                durable_cooldown = float(durable.get("cooldown_until") or 0)
                available = (p.healthy(now) and
                             health.recovery_available("device", p.label, now=now))
                rows.append({"proxy": p.label, "healthy": available,
                     "state": str(durable.get("state") or "closed"),
                     "confirmed_healthy": p.healthy(now) and durable.get("state") == "closed",
                     "failures": max(p.failures,
                                     int(durable.get("consecutive_failures") or 0)),
                     # The durable cooldown survives a process restart while the in-memory
                     # clock starts at zero; observability must show the authoritative one.
                     "cooldown_s": max(0, int(max(p.cooldown_until,
                                                   durable_cooldown) - now)),
                     "requests": p.requests, "blocks": p.blocks, "errors": p.errors,
                     # What `choose` actually reads. A big gap here explains a slow sweep far
                     # faster than reading tick timings.
                     "latency_ms": int(p.latency_ms) if p.latency_ms else None,
                     # Per-board cooldowns, so "naukri refused this phone" is visible without
                     # it looking like the device is down.
                     "site_cooldown_s": p.site_cooldowns(now),
                     # Requests spent per board this rolling hour. Read this next to
                     # PROXY_SITE_HOURLY_CAP to see how close a phone is to being rested.
                     "site_rate_1h": {s: p.site_rate(s, now) for s in p.site_hits}})
            return rows

    def healthy_labels(self, now=None, site=None):
        """Labels of every phone that could serve a request right now.

        The caller sizes its concurrency from this: one lane per phone, because each device has
        its own rate budget and lanes beyond that only queue on the same pacer. Adding a phone
        should add throughput without also needing a config edit.

        `site` narrows it to phones usable for that board. Left None the answer is device-wide,
        which is what the lane count wants when a tick mixes sites.
        """
        now = now if now is not None else time.time()
        with self._lock:
            from src.registry import health
            return [p.label for p in self._proxies
                    if p.healthy(now, site)
                    and health.recovery_available("device", p.label, now=now)
                    and (not site or health.recovery_available(
                        "phone_route", f"{p.label}:{site}", now=now))]

    def all_benched(self, now=None):
        """True when every configured proxy is cooling down. The caller degrades to the
        boards that need no proxy rather than failing the run."""
        now = now if now is not None else time.time()
        return bool(self._proxies) and not self.healthy_labels(now=now)

    # ------------------------------------------------------------------ writes

    def report(self, label, outcome, now=None, latency_ms=None, site=None, requests=1):
        """Record how a request through `label` went, and bench it if it has failed enough.

        `latency_ms` feeds the per-proxy round-trip average that `choose` consults. Only OK
        requests count: a failure's duration is a timeout, which says nothing about how fast the
        link is when it works, and letting it in would make a benched phone look slow forever.

        `site` scopes a BLOCK to one board. An ERROR is always device-wide -- a phone that cannot
        be reached cannot be reached by anyone -- but a block is one host's opinion of this IP,
        and Naukri's is a cumulative volume limit that says nothing about LinkedIn. Passing no
        site keeps the old device-wide behaviour, so an unaware caller loses nothing.

        An OK for one board also does NOT clear another board's cooldown, only the failure streak.

        `requests` is how many HTTP calls this report covers -- the caller reports once per target
        but a target may page several times. It feeds the per-board hourly allowance, which only
        means anything if it counts requests rather than targets.

        Every outcome also feeds the adaptive per-(phone, board) rate (phone_rates.py): a block
        halves that board's rate on this phone, an error cuts it, and a healthy success lets it
        grow back toward the board's budget.
        """
        now = now if now is not None else time.time()
        if any(x.label == label for x in self._proxies):
            from src.sources.phone_rates import get_controller
            get_controller().note(label, outcome, site=site, latency_ms=latency_ms, now=now)
        with self._lock:
            p = next((x for x in self._proxies if x.label == label), None)
            if p is None:
                return
            from src.registry import health
            durable = health.get("device", p.label) or {}
            route_id = f"{p.label}:{site}" if site else None
            route_durable = (health.get("phone_route", route_id) or {}
                             if route_id else {})
            device_recovering = durable.get("state") == "half_open"
            route_recovering = route_durable.get("state") == "half_open"
            recovering = device_recovering or route_recovering
            p.requests += 1
            # Counted for every outcome. A refused request still cost the IP its budget, which is
            # the whole point of a VOLUME limit.
            p.note_requests(site, requests, now)
            if outcome == OK:
                p.note_latency(latency_ms)
                p.failures = 0
                p.cooldown_until = 0.0
                health.close("device", p.label, now=now)
                if site:
                    health.close("phone_route", f"{p.label}:{site}", now=now)
                return
            p.failures += 1
            if outcome == BLOCKED:
                p.blocks += 1
                # Bench a blocked IP immediately. Waiting for a failure count would spend the
                # remaining tries deepening the block.
                cooldown = float(_cfg("PROXY_BLOCKED_COOLDOWN_S", 3600))
                if site:
                    # THIS BOARD only. The device stays available to every other site.
                    p.site_cooldown[site] = now + cooldown
                    # A per-board refusal is not evidence the phone is failing, so it must not
                    # accumulate toward the device-wide error bench -- otherwise three Naukri
                    # blocks would take the phone away from LinkedIn by the back door.
                    p.failures = 0
                    p.cooldown_until = 0.0
                    logger.warning("Proxy benched for one site", extra={
                        "event": "proxy_site_benched", "service": "ProxyPool",
                        "proxy": p.label, "site": site, "cooldown_s": int(cooldown)})
                    # The board refused this IP, but receiving that response proves the phone
                    # itself is reachable. End a device recovery probe successfully while the
                    # refused phone+board route starts its own cooldown.
                    health.close("device", p.label, now=now)
                    health.record(
                        "phone_route", f"{p.label}:{site}", state="open", now=now,
                        cooldown_until=now + cooldown, consecutive_failures=1,
                        reason_code="policy",
                    )
                    return
            else:
                p.errors += 1
                maximum = int(_cfg("PROXY_MAX_FAILURES", 3))
                # A failed half-open request is itself the recovery verdict. It must re-open
                # immediately even after a restart, when the in-memory failure count is one.
                if not recovering and p.failures < maximum:
                    return                     # transient; let it try again
                prior_failures = int(durable.get("consecutive_failures") or 0)
                failures = (max(maximum, prior_failures) + 1 if device_recovering
                            else max(maximum, p.failures, prior_failures + 1))
                p.failures = failures
                base = float(_cfg("PROXY_ERROR_COOLDOWN_S", 300))
                # First bench 5 minutes, then 10 and 15. A success resets the durable streak.
                cooldown = base * min(3, max(1, failures - maximum + 1))
                if route_id and route_durable.get("state") == "half_open":
                    # A transport failure says the device was unreachable, not that this board
                    # rejected its IP. End the route probe; the device-wide cooldown below is
                    # the retry boundary. A later board refusal will open the route again.
                    health.close("phone_route", route_id, now=now)
            p.cooldown_until = now + cooldown
            health.record(
                "device", p.label, state="open", now=now,
                cooldown_until=now + cooldown, consecutive_failures=p.failures,
                reason_code="policy" if outcome == BLOCKED else "transport",
            )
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
    from src.sources.phone_rates import reset_controller
    reset_controller()
