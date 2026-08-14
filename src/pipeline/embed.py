"""Universal embedding (Phase 2 L0) — embed every job locally + store the vector in
MongoDB as BinData.

Design decisions (see .plan/specs/2026-07-10-phase2-filter-design.md):
  - LOCAL model, no API: 384-dim via fastembed's ONNX build (~4x less RAM than PyTorch
    sentence-transformers, faster on the 1GB ARM box). The model NAME lives in
    Config.EMBEDDING_MODEL, not here -- the bot writes the other half of every
    comparison and must use the identical model.
  - Vectors live in Mongo as BSON BinData float32 (~1.5 KB, 3x smaller than a raw
    array). No Qdrant — the instant-push match is in-app cosine (bot side), not ANN.
  - INLINE, and the only path. `pipeline.ingest` calls `embed_schemas_inline` between the
    ledger dedup and the write, so a row reaches Mongo already carrying its vector.

WHY THERE IS NO SWEEP ANY MORE (2026-08-10)
-------------------------------------------
Until 2026-08-09 this was a 3-minute sweep over `embedding_status='pending'`. On 2026-08-09 the
work moved inline and the sweep was kept as a 15-minute retry. On 2026-08-10 the retry was
deleted too, because it could not do the job it appeared to do.

Follow what a repaired vector is actually worth. The bot reads the vector out of the shared
`jobs` collection at the moment it SCORES a job, which happens once, when the feed pushes it.
`delivered` is then set and the job is never pushed again. So a vector written after that push
arrives after the only moment it could have mattered -- the user has already received (or not
received) the job, ranked without it. A sweep therefore repaired the DATA and never the OUTCOME,
while reading like a safety net.

What replaced it is making the failure not happen:
  - `preload()` at startup, so an unloadable model is one loud boot failure rather than a quiet
    per-tick one;
  - `MAX_EMBED_CHARS`, so a source-controlled `job_summary` cannot make one row unbounded;
  - one in-process retry, which covers the transient case for ~20 ms;
  - and if it still fails: the row is marked `failed` (not `pending` -- nothing is coming),
    an admin alert fires, and the job ships anyway with no vector.

That last point is the rule that outranks the rest: **a failure must never delay or drop the
job.** A job scored on experience and location alone still reaches the user. The cost of having
no sweep is honest and narrow -- such a row keeps no vector for its whole 10-day life, which
affects later corpus search and click-personalisation, not the delivery that already happened.
Observed rate of this: 0 rows on both clusters.

The heavy fastembed import is lazy so importing this module is cheap and unit tests can inject a
fake embedder; `preload()` is what makes the load happen at a chosen moment instead of a random
one.
"""
import numpy as np
from bson.binary import Binary, BinaryVectorDtype

from src.config import Config, logger

# Switched from sentence-transformers/all-MiniLM-L6-v2 on 2026-08-09. MiniLM is the popular
# default because it was the 2021 standard and it is tiny -- not because it is still the best at
# this size. Measured/published, at the SAME 384 dimensions:
#
#   model                      MTEB avg   retrieval   context   on disk   docs/s
#   all-MiniLM-L6-v2              56.3       ~42.0     256 tok    92 MB     24.9
#   bge-small-en-v1.5             62.2        51.7     512 tok    69 MB      9.9
#   snowflake-arctic-embed-s       --         52.0     512 tok   133 MB     10.8
#
# Retrieval 42 -> 52 is ~+23% relative, and retrieval is the metric behind both uses this vector
# has: matching a job to what a user clicked, and search later. Chosen over arctic-embed-s, which
# wins retrieval by 0.3 but is retrieval-SPECIALISED -- BGE's strong all-round average is what
# click-based personalisation (clustering, similarity) actually leans on, and it is half the size.
#
# It costs nothing to take: smaller on disk, DOUBLE the context (256 tokens truncated most job
# descriptions), and the same 384 dims so nothing downstream changes. Throughput drops to ~10
# docs/s against a feed producing ~0.03/s -- roughly 330x headroom.
#
# Existing vectors are left alone deliberately: the features are not live yet and jobs age out in
# 7-10 days, so the collection converges on the new model without a backfill. Do NOT compare an
# old vector with a new one in the meantime -- different model, different space.
# Read from Config, never inlined here. The bot writes the OTHER half of every comparison (the
# user's interest_vector) and must use the identical model; a literal in this file is how the
# two drifted apart in the first place. See Config.EMBEDDING_MODEL for the full reasoning.
MODEL_NAME = Config.EMBEDDING_MODEL
EMBED_DIM = Config.EMBEDDING_DIM

