"""Immediate push: ingest hands a batch over, a dedicated thread POSTs it.

WHY THIS EXISTS
---------------
Delivery was a 15-minute poll. A job written one second after a tick waited the full quarter
hour before anyone looked at it, and because every scheduled job except the source ticks had
APScheduler's default 1-second misfire grace, a tick that could not be dispatched immediately
was DROPPED rather than deferred -- losing that whole window.

Nothing about the work justified the wait. The founder's rule is the right one: once a job has
everything it needs, nothing should hold it.

WHY A THREAD AND NOT AN INLINE CALL
-----------------------------------
Embedding went inline because it is CPU, bounded, and local: ~19 s for the largest burst ever
recorded, inside a 120-second tick. **Delivery is none of those.** It is network, remote, and
unbounded -- 901 jobs against a bot that may be slow or restarting. Doing it inline would hold
one of the 5 blocking-pool workers for minutes and stall the source tick behind it.

So `pipeline.ingest` drops the batch on a queue and returns. This thread owns the waiting.

DURABILITY
----------
The queue is in memory and is lost on restart. That is fine, and deliberate: `jobs.delivered`
is still `False` in Mongo for anything not confirmed, so the retry sweep picks it up. The push
is an OPTIMISATION over the sweep, not a replacement for it -- which is what lets it be
lossy-but-fast without violating R6.
"""
import queue
import threading
from typing import List, Optional

from src.config import Config, logger, run_context
from src import metrics
from src.delivery.bot_client import BotClient, job_payload


# Bounded on purpose. If the bot is down and the feed keeps ingesting, an unbounded queue turns
# a delivery outage into a feed OOM. At the bound we drop from the queue -- never from Mongo --
# and the rows stay `delivered=False` for the retry sweep, so nothing is actually lost.
_MAX_QUEUED_BATCHES = 64


