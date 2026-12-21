"""
Tests for the dynamic MCP registry (BYOK roadmap Faz 4):

- MCP_SERVERS_JSON custom server loading (inline JSON, file path, invalid)
- reload_mcp_tools(): atomic tool-set replacement + reload hooks fired
- agent.relief_agent.resync_mcp_tools(): add new, drop stale, idempotent
- /api/admin/mcp/status + /api/admin/mcp/reload endpoints
"""

import json
import time
from unittest.mock import patch

import pytest

# ── Custom server registry ────────────────────────────────────────────────────


@pytest.fixture()
def mcp_mod():
    import mcp_integration as m

    return m


def _clear_servers_json(monkeypatch):
    monkeypatch.delenv("MCP_SERVERS_JSON", raising=False)
    for var in (
        "MCP_ARXIV_ENABLED",
        "MCP_SEQUENTIAL_THINKING_ENABLED",
        "MCP_BRAVE_ENABLED",
        "MCP_TAVILY_ENABLED",
        "MCP_IOM_DTM_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)


def test_custom_servers_inline_json(mcp_mod, monkeypatch):
    _clear_servers_json(monkeypatch)
    monkeypatch.setenv(
        "MCP_SERVERS_JSON",
        json.dumps(
            {
                "myserver": {
                    "command": "npx",
                    "args": ["-y", "my-mcp"],
                    "env": {"MY_KEY": "x"},
                },
                "bad": {"args": ["no-command"]},
            }
        ),
    )
    servers = mcp_mod._configure_servers()
    assert "myserver" in servers
    assert servers["myserver"]["command"] == "npx"
    assert servers["myserver"]["args"] == ["-y", "my-mcp"]
    assert servers["myserver"]["transport"] == "stdio"
    assert "bad" not in servers  # invalid entry skipped


def test_custom_servers_from_file(mcp_mod, monkeypatch, tmp_path):
    _clear_servers_json(monkeypatch)
    conf = tmp_path / "servers.json"
    conf.write_text(json.dumps({"fileserver": {"command": "uvx", "args": ["srv"]}}))
    monkeypatch.setenv("MCP_SERVERS_JSON", str(conf))
    servers = mcp_mod._configure_servers()
    assert servers["fileserver"]["command"] == "uvx"


def test_custom_servers_invalid_input(mcp_mod, monkeypatch):
    _clear_servers_json(monkeypatch)
    for bad in ("{not json", json.dumps(["a-list"]), ""):
        monkeypatch.setenv("MCP_SERVERS_JSON", bad)
        servers = mcp_mod._configure_servers()
        # Invalid input never creates custom entries; built-ins unaffected
        # (arxiv + sequential are on by default; brave/tavily need keys).
        # Built-ins: arxiv + sequential-thinking plus the remote keyless IOM DTM
        # endpoint (enabled by default since the core-focus pivot).
        allowed = {"arxiv", "sequential_thinking", "brave_search", "tavily", "iom_dtm"}
        assert set(servers) <= allowed
        assert set(servers) == {"arxiv", "sequential_thinking", "iom_dtm"}


def test_custom_servers_override_builtins(mcp_mod, monkeypatch):
    _clear_servers_json(monkeypatch)
    monkeypatch.setenv("MCP_ARXIV_ENABLED", "true")
    monkeypatch.setenv("MCP_SERVERS_JSON", json.dumps({"arxiv": {"command": "custom-cmd"}}))
    servers = mcp_mod._configure_servers()
    assert servers["arxiv"]["command"] == "custom-cmd"


# ── Reload: atomic swap + hooks ───────────────────────────────────────────────


class _FakeTool:
    def __init__(self, name):
        self.name = name
        self.description = f"fake {name}"
        self.args_schema = None


@pytest.fixture()
def reload_env(mcp_mod, monkeypatch):
    """Isolated reload cycle with the loader stubbed out.

    The real startup background init (started when relief_agent is imported
    elsewhere) must settle first — otherwise it can clobber the monkeypatched
    MCP_TOOLS mid-test. Freezing _mcp_initialized keeps it from re-running.
    """
    mcp_mod._mcp_ready_event.wait(timeout=30)
    with mcp_mod._mcp_lock:
        mcp_mod._mcp_initialized = True
    monkeypatch.setattr(mcp_mod, "_load_mcp_tools_async_impl", _fake_loader)
    monkeypatch.setattr(mcp_mod, "_wrap_mcp_tool_sync", lambda t: t)
    mcp_mod._RAW_TOOL_SERVERS.clear()
    mcp_mod._RELOAD_HOOKS.clear()
    monkeypatch.setattr(mcp_mod, "MCP_TOOLS", [])
    monkeypatch.setattr(mcp_mod, "MCP_TOOL_SERVERS", {})
    yield mcp_mod
    mcp_mod._RELOAD_HOOKS.clear()


FAKE_TOOLS = {"tools": [_FakeTool("fake_a"), _FakeTool("fake_b")]}


async def _fake_loader():
    return list(FAKE_TOOLS["tools"])


def test_reload_replaces_tools_and_fires_hooks(reload_env):
    m = reload_env
    fired = []

    def _hook1():
        fired.append("hook1")

    m.register_reload_hook(_hook1)
    m.register_reload_hook(_hook1)  # same object — deduped
    m.register_reload_hook("not-callable")  # ignored

    assert m.reload_mcp_tools() is True
    m._mcp_ready_event.wait(timeout=10)

    assert [t.name for t in m.MCP_TOOLS] == ["fake_a", "fake_b"]
    assert fired == ["hook1"]


def test_reload_to_empty_replaces_stale_set(reload_env, monkeypatch):
    m = reload_env
    # First load populates tools
    m.reload_mcp_tools()
    m._mcp_ready_event.wait(timeout=10)
    assert len(m.MCP_TOOLS) == 2

    # Second load yields nothing (e.g. all servers disabled)
    async def _empty():
        return []

    monkeypatch.setattr(m, "_load_mcp_tools_async_impl", _empty)
    m.reload_mcp_tools()
    m._mcp_ready_event.wait(timeout=10)
    assert m.MCP_TOOLS == []  # old tools replaced, not kept


def test_broken_hook_does_not_break_others(reload_env):
    m = reload_env
    good = []
    m.register_reload_hook(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    m.register_reload_hook(lambda: good.append("ok"))

    m.reload_mcp_tools()
    # The reload runs hooks on a background thread and the ready event may be
    # signalled by the startup path, so poll the observable effects instead of
    # asserting immediately (this was flaky under the CI scheduler).
    deadline = time.time() + 15
    while time.time() < deadline and (good != ["ok"] or len(m.MCP_TOOLS) != 2):
        time.sleep(0.05)
    assert good == ["ok"]
    assert len(m.MCP_TOOLS) == 2


# ── Agent registry resync ─────────────────────────────────────────────────────


@pytest.fixture()
def agent_mod():
    import agent.relief_agent as ra

    # Let the real startup init AND the registration thread settle — neither
    # may race the monkeypatched MCP_TOOLS mid-test.
    ra.mcp_integration._mcp_ready_event.wait(timeout=30)
    ra.mcp_startup_register_done.wait(timeout=30)
    with ra.mcp_integration._mcp_lock:
        ra.mcp_integration._mcp_initialized = True
    # Reset MCP bookkeeping between tests
    ra._mcp_tool_names.clear()
    yield ra
    ra._mcp_tool_names.clear()


def _fake(name):
    class _T:
        pass

    t = _T()
    t.name = name
    return t


def test_resync_adds_then_removes_tools(agent_mod, monkeypatch):
    ra = agent_mod

    # No model available in tests — binding must be skipped gracefully
    monkeypatch.setattr(ra, "_get_model", lambda: None)

    first = [_fake("mcp_one"), _fake("mcp_two")]
    monkeypatch.setattr(ra.mcp_integration, "MCP_TOOLS", first)
    monkeypatch.setattr(ra.mcp_integration, "MCP_TOOL_SERVERS", {"mcp_one": "srv1", "mcp_two": "srv2"})

    result = ra.resync_mcp_tools()
    assert result == {"added": 2, "removed": 0, "total_mcp": 2}
    assert "mcp_one" in ra.tools_by_name
    assert any(t.name == "mcp_two" for t in ra.all_tools)
    assert ra.TOOL_SERVER_MAP["mcp_one"] == "srv1"

    # Idempotent
    assert ra.resync_mcp_tools() == {"added": 0, "removed": 0, "total_mcp": 2}

    # Server gone: only mcp_two survives the reload
    monkeypatch.setattr(ra.mcp_integration, "MCP_TOOLS", [_fake("mcp_two")])
    monkeypatch.setattr(ra.mcp_integration, "MCP_TOOL_SERVERS", {"mcp_two": "srv2"})
    result = ra.resync_mcp_tools()
    assert result == {"added": 0, "removed": 1, "total_mcp": 1}
    assert "mcp_one" not in ra.tools_by_name
    assert all(t.name != "mcp_one" for t in ra.all_tools)
    assert "mcp_one" not in ra.TOOL_GROUP_MAP
    assert "mcp_one" not in ra.TOOL_SERVER_MAP

    # Non-MCP (native) tools must never be touched by resync
    native_before = [t for t in ra.all_tools if t.name not in ra._mcp_tool_names]
    monkeypatch.setattr(ra.mcp_integration, "MCP_TOOLS", [])
    monkeypatch.setattr(ra.mcp_integration, "MCP_TOOL_SERVERS", {})
    ra.resync_mcp_tools()
    native_after = [t for t in ra.all_tools if t.name not in ra._mcp_tool_names]
    assert len(native_before) == len(native_after)


# ── Admin endpoints ───────────────────────────────────────────────────────────


def test_admin_mcp_status_and_reload(client, monkeypatch):
    import mcp_integration as m

    # Auth: dev bypass gives an admin user (conftest DEV_AUTH_BYPASS)
    resp = client.get("/api/admin/mcp/status")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "servers" in data and "tool_count" in data and "ready" in data

    # Reload without wait → 202 immediately
    monkeypatch.setattr(m, "reload_mcp_tools", lambda: True)
    resp = client.post("/api/admin/mcp/reload")
    assert resp.status_code == 202
    assert resp.get_json()["status"] == "reload_started"

    # Reload failure → 500
    monkeypatch.setattr(m, "reload_mcp_tools", lambda: False)
    resp = client.post("/api/admin/mcp/reload")
    assert resp.status_code == 500


def test_admin_mcp_reload_requires_admin(client, monkeypatch):
    import auth

    with patch.object(auth, "_dev_mode", return_value=False), patch.object(auth, "_api_key", return_value=""):
        resp = client.post("/api/admin/mcp/reload")
        assert resp.status_code == 401


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()
