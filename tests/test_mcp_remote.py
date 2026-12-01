"""Tests for remote (HTTP) MCP servers + per-server tool allowlists."""

import pytest


@pytest.fixture()
def mcp_mod():
    import mcp_integration as m

    return m


def _clear(monkeypatch):
    for var in (
        "MCP_SERVERS_JSON",
        "MCP_ARXIV_ENABLED",
        "MCP_SEQUENTIAL_THINKING_ENABLED",
        "MCP_BRAVE_ENABLED",
        "MCP_TAVILY_ENABLED",
        "MCP_IOM_DTM_ENABLED",
        "MCP_IOM_DTM_URL",
        "MCP_UNHCR_REFUGEES_ENABLED",
        "MCP_TOOL_ALLOWLIST_IOM_DTM",
        "MCP_MAX_TOOLS_PER_SERVER",
    ):
        monkeypatch.delenv(var, raising=False)


def test_custom_remote_server_from_url(mcp_mod, monkeypatch):
    """MCP_SERVERS_JSON may declare a remote endpoint (url, no command)."""
    _clear(monkeypatch)
    monkeypatch.setenv(
        "MCP_SERVERS_JSON",
        '{"remote1": {"url": "https://example.org/mcp", "transport": "sse"}}',
    )
    servers = mcp_mod._configure_servers()
    assert servers["remote1"] == {"url": "https://example.org/mcp", "transport": "sse"}


def test_custom_server_needs_command_or_url(mcp_mod, monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("MCP_SERVERS_JSON", '{"bad": {"args": ["x"]}}')
    assert "bad" not in mcp_mod._configure_servers()


def test_builtin_iom_dtm_enabled_by_default(mcp_mod, monkeypatch):
    _clear(monkeypatch)
    servers = mcp_mod._configure_servers()
    assert servers["iom_dtm"]["url"].endswith("/mcp")
    assert servers["iom_dtm"]["transport"] == "streamable_http"


def test_builtin_iom_dtm_can_be_disabled(mcp_mod, monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("MCP_IOM_DTM_ENABLED", "false")
    assert "iom_dtm" not in mcp_mod._configure_servers()


def test_dtm_allowlist_keeps_prompt_lean(mcp_mod, monkeypatch):
    _clear(monkeypatch)
    allow = mcp_mod._server_tool_allowlist("iom_dtm")
    assert "get_current_caseload" in allow
    assert len(allow) <= 8  # server exposes 21; we keep the essentials


def test_allowlist_env_override(mcp_mod, monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("MCP_TOOL_ALLOWLIST_IOM_DTM", "get_current_caseload, list_countries")
    assert mcp_mod._server_tool_allowlist("iom_dtm") == {"get_current_caseload", "list_countries"}


def test_filter_tools_applies_allowlist(mcp_mod, monkeypatch):
    _clear(monkeypatch)

    class T:
        def __init__(self, name):
            self.name = name

    tools = [T("get_current_caseload"), T("delete_everything"), T("list_countries")]
    kept = mcp_mod._filter_tools("iom_dtm", tools)
    assert [t.name for t in kept] == ["get_current_caseload", "list_countries"]


def test_filter_tools_caps_unknown_server(mcp_mod, monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("MCP_MAX_TOOLS_PER_SERVER", "2")

    class T:
        def __init__(self, name):
            self.name = name

    tools = [T("a"), T("b"), T("c")]
    assert len(mcp_mod._filter_tools("unlisted_server", tools)) == 2
