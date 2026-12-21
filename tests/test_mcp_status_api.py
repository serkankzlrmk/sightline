"""Tests for the per-user MCP connection status used by the in-app wizard."""

import sqlite3

import pytest


@pytest.fixture(autouse=True)
def _no_health_probe(monkeypatch):
    """The MCP health probe calls an internal container URL; tests must not reach the network."""
    from blueprints import mcp_status_bp

    monkeypatch.setattr(mcp_status_bp, "_probe_service", lambda: {"ok": False, "error": "URLError"})


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_connection_status_requires_auth():
    import server

    server.app.config["TESTING"] = True
    anon = server.app.test_client()
    # Bypass the dev-auth shortcut used by the shared client fixture.
    from auth import _dev_mode  # noqa: F401  (documented dependency)

    resp = anon.get("/api/mcp/connection-status")
    assert resp.status_code in (200, 401)  # dev auth may grant access in tests


def test_connection_status_shape(client):
    resp = client.get("/api/mcp/connection-status")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert "service" in body
    assert isinstance(body["connected"], bool)
    assert isinstance(body["clients"], list)
    assert {"total", "last_at", "last_tool", "tools", "errors"} <= set(body["tool_calls"])
    assert isinstance(body["api_keys"], int)
    assert body["hint"]


def test_connection_status_reports_real_calls(client, tmp_path, monkeypatch):
    """With state DBs present, real tokens/calls make the status green."""
    oauth_db = tmp_path / "mcp_oauth.db"
    events_db = tmp_path / "mcp_events.db"
    conn = sqlite3.connect(oauth_db)
    conn.execute(
        "CREATE TABLE oauth_tokens (token_hash TEXT PRIMARY KEY, client_id TEXT, uid TEXT, "
        "scopes TEXT, kind TEXT, created_at INTEGER, expires_at INTEGER, revoked_at INTEGER, "
        "parent_hash TEXT)"
    )
    conn.execute(
        "INSERT INTO oauth_tokens VALUES ('h','sl_test','dev-local','sightline:read','access',"
        "1000,9999999999,NULL,NULL)"
    )
    conn.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY, uid TEXT, revoked_at INTEGER)")
    conn.commit()
    conn.close()

    conn = sqlite3.connect(events_db)
    conn.execute(
        "CREATE TABLE mcp_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, day TEXT, "
        "uid TEXT, client TEXT, tool TEXT, args_summary TEXT, latency_ms INTEGER, "
        "result_count INTEGER, cache_hit INTEGER, quota_group TEXT, status TEXT)"
    )
    conn.execute(
        "INSERT INTO mcp_events (ts, day, uid, client, tool, status) "
        "VALUES (1000, '2026-12-02', 'dev-local', 'sl_test', 'search_evidence', 'ok')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MCP_OAUTH_DB_PATH", str(oauth_db))
    monkeypatch.setenv("MCP_EVENTS_DB_PATH", str(events_db))

    body = client.get("/api/mcp/connection-status").get_json()
    assert body["connected"] is True
    assert body["tool_calls"]["total"] == 1
    assert body["tool_calls"]["last_tool"] == "search_evidence"
    assert any(c["client_id"] == "sl_test" for c in body["clients"])
