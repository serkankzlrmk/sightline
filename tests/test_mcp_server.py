"""
Tests for the MCP service skeleton (T2): ASGI app, transport, dev-quota tool.

The FastMCP session manager needs an ASGI lifespan, so each test drives the
inner Starlette app's lifespan explicitly — the same thing uvicorn does in
production, just without a socket.
"""

import asyncio
import json

import httpx

from mcp_server.app import create_app
from mcp_server.settings import Settings

MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _init_payload():
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    }


def _sse_json(text: str):
    """Extract the JSON payload from a streamable-HTTP SSE response."""
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return json.loads(text)


def _run(coro):
    return asyncio.run(coro)


def _client_case(settings=None):
    # Dev mode now refuses the default token at startup (fail-closed), so the
    # fixtures must pass an explicit non-default dev token.
    settings = settings or Settings(dev_mode=True, dev_token="test-dev-token")
    app = create_app(settings)
    inner = app.inner_asgi_app()
    transport = httpx.ASGITransport(app=app.streamable_http_app())
    return settings, inner, transport


# ── Settings ───────────────────────────────────────────────────────────────


def test_dev_mode_refuses_default_token():
    """Fail-closed: MCP_DEV_MODE=1 with the default dev token must not start."""
    import pytest

    with pytest.raises(ValueError, match="MCP_DEV_TOKEN"):
        Settings(dev_mode=True, dev_token="dev-token")
    with pytest.raises(ValueError, match="MCP_DEV_TOKEN"):
        Settings(dev_mode=True, dev_token="")
    # An explicit non-default token boots.
    assert Settings(dev_mode=True, dev_token="custom-secret").dev_mode is True


def test_settings_derives_well_known_urls(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.test/")
    s = Settings()
    assert s.resource_metadata_url == "https://example.test/.well-known/oauth-protected-resource"
    assert s.authorization_server_url == "https://example.test/.well-known/oauth-authorization-server"
    assert s.mcp_url == "https://example.test/mcp"


def test_settings_defaults_are_safe():
    s = Settings()
    assert s.dev_mode is False, "dev mode must never default on"
    assert s.path == "/mcp"
    assert "sightlinehumanitarian.com" in s.allowed_hosts


# ── Health / origin guard ──────────────────────────────────────────────────


def test_healthz():
    settings, inner, transport = _client_case()

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as c:
                r = await c.get("/healthz")
                assert r.status_code == 200
                body = r.json()
                assert body["status"] == "ok"
                assert body["service"] == "sightline-mcp"
                assert body["dev_mode"] is True
                assert body["path"] == "/mcp"

    _run(go())


def test_unknown_origin_rejected():
    settings, inner, transport = _client_case()

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as c:
                r = await c.post("/mcp", json=_init_payload(), headers={**MCP_HEADERS, "Origin": "https://evil.test"})
                assert r.status_code == 403
                assert "origin" in r.text

    _run(go())


def test_allowed_origin_passes():
    settings, inner, transport = _client_case()

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as c:
                r = await c.post(
                    "/mcp",
                    json=_init_payload(),
                    headers={**MCP_HEADERS, "Origin": "https://claude.ai"},
                )
                assert r.status_code == 200

    _run(go())


# ── Streamable HTTP handshake ──────────────────────────────────────────────


def test_initialize_and_tools_list():
    settings, inner, transport = _client_case()

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as c:
                init = await c.post("/mcp", json=_init_payload(), headers=MCP_HEADERS)
                assert init.status_code == 200
                payload = _sse_json(init.text)
                assert payload["result"]["serverInfo"]["name"] == "Sightline Humanitarian"
                assert "2025-06-18" in payload["result"]["protocolVersion"]

                tools = await c.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers=MCP_HEADERS,
                )
                assert tools.status_code == 200
                names = [t["name"] for t in _sse_json(tools.text)["result"]["tools"]]
                assert "get_quota_status" in names

    _run(go())


def test_tool_call_returns_json():
    settings, inner, transport = _client_case()

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as c:
                r = await c.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "get_quota_status", "arguments": {}},
                    },
                    headers=MCP_HEADERS,
                )
                assert r.status_code == 200
                result = _sse_json(r.text)["result"]
                text = result["content"][0]["text"]
                body = json.loads(text)
                assert body["ok"] is True
                assert body["tier"] == "free"
                assert body["quota"]["index"]["limit"] == 500
                assert body["byok_active"] is False

    _run(go())


def test_tool_schemas_are_valid_for_llms():
    """Every registered tool must carry a description and an input schema."""
    settings, inner, transport = _client_case()

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as c:
                r = await c.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
                    headers=MCP_HEADERS,
                )
                for tool in _sse_json(r.text)["result"]["tools"]:
                    assert tool.get("description"), tool["name"]
                    assert isinstance(tool.get("inputSchema"), dict)

    _run(go())
