"""Universal embedding (Phase 2 L0): text build, BinData round-trip, best-effort sweep.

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


class _FakeJobs:
    def __init__(self, docs):
        self._docs = {d["_id"]: dict(d) for d in docs}
        self.updates = []

    def find(self, query, projection=None):
        want = query.get("embedding_status")
        out = [d for d in self._docs.values() if d.get("embedding_status") == want]
        return _FakeCursor(out)

    def update_one(self, flt, update):
        self.updates.append((flt["_id"], update["$set"]))
        self._docs[flt["_id"]].update(update["$set"])


class _FakeCursor:
    def __init__(self, docs):
        self._docs = docs
    def limit(self, n):
        return self._docs[:n]


class _FakeDB:
    def __init__(self, docs):
        self.jobs = _FakeJobs(docs)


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


def test_embed_pending_stores_bindata_and_marks_done():
    db = _FakeDB([
        {"_id": "a", "title": "Backend Engineer", "company": "Acme", "embedding_status": "pending"},
        {"_id": "b", "title": "Data Scientist", "company": "Beta", "embedding_status": "pending"},
        {"_id": "c", "title": "Done One", "embedding_status": "done"},
    ])
    res = embed.embed_pending_jobs(db, batch_limit=64)
    assert res["embedded"] == 2
    updated = dict(db.jobs.updates)
    assert set(updated) == {"a", "b"}                       # only pending ones
    for _id, setdoc in db.jobs.updates:
        assert setdoc["embedding_status"] == "done"
        assert embed.from_bindata(setdoc["embedding"]) is not None
        assert len(embed.from_bindata(setdoc["embedding"])) == embed.EMBED_DIM


def test_embed_pending_empty_is_noop():
    db = _FakeDB([{"_id": "c", "embedding_status": "done"}])
    assert embed.embed_pending_jobs(db)["embedded"] == 0


def test_embed_pending_is_best_effort_on_embedder_failure():
    def _boom(texts):
        raise RuntimeError("model exploded")
    embed.set_embedder(_boom)
    db = _FakeDB([{"_id": "a", "title": "X", "embedding_status": "pending"}])
    res = embed.embed_pending_jobs(db)          # must NOT raise
    assert res.get("error") is True
    assert db.jobs.updates == []                # nothing marked done -> retried next sweep