# BGE is ASYMMETRIC: a passage is embedded bare, a QUERY must carry this prefix. Getting it wrong
# does not error -- it quietly loses most of the gain, which is the worst kind of bug. MiniLM was
# symmetric, so this rule is new and belongs with the model that needs it.
#
# A job posting is always a PASSAGE. The prefix is for the other side of the match: a user's
# profile or a typed search. See embed_query().
QUERY_PREFIX = Config.EMBEDDING_QUERY_PREFIX

_embedder = None


# ONNX Runtime threads, and the batch it is fed.
#
# WHY THREADS = 1. Measured 2026-08-09 inside the container at --cpus=1, embedding 512 documents:
#
#     defaults (threads=cores, batch 512)     852 MB RSS
#     threads=1                               ~254 MB RSS, and FLAT over 4x more
#
# `docker --cpus=1` is a CFS QUOTA, not a core mask: `os.cpu_count()` still reported 16 inside a
# one-core container, so ORT started 16 inference threads, each with its own memory arena, all
# contending for one core's worth of quota. More threads bought no speed and 16 arenas of RAM.
#
# WHY BATCH = 1. This was 16 until 2026-08-09, on the assumption that a smaller batch was purely
# a memory concession that cost throughput. Both halves of that turned out to be wrong. Measured
# on 128 real job texts, VERIFIED single-core affinity, one ONNX thread, 5 interleaved
# repetitions, min of each; RSS in a fresh process per batch size:
#
#     batch   jobs/s   peak RSS
#         1     48.6     256 MB      <- fastest
#         2     48.0     255 MB
#         4     45.5     256 MB
#         8     41.6     256 MB
#        16     36.9     276 MB      <- the old setting
#        32     32.1     330 MB
#        64     27.1     435 MB
#
# Monotonic on both axes: on ONE core a bigger batch is slower AND heavier. Batching pays off
# when there are parallel compute units to fill; with a single thread there are none, and every
# sequence in a batch is padded to the longest one in it -- our job texts run 84 to 263 chars, so
# a batch of 16 spends a third of its compute on padding. The arena also never returns pages, so
# the largest batch ever seen becomes permanent resident memory.
#
# 48.6 jobs/s means the worst burst ever recorded on either cluster (901 jobs written in one
# minute, prod, 2026-08-02) embeds in ~19 seconds idle, ~56 s while a source tick is also running.
#
# NO LOCK. An earlier version of this file serialised embedding behind a mutex, on the assumption
# that concurrent inference would grow the arena. Measured, 3 threads x 300 jobs on one core:
# concurrent 18.6 s / 255 MB, serialised 18.7 s / 255 MB -- identical. With batch=1 each inference
# is too small for concurrency to cost anything, so the lock bought nothing and its waiters held a
# blocking-pool worker for up to a minute. Do not reintroduce it without a measurement.
_ORT_THREADS = 1
_EMBED_BATCH = 1

# Hard ceiling on the text handed to the tokenizer.
#
# This is what makes inline embedding effectively unfailable rather than merely unlikely to fail.
# `job_summary` is source-controlled and unbounded -- a board that returns a whole HTML page in
# that field would otherwise make one row cost seconds of tokenization and arbitrary memory, on
# the ingest path, where there is no sweep behind it any more.
#
# 2000 chars is comfortably past the point where it matters: bge-small's context is 512 tokens
# (~2000 chars) so the model TRUNCATES there regardless. Cutting here changes no vector we would
# otherwise have produced -- it only removes the unbounded cost of tokenizing text the model was
# always going to discard.
MAX_EMBED_CHARS = 2000

