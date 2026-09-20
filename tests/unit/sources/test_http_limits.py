import pytest

from src.sources.http_limits import ResponseTooLarge, ensure_bounded


class _Response:
    def __init__(self, content=b"", headers=None):
        self.content = content
        self.text = ""
        self.headers = headers or {}


def test_declared_oversize_is_rejected_without_parsing_body():
    with pytest.raises(ResponseTooLarge):
        ensure_bounded(_Response(headers={"Content-Length": "101"}), limit=100)


def test_actual_oversize_is_rejected_when_header_is_missing():
    with pytest.raises(ResponseTooLarge):
        ensure_bounded(_Response(content=b"x" * 101), limit=100)


def test_small_response_passes():
    response = _Response(content=b"{}")
    assert ensure_bounded(response, limit=100) is response
