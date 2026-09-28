import pytest

from src.dispatch.request_gate import DecodedBudgetExceeded, request_scope
from src.sources.http_limits import ResponseTooLarge, ensure_bounded, read_curl_bounded


class _Response:
    def __init__(self, content=b"", headers=None):
        self.content = content
        self.text = ""
        self.headers = headers or {}


class _StreamingResponse:
    headers = {}

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.read = 0

    def iter_content(self, chunk_size=None):
        for chunk in self.chunks:
            self.read += len(chunk)
            yield chunk


def test_declared_oversize_is_rejected_without_parsing_body():
    with pytest.raises(ResponseTooLarge):
        ensure_bounded(_Response(headers={"Content-Length": "101"}), limit=100)


def test_actual_oversize_is_rejected_when_header_is_missing():
    with pytest.raises(ResponseTooLarge):
        ensure_bounded(_Response(content=b"x" * 101), limit=100)


def test_small_response_passes():
    response = _Response(content=b"{}")
    assert ensure_bounded(response, limit=100) is response


def test_streaming_reader_stops_before_retaining_an_oversized_body():
    response = _StreamingResponse([b"a" * 40, b"b" * 40, b"c" * 40])
    with pytest.raises(ResponseTooLarge):
        read_curl_bounded(response, limit=70, chunk_size=40)
    assert response.read == 80, "the final chunk is observed but the full body is never read"


def test_one_unit_budget_accumulates_across_multiple_responses():
    callback_calls = []
    with request_scope(lambda: callback_calls.append(True), first_already_admitted=False,
                       decoded_limit=7):
        assert ensure_bounded(_Response(content=b"1234"), limit=100)
        with pytest.raises(DecodedBudgetExceeded):
            ensure_bounded(_Response(content=b"5678"), limit=100)
    assert callback_calls == [], "byte accounting must not consume a request token"
