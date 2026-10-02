"""OCI Object Storage uploads for the listing archive and the listing-memory backup.

Auth is Instance Principals, the same as the Vault load in `src/config.py`: no key material on
disk. The box's dynamic group needs a policy on the bucket, for example

    Allow dynamic-group <feed-dg> to manage objects in compartment <c>
      where target.bucket.name = '<OCI_BUCKET_NAME>'

(`manage objects` covers OBJECT_CREATE and OBJECT_OVERWRITE; an upload that is retried after a
lost response overwrites its own object, and multipart uploads need both.)

Choices, from the OCI SDK and Object Storage docs:
  * One client for the process. The instance-principal signer refreshes its own security token,
    so it is built once and reused; a failed build is retried on the next call.
  * Small files go up as bytes with `content_md5`. Bytes make the SDK's default retry
    (DEFAULT_RETRY_STRATEGY: 8 attempts, exponential backoff, applied to PutObject when no
    strategy is given) safe to repeat, and the MD5 makes the service reject a corrupted body
    instead of storing it.
  * Files above MULTIPART_THRESHOLD_BYTES (a busy source's 8-hour archive file, the SQLite
    backup) use UploadManager, which reads the file from disk instead of holding it in memory
    (the server has 1 GB of RAM). The SDK rewinds the file for a retry. Above 128 MiB it
    switches to multipart and uploads one part at a time (one OCPU: no parallel parts).
  * Object names are deterministic, so a retried upload overwrites the same object -- an
    upload is idempotent and a crash between "uploaded" and "deleted locally" is harmless.

Uploading raises on failure. Callers own the fail-open decision (keep the local file and retry).
"""
from __future__ import annotations

import base64
import hashlib
import os
import threading

from src.config import Config, logger

MULTIPART_THRESHOLD_BYTES = 8 * 1024 * 1024       # the largest file read whole into memory
_TIMEOUT = (10.0, 120.0)            # (connect, read) seconds

_lock = threading.Lock()
_client = None
_namespace = None


class ObjectStorageUnavailable(RuntimeError):
    """No bucket configured, development mode, or the client could not be built."""


def configured() -> bool:
    return bool(getattr(Config, "OCI_BUCKET_NAME", "")) and os.getenv("DEVELOPMENT_MODE") != "1"


def _client_and_namespace():
    global _client, _namespace
    if not configured():
        raise ObjectStorageUnavailable("object storage not configured")
    with _lock:
        if _client is None:
            import oci
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
            client = oci.object_storage.ObjectStorageClient(
                config={}, signer=signer, timeout=_TIMEOUT)
            namespace = (getattr(Config, "OCI_OBJECT_NAMESPACE", "")
                         or client.get_namespace().data)
            _client, _namespace = client, namespace
            logger.info("Object storage client ready", extra={
                "event": "object_storage_ready", "service": "ObjectStorage",
                "bucket": Config.OCI_BUCKET_NAME})
        return _client, _namespace


def reset_client():
    """Forget the cached client (after an auth failure, so the next call rebuilds it)."""
    global _client, _namespace
    with _lock:
        _client, _namespace = None, None


def upload_file(path, object_name, *, content_type="application/octet-stream", metadata=None):
    """Upload `path` as `object_name`. Raises on any failure; returns the object name."""
    client, namespace = _client_and_namespace()
    bucket = Config.OCI_BUCKET_NAME
    meta = {str(k): str(v) for k, v in (metadata or {}).items()}
    size = os.path.getsize(path)
    try:
        if size <= MULTIPART_THRESHOLD_BYTES:
            with open(path, "rb") as handle:
                body = handle.read()
            md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
            client.put_object(namespace, bucket, object_name, body,
                              content_md5=md5, content_type=content_type, opc_meta=meta)
        else:
            from oci.object_storage import UploadManager
            UploadManager(client, allow_parallel_uploads=False).upload_file(
                namespace, bucket, object_name, path,
                content_type=content_type, metadata=meta)
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status in (401, 403):
            # Expired or revoked principal: rebuild the signer on the next call.
            reset_client()
        raise
    return object_name
