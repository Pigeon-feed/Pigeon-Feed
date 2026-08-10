"""Universal embedding: the text we build, and the BinData round-trip.

The three sweep tests that used to live here went with `embed_pending_jobs` on 2026-08-10.
Embedding is inline in `pipeline.ingest` and there is no retry sweep; what replaced those tests
is tests/unit/pipeline/test_embed_inline.py, which covers the same ground on the path that
actually runs (vector attached before the write, a failure never costing the job, and the
measured batch/thread settings).

Uses an INJECTED fake embedder (set_embedder) so tests never load the real ONNX model
or hit the network.
"""
import numpy as np
import pytest

from src.pipeline import embed


@pytest.fixture(autouse=True)
def fake_embedder():
    # deterministic 384-dim vector per text (length-seeded) so we can assert storage
    def _fake(texts):
        return [np.full(embed.EMBED_DIM, (len(t) % 7) / 10.0, dtype=np.float32) for t in texts]
    embed.set_embedder(_fake)
    yield
    embed.set_embedder(None)  # reset lazy singleton


def test_job_embed_text_joins_clean_fields():
    txt = embed.job_embed_text({"title": "Backend Engineer", "company": "Acme",
                                "category": "software engineering and development",
                                "location": "Bangalore", "job_summary": None})
    assert "Backend Engineer" in txt and "Acme" in txt and "Bangalore" in txt
    assert "None" not in txt  # None fields skipped


def test_bindata_roundtrip():
    v = np.array([0.1, -0.2, 0.3], dtype=np.float32)
    b = embed.to_bindata(v)
    assert isinstance(b, (bytes, bytearray)) or hasattr(b, "as_vector")
    back = embed.from_bindata(b)
    assert [round(x, 3) for x in back] == [0.1, -0.2, 0.3]