class DeliveryPusher:
    """A single background thread draining a queue of batches."""

    def __init__(self, client: Optional[BotClient] = None, db=None):
        self._q: "queue.Queue[List[dict]]" = queue.Queue(maxsize=_MAX_QUEUED_BATCHES)
        self._client = client
        self._db = db
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._stats_lock = threading.Lock()
        self._stats = {
            "batches": 0,
            "posted": 0,
            "accepted": 0,
            "accepted_async": 0,
            "deferred": 0,
            "matched": 0,
            "enqueued": 0,
            "bot_failed": 0,
            "not_accepted": 0,
        }

    # --- producer side (called from the ingest path) ---

    def submit(self, docs: List[dict]) -> bool:
        """Hand a batch over. Returns False if it was dropped (queue full).

        NEVER blocks: this runs on the source tick's thread, and blocking here would reintroduce
        exactly the coupling the thread exists to remove.
        """
        if not docs or not getattr(Config, "DELIVERY_ENABLED", False):
            return False
        payloads = [job_payload(d) for d in docs]
        try:
            self._q.put_nowait(payloads)
            return True
        except queue.Full:
            # Not a data-loss event: these rows are still `delivered=False` in Mongo and the
            # retry sweep will find them. It IS a signal that the bot is not keeping up.
            logger.warning("Delivery push queue full; batch left for the retry sweep", extra={
                "event": "push_queue_full", "service": "Delivery", "jobs": len(payloads)})
            metrics.errors_total.labels("Delivery", "push_queue_full").inc()
            return False

    # --- consumer side ---

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="delivery-pusher", daemon=True)
        self._thread.start()
        logger.info("Delivery pusher started", extra={
            "event": "pusher_started", "service": "Delivery"})

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        client = self._client or BotClient()
        db = self._db
        while not self._stop.is_set():
            try:
                batch = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                # One POST per chunk: a large ingest batch in one request outlived the 60 s
                # client timeout while the bot was still accepting it (see
                # DELIVERY_POST_BATCH_SIZE). A failed chunk leaves only its own rows for the
                # retry sweep.
                size = max(1, int(getattr(Config, "DELIVERY_POST_BATCH_SIZE", 100)))
                for start in range(0, len(batch), size):
                    payloads = batch[start:start + size]
                    try:
                        self._deliver(client, db, payloads)
                    except Exception:
                        with self._stats_lock:
                            self._stats["batches"] += 1
                            self._stats["posted"] += len(payloads)
                            self._stats["not_accepted"] += len(payloads)
                        logger.exception("Delivery push failed", extra={
                            "event": "push_failed", "service": "Delivery"})
            finally:
                self._q.task_done()

    def _deliver(self, client, db, payloads: List[dict]) -> None:
        with run_context("delivery_push"):
            ok, body = client.post_job_alerts(payloads)
            ids = [p["id"] for p in payloads if p.get("id")]
            accepted = []
            deferred = []
            if ok and ids and db is not None:
                # HTTP 200 only says the endpoint answered.  Intake protocol v2 names the
                # jobs whose matching decision actually completed.  Never infer acceptance
                # as "everything except failed": an asynchronous matcher can legitimately
                # defer a job, and marking that row delivered would permanently remove it
                # from the retry sweep before any user decision existed.
                body = body or {}
                declared = body.get("accepted_ids")
                if body.get("intake_protocol") == 2 and isinstance(declared, list):
                    accepted_set = {str(j) for j in declared if j is not None}
                    accepted = [j for j in ids if str(j) in accepted_set]
                    deferred_set = {str(j) for j in (body.get("deferred_ids") or [])
                                    if j is not None}
                    deferred = [j for j in ids if str(j) in deferred_set]
                else:
                    logger.warning("Bot response lacked explicit intake acknowledgement", extra={
                        "event": "intake_protocol_missing", "service": "Delivery",
                        "jobs": len(payloads)})
                if accepted:
                    from datetime import datetime, timezone
                    db.jobs.update_many({"_id": {"$in": accepted}},
                                        {"$set": {"delivered": True,
                                                  "delivered_at": datetime.now(timezone.utc)}})
            # Count what was ACCEPTED, not the batch size. The rows the bot rejected stay
            # `delivered=false` and are re-sent by the sweep, so counting them as delivered
            # made the metric disagree with the database it is meant to describe -- the same
            # kind of optimism as B9, one layer up.
            # `accepted` is empty when we never got far enough to compute it (no ids in the
            # batch, or no db handle). In that case a 200 still means the bot took the batch.
            n_ok = len(accepted) if accepted else (len(payloads) if ok and not ids else 0)
            body = body or {}
            with self._stats_lock:
                self._stats["batches"] += 1
                self._stats["posted"] += len(payloads)
                self._stats["accepted"] += n_ok
                self._stats["accepted_async"] += int(body.get("accepted_async") or 0)
                self._stats["deferred"] += len(deferred)
                self._stats["matched"] += int(body.get("matched") or 0)
                self._stats["enqueued"] += int(body.get("enqueued") or 0)
                self._stats["bot_failed"] += int(body.get("failed") or 0)
                self._stats["not_accepted"] += len(payloads) - n_ok
            if n_ok:
                metrics.jobs_delivered.labels("delivered").inc(n_ok)
            if len(payloads) - n_ok:
                metrics.jobs_delivered.labels("failed").inc(len(payloads) - n_ok)
            logger.info("Delivery batch pushed", extra={
                "event": "delivery_batch_pushed", "service": "Delivery",
                "jobs": len(payloads), "outcome": "ok" if ok else "error",
                # The bot's own counts, so the feed logs what actually happened rather than
                # "we sent it and got a 200" (B9: the delivered count was ~9x optimistic).
                "matched": (body or {}).get("matched"),
                "enqueued": (body or {}).get("enqueued"),
                "accepted_async": (body or {}).get("accepted_async"),
                "matching_status": (body or {}).get("matching_status"),
                "deferred": len(deferred),
                "bot_failed": (body or {}).get("failed")})

    # --- introspection ---

    def qsize(self) -> int:
        return self._q.qsize()

    def stats(self) -> dict:
        """Process-lifetime delivery outcome counters for diagnostics and manual E2E runs."""
        with self._stats_lock:
            return dict(self._stats)


# Process-wide instance. The pipeline hands batches to this; main.py starts the thread.
_pusher: Optional[DeliveryPusher] = None


def get_pusher() -> DeliveryPusher:
    global _pusher
    if _pusher is None:
        from src.database.db import Database
        _pusher = DeliveryPusher(db=Database())
    return _pusher


def set_pusher(p: Optional[DeliveryPusher]) -> None:
    """Test hook."""
    global _pusher
    _pusher = p


def submit(docs: List[dict]) -> bool:
    """Module-level convenience used by the pipeline. Never raises: a delivery problem must
    not fail an ingest that has already written its rows."""
    try:
        return get_pusher().submit(docs)
    except Exception:
        logger.exception("Could not submit a batch for delivery", extra={
            "event": "push_submit_failed", "service": "Delivery"})
        return False
