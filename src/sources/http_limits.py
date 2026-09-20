"""Shared response-size guard for clients that have already buffered a response object."""
from __future__ import annotations

# A24: one ordinary buffered response gets one quarter of the 32 MiB process-wide decoded
# budget.  Unpageable large providers must stream instead of raising this number.
MAX_BUFFERED_RESPONSE_BYTES = 8 * 1024 * 1024


class ResponseTooLarge(ValueError):
    pass


def _note(amount):
    try:
        from src.dispatch.request_gate import note_decoded_bytes
        note_decoded_bytes(amount)
    except ImportError:
        pass


def read_curl_bounded(response, limit=MAX_BUFFERED_RESPONSE_BYTES, chunk_size=64 * 1024):
    """Read a curl_cffi streaming response without allowing its client to pre-buffer it."""
    headers = getattr(response, "headers", {}) or {}
    declared = headers.get("Content-Length") or headers.get("content-length")
    try:
        if declared is not None and int(declared) > limit:
            raise ResponseTooLarge(f"declared response exceeds {limit} bytes")
    except (TypeError, ValueError):
        if str(declared or "").isdigit():
            raise
    chunks, total = [], 0
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        for chunk in iterator(chunk_size=chunk_size):
            if not chunk:
                continue
            total += len(chunk)
            if total > limit:
                raise ResponseTooLarge(f"response exceeds {limit} bytes")
            _note(len(chunk))
            chunks.append(bytes(chunk))
        return b"".join(chunks)
    content = getattr(response, "content", b"")
    body = bytes(content or b"")
    if len(body) > limit:
        raise ResponseTooLarge(f"response exceeds {limit} bytes")
    _note(len(body))
    return body


def ensure_bounded(response, limit=MAX_BUFFERED_RESPONSE_BYTES):
    headers = getattr(response, "headers", {}) or {}
    declared = headers.get("Content-Length") or headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except (TypeError, ValueError):
            declared_size = None
        if declared_size is not None and declared_size > limit:
            raise ResponseTooLarge(f"declared response exceeds {limit} bytes")
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) > limit:
        raise ResponseTooLarge(f"response exceeds {limit} bytes")
    if isinstance(content, (bytes, bytearray)):
        _note(len(content))
    text = getattr(response, "text", None)
    if isinstance(text, str) and not isinstance(content, (bytes, bytearray)):
        size = len(text.encode("utf-8", "replace"))
        if size > limit:
            raise ResponseTooLarge(f"decoded response exceeds {limit} bytes")
        _note(size)
    return response
