"""Tests for agent/tool_resilience.py retry + circuit breaker."""

import pytest


class FakeTool:
    def __init__(self, name, results):
        self.name = name
        self._results = iter(results)
        self.calls = 0

    def invoke(self, args):
        self.calls += 1
        result = next(self._results)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    import agent.tool_resilience as tr

    monkeypatch.setattr(tr.time, "sleep", lambda *_: None)
    tr.reset_for_tests()
    yield
    tr.reset_for_tests()


def test_retries_transient_error_then_succeeds():
    import agent.tool_resilience as tr

    tool = FakeTool("search", ["Error: timeout after 30s", "ok result"])
    assert tr.invoke_tool(tool, {}, "search") == "ok result"
    assert tool.calls == 2


def test_no_retry_on_auth_error():
    import agent.tool_resilience as tr

    tool = FakeTool("search", ["Error: 401 Unauthorized"])
    assert "401" in tr.invoke_tool(tool, {}, "search")
    assert tool.calls == 1


def test_circuit_opens_after_consecutive_failures():
    import agent.tool_resilience as tr

    tool = FakeTool("dead", [RuntimeError("503 upstream")] * 3)
    for _ in range(3):
        tr.invoke_tool(tool, {}, "dead")
    calls_before = tool.calls
    result = tr.invoke_tool(tool, {}, "dead")
    assert "temporarily disabled" in result
    assert tool.calls == calls_before  # not called while circuit is open


def test_success_resets_failure_counter():
    import agent.tool_resilience as tr

    tool = FakeTool("flaky", [RuntimeError("timeout"), "ok", "ok"])
    assert tr.invoke_tool(tool, {}, "flaky") == "ok"
    assert tr.circuit_open("flaky") is False


def test_json_error_envelope_counts_as_error():
    from agent.tool_resilience import looks_like_tool_error

    assert looks_like_tool_error('{"error": true, "error_type": "ACLEDError", "message": "auth"}')
    assert looks_like_tool_error('{"success": false, "message": "nope"}')
    assert looks_like_tool_error("Error: boom")
    assert not looks_like_tool_error('{"success": true, "data": []}')


def test_auth_json_error_is_not_retried():
    import agent.tool_resilience as tr

    payload = '{"error": true, "error_type": "ACLEDError", "message": "ACLED auth yok"}'
    tool = FakeTool("acled", [payload])
    assert tr.invoke_tool(tool, {}, "acled") == payload
    assert tool.calls == 1


def test_nested_category_failure_in_partial_json_is_not_tool_error():
    import json

    import agent.tool_resilience as tr

    partial_overview = json.dumps(
        {
            "source": "HDX HAPI",
            "country_code": "SDN",
            "categories": {
                "refugees": {"success": True, "record_count": 10, "rows": [{"population": 1000}]},
                "conflict": {"success": False, "error": "429 rate limit exceeded"},
            },
        },
        separators=(",", ":"),
    )
    assert tr.looks_like_tool_error(partial_overview) is False

    tool = FakeTool("hdx_get_country_overview", [partial_overview])
    assert tr.invoke_tool(tool, {"country_code": "SDN"}, "hdx_get_country_overview") == partial_overview
    assert tool.calls == 1


def test_top_level_error_semantics_in_json():
    from agent.tool_resilience import looks_like_tool_error

    # Top-level success=False is always an error, even if categories exist
    assert looks_like_tool_error('{"success":false,"error":"All failed","categories":{"a":{"status":"error"}}}')
    # Top-level truthy error with no valid data/categories is an error
    assert looks_like_tool_error('{"error":"upstream timeout","data":[]}')
    assert looks_like_tool_error('{"error":"upstream timeout","categories":{}}')
    # Top-level warning/error alongside valid data or categories is NOT a full tool error
    assert not looks_like_tool_error('{"error":"partial warning","categories":{"refugees":{"record_count":5}}}')
    assert not looks_like_tool_error('{"error":"partial warning","data":[{"id":1}]}')
    # Non-JSON error strings still detected
    assert looks_like_tool_error("Error: 503 upstream unavailable")
    assert not looks_like_tool_error("Sudan humanitarian update: 42% funded")


def test_open_circuit_serves_stored_totals_when_available(monkeypatch):
    import agent.tool_resilience as tr
    from sightline_read import local_first

    tool = FakeTool("hdx_get_idps", [RuntimeError("HTTP 401 unauthorized")] * 5)
    for _ in range(tr._CIRCUIT_THRESHOLD):
        tr.invoke_tool(tool, {"country_code": "SDN"}, "hdx_get_idps")
    assert tr.circuit_open("hdx_get_idps")

    monkeypatch.setattr(local_first, "unavailable_fallback", lambda name, args: '{"served_from":"local"}')
    calls = tool.calls
    assert tr.invoke_tool(tool, {"country_code": "SDN"}, "hdx_get_idps") == '{"served_from":"local"}'
    assert tool.calls == calls

    monkeypatch.setattr(local_first, "unavailable_fallback", lambda name, args: None)
    assert "temporarily disabled" in tr.invoke_tool(tool, {"country_code": "SDN"}, "hdx_get_idps")
