"""Universal embedding (Phase 2 L0) — embed every job locally + store the vector in
MongoDB as BinData.

Design decisions (see .plan/specs/2026-07-10-phase2-filter-design.md):
  - LOCAL model, no API: all-MiniLM-L6-v2 (384-dim) via fastembed's ONNX int8 build
    (~4x less RAM than PyTorch sentence-transformers, faster on the 2GB ARM box).
  - Vectors live in Mongo as BSON BinData float32 (~1.5 KB, 3x smaller than a raw
    array). No Qdrant — the instant-push match is in-app cosine (bot side), not ANN.
  - BEST-EFFORT + DECOUPLED: this runs as a sweep over embedding_status='pending'
    jobs, off the ingest write path. An embedding/DB failure never blocks a job from
    being stored (the write already happened) — it just leaves it 'pending' to retry.

The heavy fastembed import + model load are lazy (first embed call) so importing this
module is cheap and unit tests can inject a fake embedder.
"""
import numpy as np
from bson.binary import Binary, BinaryVectorDtype

from src.config import logger

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBED_DIM = 384

_embedder = None


def _get_embedder():
    """Lazy singleton fastembed model (loads ONNX weights on first use)."""
    global _embedder
    if _embedder is None:
        from fastembed import TextEmbedding
        _embedder = TextEmbedding(model_name=MODEL_NAME)
        logger.info("Embedding model loaded", extra={
            "service": "Embedder", "event_category": "model_loading", "model": MODEL_NAME})
    return _embedder


def set_embedder(fn):
    """Test/override hook: fn(list[str]) -> iterable of vectors."""
    global _embedder
    _embedder = fn


def embed_texts(texts):
    """Batch-embed texts -> list of float32 numpy vectors."""
    model = _get_embedder()
    raw = model.embed(list(texts)) if hasattr(model, "embed") else model(list(texts))
    return [np.asarray(v, dtype=np.float32) for v in raw]


def to_bindata(vec) -> Binary:
    """float32 vector -> BSON BinData (compact vector storage)."""
    arr = np.asarray(vec, dtype=np.float32)
    return Binary.from_vector(arr.tolist(), BinaryVectorDtype.FLOAT32)


def from_bindata(b):
    """BinData -> list[float] (for in-app cosine on the bot side / tests)."""
    if b is None:
        return None
    return list(b.as_vector().data) if isinstance(b, Binary) else list(b)


def job_embed_text(doc) -> str:
    """The text we embed for a job: clean, matching-relevant fields only.
    (Tech-stack + salary excluded per the Phase-2 signal decision.)"""
    parts = [doc.get("title"), doc.get("company"), doc.get("category"),
             doc.get("location"), doc.get("job_summary")]
    return " · ".join(p for p in parts if p)


def embed_pending_jobs(db, batch_limit: int = 64) -> dict:
    """Best-effort sweep: embed jobs with embedding_status='pending', store the BinData
    vector, mark 'done'. NEVER raises — embedding is enrichment, not a hard dependency.
    Returns {embedded, error?}."""
    try:
        docs = list(db.jobs.find(
            {"embedding_status": "pending"},
            {"title": 1, "company": 1, "category": 1, "location": 1, "job_summary": 1},
        ).limit(batch_limit))
        if not docs:
            return {"embedded": 0}

        vecs = embed_texts([job_embed_text(d) for d in docs])
        n = 0
        for d, v in zip(docs, vecs):
            db.jobs.update_one(
                {"_id": d["_id"]},
                {"$set": {"embedding": to_bindata(v), "embedding_status": "done"}},
            )
            n += 1
        logger.info("Embedded pending jobs", extra={
            "service": "Embedder", "event_category": "vector_storage", "embedded": n})
        return {"embedded": n}
    except Exception:
        logger.exception("embed_pending_jobs failed (best-effort)",
                         extra={"service": "Embedder", "event_category": "vector_storage"})
        return {"embedded": 0, "error": True}