# How many rows in a row may fail before we stop trying this batch.
#
# Per-row embedding isolates a POISON ROW: one job whose text somehow breaks the tokenizer costs
# one vector instead of the whole tick's. But the same loop, faced with a model that is simply
# down, would attempt every row twice -- 1,802 doomed calls for a 901-job tick, holding a
# blocking-pool worker throughout, and turning a quality problem into an availability one.
#
# A short run of CONSECUTIVE failures is what separates the two: a bad row is surrounded by good
# ones, a dead model fails everything. Three is enough to tell them apart and cheap enough to
# spend (6 attempts) when it is the model.
_MAX_CONSECUTIVE_FAILURES = 3


def _get_embedder():
    """Singleton fastembed model. Normally already warm -- see `preload`."""
    global _embedder
    if _embedder is None:
        from fastembed import TextEmbedding
        _embedder = TextEmbedding(model_name=MODEL_NAME, threads=_ORT_THREADS)
        logger.info("Embedding model loaded", extra={
            "service": "Embedder", "event_category": "model_loading", "model": MODEL_NAME})
    return _embedder


def preload():
    """Load and exercise the model at STARTUP, before any source tick can run.

    Embedding is on the ingest path and has no sweep behind it, so the one failure that could
    affect every job at once -- the model not being loadable (absent weights, no network on a
    cold start, a bad cache) -- must surface once, loudly, at boot, instead of once per tick
    inside a source run where it reads as "that source is broken".

    Returns True if the model is usable. Never raises: a feed that cannot embed must still
    fetch and deliver, just without the semantic signal.
    """
    try:
        v = embed_texts(["warmup"])
        ok = bool(v) and len(v[0]) == EMBED_DIM
        if not ok:
            logger.error("Embedding preload returned an unusable vector", extra={
                "event": "embed_preload_failed", "service": "Embedder",
                "event_category": "model_loading", "model": MODEL_NAME,
                "dim": len(v[0]) if v else 0, "expected_dim": EMBED_DIM})
            return False
        logger.info("Embedding model preloaded", extra={
            "event": "embed_preload_ok", "service": "Embedder",
            "event_category": "model_loading", "model": MODEL_NAME, "dim": EMBED_DIM})
        return True
    except Exception as e:
        logger.exception("Embedding preload FAILED -- jobs will ship without a semantic signal",
                         extra={"event": "embed_preload_failed", "service": "Embedder",
                                "event_category": "model_loading", "model": MODEL_NAME,
                                "error_type": type(e).__name__})
        return False


def set_embedder(fn):
    """Test/override hook: fn(list[str]) -> iterable of vectors."""
    global _embedder
    _embedder = fn


def embed_texts(texts):
    """Embed texts -> list of float32 numpy vectors. Sequential, one at a time.

    `batch_size` is passed explicitly because fastembed's own default is 256, which is the
    slowest and heaviest setting we measured (see _EMBED_BATCH). A test double injected through
    `set_embedder` takes a plain list, so the keyword is only used on the real model.

    Texts are truncated to MAX_EMBED_CHARS, which is what bounds the cost of one row.
    """
    texts = [(t or "")[:MAX_EMBED_CHARS] for t in texts]
    if not texts:
        return []
    model = _get_embedder()
    if hasattr(model, "embed"):
        raw = model.embed(texts, batch_size=_EMBED_BATCH)
    else:
        raw = model(texts)
    return [np.asarray(v, dtype=np.float32) for v in raw]


