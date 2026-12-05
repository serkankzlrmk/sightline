"""Tests for the classified FTS client result used by the A04 run ledger."""

from __future__ import annotations

import httpx
import pytest

from reliefweb_api.fts_client import FTSClient


class _Response:
    def __init__(self, status_code: int, payload=None, headers=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, params=None):  # noqa: ARG002 — test double
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def _client(transport):
    client = FTSClient()
    client._rate_limit = lambda: None
    client._client = transport
    return client


def test_success_result_carries_page_metadata():
    transport = _Transport([_Response(200, {"data": [{"id": 1}, {"id": 2}], "status": "ok"})])
    result = _client(transport).get_plans(2026, limit=2)

    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["plan_count"] == 2
    assert result["limit"] == 2
    assert result["page"] == 1
    assert result["may_be_truncated"] is True
    assert result["error_class"] == ""


def test_rate_limit_result_is_classified_with_retry_after():
    transport = _Transport([_Response(429, {"status": "error"}, headers={"Retry-After": "7"}, text="slow down")])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["status_code"] == 429
    assert result["error_class"] == "rate_limit"
    assert result["retry_after"] == 7.0


@pytest.mark.parametrize(
    ("status_code", "error_class"),
    [(500, "server"), (503, "server"), (404, "client"), (400, "client")],
)
def test_http_errors_are_classified(status_code: int, error_class: str):
    transport = _Transport([_Response(status_code, {"status": "error"}, text="boom")])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["error_class"] == error_class


def test_timeout_exception_is_classified():
    transport = _Transport([httpx.TimeoutException("timed out")])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["error_class"] == "timeout"


def test_parse_error_is_classified():
    transport = _Transport([_Response(200, ValueError("bad json"))])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["error_class"] == "parse"


def test_failures_are_not_cached():
    transport = _Transport(
        [
            _Response(500, {"status": "error"}, text="boom"),
            _Response(200, {"data": [{"id": 1}], "status": "ok"}),
        ]
    )
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)

    assert first["ok"] is False
    assert second["ok"] is True  # an error must never poison the TTL cache
    assert transport.calls == 2


def test_success_is_cached():
    transport = _Transport([_Response(200, {"data": [{"id": 1}], "status": "ok"})])
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)

    assert first["ok"] is True and second["ok"] is True
    assert transport.calls == 1
