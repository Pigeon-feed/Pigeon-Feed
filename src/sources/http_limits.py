"""Shared response-size guard for clients that have already buffered a response object."""
from __future__ import annotations

MAX_BUFFERED_RESPONSE_BYTES = 32 * 1024 * 1024


class ResponseTooLarge(ValueError):
    pass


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
    text = getattr(response, "text", None)
    if isinstance(text, str) and len(text.encode("utf-8", "replace")) > limit:
        raise ResponseTooLarge(f"decoded response exceeds {limit} bytes")
    return response
