"""
Tests for per-user API keys (roadmap Phase 5).

Covers the store (issue/verify/revoke/isolation/hashing) and the HTTP surface,
plus the MCP bearer path accepting `sk_sl_...` keys without OAuth.
"""

import json
import sqlite3

import pytest

from mcp_server import api_keys


@pytest.fixture()
def store(tmp_path, monkeypatch):
    db = tmp_path / "mcp_oauth.db"
    monkeypatch.setattr(api_keys, "db_path", lambda: str(db), raising=False)
    api_keys.reset_schema_cache()
    yield {"db": db, "keys": api_keys}
    api_keys.reset_schema_cache()


# ── Store ──────────────────────────────────────────────────────────────────


def test_issue_and_verify(store):
    issued = store["keys"].issue_key("uid-1", label="CI")
    assert issued.key.startswith("sk_sl_")
    ctx = store["keys"].verify_key(issued.key)
    assert ctx is not None
    assert ctx.uid == "uid-1"
    assert "sightline:read" in ctx.scopes


def test_plaintext_is_never_stored(store):
    issued = store["keys"].issue_key("uid-1")
    conn = sqlite3.connect(str(store["db"]))
    row = conn.execute("SELECT key_hash, key_prefix FROM api_keys").fetchone()
    conn.close()
    assert issued.key not in row[0]
    assert row[0] == api_keys._hash(issued.key)
    assert issued.key.startswith(row[1])


def test_unknown_and_malformed_keys_rejected(store):
    assert store["keys"].verify_key("sk_sl_not-a-real-key") is None
    assert store["keys"].verify_key("") is None
    assert store["keys"].verify_key("Bearer something") is None


def test_revocation_is_immediate(store):
    issued = store["keys"].issue_key("uid-1")
    assert store["keys"].revoke_key("uid-1", issued.key_id) is True
    assert store["keys"].verify_key(issued.key) is None
    # Revoking twice / someone else's key is a no-op.
    assert store["keys"].revoke_key("uid-1", issued.key_id) is False
    assert store["keys"].revoke_key("uid-2", issued.key_id) is False


def test_keys_are_per_user(store):
    a = store["keys"].issue_key("uid-a")
    b = store["keys"].issue_key("uid-b")
    assert store["keys"].verify_key(a.key).uid == "uid-a"
    assert store["keys"].verify_key(b.key).uid == "uid-b"
    assert store["keys"].list_keys("uid-a")[0]["prefix"] == a.prefix
    assert len(store["keys"].list_keys("uid-b")) == 1


def test_key_limit_enforced(store, monkeypatch):
    monkeypatch.setattr(api_keys, "MAX_ACTIVE_KEYS", 2)
    store["keys"].issue_key("uid-1")
    store["keys"].issue_key("uid-1")
    with pytest.raises(ValueError):
        store["keys"].issue_key("uid-1")


def test_scopes_are_validated(store):
    issued = store["keys"].issue_key("uid-1", scopes=["sightline:read", "bogus"])
    assert issued.scopes == ("sightline:read",)
    # No valid scope -> default read.
    assert store["keys"].issue_key("uid-1", scopes=["nope"]).scopes == ("sightline:read",)


def test_reserved_scope_is_not_issuable(store):
    """sightline:write is reserved for future write tools: never self-issuable."""
    assert store["keys"].issue_key("uid-1", scopes=["sightline:write"]).scopes == ("sightline:read",)
    # A mixed request silently drops the reserved scope.
    assert store["keys"].issue_key("uid-1", scopes=["sightline:read", "sightline:write"]).scopes == ("sightline:read",)
    assert "sightline:write" not in store["keys"].ISSUABLE_SCOPES


def test_list_and_revoke_via_http(store, monkeypatch):
    import server

    server.app.config["TESTING"] = True
    client = server.app.test_client()
    created = client.post("/api/keys", json={"label": "laptop"})
    assert created.status_code == 201, created.data
    assert created.headers["Cache-Control"] == "no-store"
    body = created.get_json()
    key = body["key"]
    assert body["usage"]["endpoint"] == "/mcp"

    listing = client.get("/api/keys")
    assert listing.headers["Cache-Control"] == "no-store"
    listed = listing.get_json()["keys"]
    assert len(listed) == 1
    assert listed[0]["label"] == "laptop"
    assert key not in json.dumps(listed)  # secret never leaves creation response

    revoked = client.delete(f"/api/keys/{body['id']}")
    assert revoked.status_code == 200
    assert store["keys"].verify_key(key) is None


def test_profile_panel_and_connect_guide_are_wired():
    """The guide must lead to a panel that exists on the app page."""
    import server

    server.app.config["TESTING"] = True
    client = server.app.test_client()
    app_page = client.get("/app").get_data(as_text=True)
    assert 'id="profile-dialog"' in app_page
    assert 'id="profile-open"' in app_page
    assert "data-profile-open" in app_page
    assert "/static/profile.js" in app_page
    assert 'href="/app#profile"' in client.get("/connect").get_data(as_text=True)


def test_scopes_endpoint(store):
    import server

    server.app.config["TESTING"] = True
    client = server.app.test_client()
    scopes = client.get("/api/keys/scopes").get_json()["scopes"]
    assert any(s["id"] == "sightline:read" for s in scopes)


# ── MCP bearer path ────────────────────────────────────────────────────────


def test_mcp_accepts_api_key(store, monkeypatch):
    import asyncio

    import httpx

    from mcp_server.app import create_app
    from mcp_server.settings import Settings

    issued = store["keys"].issue_key("uid-key")

    settings = Settings(dev_mode=False, public_base_url="https://sightline.test")
    app = create_app(settings)
    inner = app.inner_asgi_app()
    transport = httpx.ASGITransport(app=app.streamable_http_app())
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {issued.key}",
    }

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
                return await client.post(
                    "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
                )

    response = asyncio.run(go())
    assert response.status_code == 200, response.text
    assert "get_quota_status" in response.text


def test_mcp_rejects_revoked_api_key(store):
    import asyncio

    import httpx

    from mcp_server.app import create_app
    from mcp_server.settings import Settings

    issued = store["keys"].issue_key("uid-key")
    store["keys"].revoke_key("uid-key", issued.key_id)

    app = create_app(Settings(dev_mode=False, public_base_url="https://sightline.test"))
    inner = app.inner_asgi_app()
    transport = httpx.ASGITransport(app=app.streamable_http_app())

    async def go():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
                return await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                        "Authorization": f"Bearer {issued.key}",
                    },
                )

    assert asyncio.run(go()).status_code == 401
