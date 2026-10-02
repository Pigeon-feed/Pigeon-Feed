"""OCI Object Storage uploads: single-part with Content-MD5, multipart above the threshold,
client rebuilt after an auth failure, never used in development mode or without a bucket."""
import base64
import hashlib

import pytest

from src import object_storage
from src.config import Config


class FakeClient:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def put_object(self, namespace, bucket, name, body, **kwargs):
        if self.error:
            raise self.error
        self.calls.append((namespace, bucket, name, body, kwargs))


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(Config, "OCI_BUCKET_NAME", "pigeon-feed-bucket", raising=False)
    monkeypatch.delenv("DEVELOPMENT_MODE", raising=False)
    monkeypatch.setattr(object_storage, "_client", fake)
    monkeypatch.setattr(object_storage, "_namespace", "ns1")
    return fake


def test_not_configured_without_bucket_or_in_development(monkeypatch):
    monkeypatch.setattr(Config, "OCI_BUCKET_NAME", "", raising=False)
    assert object_storage.configured() is False
    monkeypatch.setattr(Config, "OCI_BUCKET_NAME", "b", raising=False)
    monkeypatch.setenv("DEVELOPMENT_MODE", "1")
    assert object_storage.configured() is False
    with pytest.raises(object_storage.ObjectStorageUnavailable):
        object_storage.upload_file(__file__, "x")


def test_small_file_goes_up_as_bytes_with_content_md5(client, tmp_path):
    path = tmp_path / "a.jsonl.gz"
    path.write_bytes(b"payload")
    object_storage.upload_file(path, "archive/v1/a.jsonl.gz", content_type="application/gzip",
                               metadata={"record-version": 1})
    namespace, bucket, name, body, kwargs = client.calls[0]
    assert (namespace, bucket, name, body) == (
        "ns1", "pigeon-feed-bucket", "archive/v1/a.jsonl.gz", b"payload")
    assert kwargs["content_md5"] == base64.b64encode(hashlib.md5(b"payload").digest()).decode()
    assert kwargs["content_type"] == "application/gzip"
    assert kwargs["opc_meta"] == {"record-version": "1"}


def test_large_file_uses_the_multipart_upload_manager(client, tmp_path, monkeypatch, mocker):
    monkeypatch.setattr(object_storage, "MULTIPART_THRESHOLD_BYTES", 4)
    manager = mocker.patch("oci.object_storage.UploadManager")
    path = tmp_path / "big.db.gz"
    path.write_bytes(b"0123456789")
    object_storage.upload_file(path, "backups/x.db.gz", content_type="application/gzip")
    manager.assert_called_once_with(client, allow_parallel_uploads=False)
    manager.return_value.upload_file.assert_called_once()
    assert client.calls == []


def test_auth_failure_forgets_the_client_so_the_signer_is_rebuilt(client, tmp_path):
    error = RuntimeError("unauthorized")
    error.status = 401
    client.error = error
    path = tmp_path / "a"
    path.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        object_storage.upload_file(path, "a")
    assert object_storage._client is None


def test_other_failures_keep_the_client(client, tmp_path):
    client.error = RuntimeError("503")
    path = tmp_path / "a"
    path.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        object_storage.upload_file(path, "a")
    assert object_storage._client is client
