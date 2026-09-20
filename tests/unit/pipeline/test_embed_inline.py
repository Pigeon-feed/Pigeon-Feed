"""The feed no longer performs local semantic inference."""
from datetime import datetime, timezone
from types import SimpleNamespace

from src.pipeline import pipeline


class _DB:
    def __init__(self):
        self.rows = []

    def dedup_and_ledger(self, schemas, now=None):
        return list(schemas), 0

    def add_jobs(self, schemas, per_platform=None):
        self.rows.extend(schemas)
        return len(schemas)

    @staticmethod
    def _dump_model(value):
        return value.model_dump(by_alias=True)


def _raw():
    return SimpleNamespace(
        url="https://example.test/job", title="Backend Engineer", company="Acme",
        location="Bangalore", experience="", job_type="Full-time", extra="",
        source="greenhouse.io", source_tag="greenhouse.io",
        published=datetime.now(timezone.utc), role_evidence_raw="Build APIs.",
        role_evidence_source="greenhouse.io", role_evidence_kind="description",
        role_evidence_pending=False, detail_pending=False,
    )


def test_ingest_writes_and_pushes_without_a_local_vector(monkeypatch):
    submitted = []
    monkeypatch.setattr("src.delivery.pusher.submit", lambda docs: submitted.extend(docs))
    db = _DB()
    stats = pipeline.ingest([_raw()], db=db)
    assert stats["written"] == 1
    assert "embedded" not in stats and "embed_failed" not in stats
    dumped = db.rows[0].model_dump()
    assert "embedding" not in dumped
    assert "embedding_status" not in dumped
    assert len(submitted) == 1
    assert submitted[0]["role_evidence_text"] == "Build APIs."


def test_pipeline_source_does_not_import_the_retired_embedder():
    from pathlib import Path
    source = Path(pipeline.__file__).read_text(encoding="utf-8")
    assert "embed_schemas_inline" not in source
    assert "src.pipeline.embed" not in source


def test_existing_url_noop_is_not_pushed_again(monkeypatch):
    submitted = []
    monkeypatch.setattr("src.delivery.pusher.submit", lambda docs: submitted.extend(docs))

    class ExistingDB(_DB):
        def add_jobs(self, schemas, per_platform=None, inserted_ids=None):
            return 0

    stats = pipeline.ingest([_raw()], db=ExistingDB())
    assert stats["written"] == 0
    assert stats["pushed"] == 0
    assert submitted == []


def test_pending_linkedin_detail_obeys_delivery_grace_instead_of_inline_push(monkeypatch):
    submitted = []
    monkeypatch.setattr("src.delivery.pusher.submit", lambda docs: submitted.extend(docs))
    raw = _raw()
    raw.detail_pending = True
    stats = pipeline.ingest([raw], db=_DB())
    assert stats["written"] == 1
    assert stats["pushed"] == 0
    assert submitted == []