def embed_query(text):
    """Embed the SEARCH SIDE of a match -- a user's profile or a typed query.

    Jobs are passages and go through `embed_texts` bare. This one adds BGE's query prefix, which
    is not optional: the model was trained asymmetrically, and embedding a query as if it were a
    passage still returns a perfectly valid-looking 384-dim vector that simply matches worse.
    There is no error to catch, so the only protection is calling the right function.
    """
    return embed_texts([QUERY_PREFIX + (text or "")])[0]


def to_bindata(vec) -> Binary:
    """float32 vector -> BSON BinData (compact vector storage)."""
    arr = np.asarray(vec, dtype=np.float32)
    return Binary.from_vector(arr.tolist(), BinaryVectorDtype.FLOAT32)


def from_bindata(b):
    """BinData -> list[float] (for in-app cosine on the bot side / tests)."""
    if b is None:
        return None
    return list(b.as_vector().data) if isinstance(b, Binary) else list(b)


_EMBED_FIELDS = ("title", "company", "category", "location", "job_summary")


def job_embed_text(doc) -> str:
    """The text we embed for a job: clean, matching-relevant fields only.
    (Tech-stack + salary excluded per the Phase-2 signal decision.)

    Accepts a Mongo dict (the sweep) OR a JobSchema (the inline path), because the two now
    produce the SAME string for the same job. If they diverged, a row embedded inline and the
    same row embedded by the retry sweep would land in different places in the vector space.
    """
    if isinstance(doc, dict):
        parts = [doc.get(f) for f in _EMBED_FIELDS]
    else:
        parts = [getattr(doc, f, None) for f in _EMBED_FIELDS]
    return " · ".join(p for p in parts if p)


def embed_schemas_inline(schemas) -> dict:
    """Embed jobs ON the ingest path, BEFORE they are written to Mongo.

    This is the ONLY path to a vector. There is no sweep behind it -- see the module docstring
    for why re-embedding later cannot help the job it was meant to help.

    Two failure rules, and they pull in opposite directions on purpose:

      * **A failure must never cost us the job, and must never delay it.** The row is written
        either way and pushed either way. A job that reaches the user scored on experience and
        location alone is worth far more than a job that never arrives.
      * **A failure must never be quiet.** With no sweep, a row that fails here keeps no vector
        for its whole life, so the count is returned to the caller, marked on the row as
        `embedding_status="failed"`, and alerted on.

    ONE JOB PER CALL. Every other stage of the pipeline already works this way -- classify, scam
    and build run in a per-row loop with a per-row `except` that counts the bad row and carries
    on, and the write uses `ordered=False` so one rejected document does not stop the rest.
    Embedding was the only stage without that isolation: it handed the whole tick to the model in
    a single call, so a raise on row 500 of 901 discarded the 499 vectors already computed, the
    retry hit the same row again, and all 901 shipped with no vector.

    It costs NOTHING to fix, because the model was ALREADY doing one text per forward pass
    (`_EMBED_BATCH = 1`). The only thing that was ever shared across rows was the failure.
    Measured on one verified core, 128 real job texts, 5 reps, min of each: one call over the
    whole list 46.9 jobs/s, one call per row 47.4 jobs/s -- per-row is 1.1% FASTER, i.e. the
    difference is noise. A 901-job burst is 19.2 s either way.

    Each row retries ONCE (~20 ms) to cover a momentary blip, and `_MAX_CONSECUTIVE_FAILURES`
    stops the loop when the model itself is down -- see below.

    Returns {embedded, failed}.
    """
    schemas = [s for s in (schemas or []) if s is not None]
    if not schemas:
        return {"embedded": 0, "failed": 0}

    # Only embed rows that need it, and only rows with something to embed. A schema with no text
    # would otherwise get whatever vector the model returns for "" -- a real-looking vector,
    # identical on every empty row, that means nothing.
    todo = [(s, job_embed_text(s)) for s in schemas
            if getattr(s, "embedding_status", "pending") != "done"]
    todo = [(s, t) for s, t in todo if t]
    if not todo:
        return {"embedded": 0, "failed": 0}

    embedded, failed, consecutive, gave_up = 0, 0, 0, False
    for i, (s, text) in enumerate(todo):
        if gave_up:
            s.embedding_status = "failed"
            failed += 1
            continue
        vec = _embed_one(text)
        if vec is None:
            s.embedding_status = "failed"
            failed += 1
            consecutive += 1
            # Per-row isolation is for a POISON ROW. A model that is simply down would otherwise
            # make a 901-job tick pay 1,802 doomed attempts, holding a blocking-pool worker for
            # the whole time -- turning a quality problem into an availability one. A short run
            # of consecutive failures is the signal that it is the model and not the row, so
            # abandon the rest immediately instead of proving it 900 more times.
            if consecutive >= _MAX_CONSECUTIVE_FAILURES:
                gave_up = True
                logger.error("Embedding looks down; abandoning the rest of this batch", extra={
                    "event": "embed_inline_gave_up", "service": "Embedder",
                    "event_category": "vector_storage",
                    "after_rows": i + 1, "remaining": len(todo) - i - 1})
            continue
        consecutive = 0
        try:
            s.embedding = to_bindata(vec)
            s.embedding_status = "done"
            embedded += 1
        except Exception:
            s.embedding_status = "failed"
            failed += 1
            logger.exception("Inline embedding: could not attach vector", extra={
                "event": "embed_attach_failed", "service": "Embedder",
                "event_category": "vector_storage"})

    if failed:
        logger.warning("Rows written with no vector", extra={
            "event": "embed_inline_failed", "service": "Embedder",
            "event_category": "vector_storage", "embedded": embedded, "failed": failed,
            "model_down": gave_up})
        _alert_embedding_failed(failed, model_down=gave_up)
    return {"embedded": embedded, "failed": failed}


