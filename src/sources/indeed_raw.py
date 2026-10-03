"""Recover the Indeed fields python-jobspy asks for and then throws away.

Indeed's GraphQL response carries three things we need, and jobspy discards all three on the way
into its own `JobPost` model. Measured 2026-08-05 over 100 live jobs, every one of them present:

  * **`datePublished`** — epoch MILLISECONDS. jobspy does
    `datetime.fromtimestamp(ms/1000).strftime("%Y-%m-%d")`, so the time of day is destroyed and
    every Indeed job reaches us stamped midnight.
  * **`dateOnIndeed`** — epoch millis, a second and different date (see below). jobspy never
    reads it at all.
  * **`location.formatted.long`** — the real place, e.g. "Bengaluru, Karnataka". jobspy builds its
    location from `location.city`, which Indeed returns as **null on 100/100 jobs**, so it falls
    back to the state and country codes and hands us "KA, IN". That was 96.9% of our Indeed rows.

**The two dates mean different things, and the difference matters.**

    datePublished  the employer's ORIGINAL posting date. Coarse: 84% are normalised to 05:00 UTC.
                   Can be very old -- up to 532 days in the sample.
    dateOnIndeed   when the listing appeared or was REFRESHED on Indeed. Precise to the minute.

For 286 of 328 jobs `datePublished` was older than `dateOnIndeed`, with a median gap of 0.4 days.
So a job posted on Monday and refreshed on Wednesday reports Monday and Wednesday respectively --
and taking `dateOnIndeed` as "posted" would let any refresh masquerade as a new job. We store
`datePublished` as the posting time for exactly that reason, and keep `dateOnIndeed` separately
because it is the only precise clock available: the gap between it and our fetch is our real
ingest latency, which is the number that says how fast this pipeline actually is.

**How the capture works.** jobspy exposes no hook, so `Indeed._process_job` is wrapped once, at
import, and each raw job dict is stashed under its Indeed key. Patching once rather than around
each call keeps it safe when several fetches run at the same time. If a jobspy upgrade changes
that method the patch simply does not install, `get()` returns None, and callers fall back to
jobspy's own coarse values -- degraded, never wrong. `installed()` reports which happened, and a
test asserts it so the fallback cannot go unnoticed.
"""
import threading
from collections import OrderedDict
from datetime import datetime, timezone

from src.config import logger

# Keyed by Indeed's job key. Bounded: a tick reads what it just fetched, so old entries are only
# there to be evicted. 4k is several ticks' worth at any realistic budget.
_MAX = 4000
_raw = OrderedDict()
_lock = threading.Lock()
_installed = False


def _remember(job):
    key = job.get("key")
    if not key:
        return
    loc = job.get("location") or {}
    fmt = loc.get("formatted") or {}
    with _lock:
        _raw[key] = {
            "published": _dt(job.get("datePublished")),
            "source_posted_value": job.get("datePublished"),
            "on_indeed": _dt(job.get("dateOnIndeed")),
            # `long` and `short` were identical on every sampled job; prefer long and fall back.
            "location": fmt.get("long") or fmt.get("short") or "",
        }
        _raw.move_to_end(key)
        while len(_raw) > _MAX:
            _raw.popitem(last=False)


def _dt(ms):
    """Epoch millis -> aware UTC datetime, or None. Never raises on a junk value."""
    try:
        if not ms:
            return None
        return datetime.fromtimestamp(float(ms) / 1000.0, timezone.utc)
    except Exception:
        return None


def install():
    """Wrap `Indeed._process_job` so every raw job dict is captured on the way past."""
    global _installed
    with _lock:
        if _installed:
            return True
    try:
        from jobspy.indeed import Indeed
        original = Indeed._process_job

        def _capturing(self, job):
            try:
                _remember(job)
            except Exception:          # capture must never break a fetch
                pass
            return original(self, job)

        Indeed._process_job = _capturing
    except Exception as e:
        logger.warning("Indeed raw capture not installed; falling back to jobspy's coarse "
                       "date and location", extra={
                           "event": "indeed_raw_unavailable", "service": "JobSpy",
                           "error_type": type(e).__name__, "error": str(e)[:200]})
        return False
    with _lock:
        _installed = True
    logger.info("Indeed raw capture installed", extra={
        "event_category": "initialization", "service": "JobSpy",
        "event": "indeed_raw_installed"})
    return True


def installed():
    return _installed


def get(job_id_or_key):
    """Raw fields for one job, or None. Accepts jobspy's `in-<key>` id or the bare key."""
    if not job_id_or_key:
        return None
    key = str(job_id_or_key)
    if key.startswith("in-"):
        key = key[3:]
    with _lock:
        return _raw.get(key)


def reset():
    """Test hook: drop what has been captured so far."""
    with _lock:
        _raw.clear()
