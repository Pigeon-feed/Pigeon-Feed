"""Deployment contract for hosted role semantics."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]


def test_feed_dependency_graph_has_no_local_embedding_runtime():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8").casefold()
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").casefold()
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8").casefold()
    for text in (pyproject, requirements, lock):
        assert "fastembed" not in text
        assert "onnxruntime" not in text


def test_delivery_payload_contains_bounded_evidence_not_a_vector():
    source = (ROOT / "src" / "delivery" / "bot_client.py").read_text(encoding="utf-8")
    assert "role_evidence_text" in source
    assert "embedding_b64" not in source