def _embed_one(text):
    """One row -> one vector, or None. Never raises, so the caller's loop cannot be broken by it.

    The retry is here, per row, rather than around the batch. Around the batch it re-ran every
    good row to get back to the bad one; here it only re-runs the row that actually failed.
    """
    for attempt in (1, 2):
        try:
            return embed_texts([text])[0]
        except Exception as e:
            if attempt == 1:
                continue        # transient: retry immediately, no log for a blip we recovered
            logger.warning("Embedding failed for one row after a retry", extra={
                "event": "embed_row_failed", "service": "Embedder",
                "event_category": "vector_storage", "error_type": type(e).__name__,
                "error": str(e)[:200]})
    return None


def _alert_embedding_failed(rows: int, model_down: bool = False) -> None:
    """Tell a human. With no sweep, these rows never get a vector, so this is the only signal.

    Imported here rather than at module scope: the notifier pulls in the bot client, and this
    module is imported by the pipeline on every ingest.
    """
    try:
        from src import metrics
        metrics.embed_failures_total.inc(rows)
    except Exception:
        pass
    # The two cases need different responses, so say which one it is. One poison row is a data
    # problem to look at when convenient; the model being down is losing the semantic signal on
    # everything until someone intervenes.
    if model_down:
        detail = (f"The embedding model appears to be DOWN. {rows} job(s) in this batch were "
                  f"written with NO vector, and every job will keep shipping without one until "
                  f"this is fixed.")
        action = "Check the Embedder logs and the model cache on the box, then restart the feed."
    else:
        detail = (f"{rows} job(s) failed to embed and were written with NO vector. The rest of "
                  f"the batch embedded normally, so this looks like the job text, not the model.")
        action = "Check the Embedder logs for the failing row; no restart needed."
    try:
        from src.notifier.admin_alerts import try_admin_alert
        try_admin_alert(lambda c: c.send_api_critical_alert(
            "Embedding failed on the ingest path",
            detail + " There is no retry sweep, so these rows never get a vector. They were "
                     "delivered anyway, scored on experience and location only.",
            action))
    except Exception:
        logger.exception("Could not send the embedding-failure alert",
                         extra={"service": "Embedder"})
