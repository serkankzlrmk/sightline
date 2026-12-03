"""
Tests for the MCP OAuth 2.1 server (T3).

The FastMCP session manager runs once per app instance, so every test performs
its whole HTTP sequence inside one ASGI lifespan — the same lifecycle uvicorn
drives in production. State lives in a temp DB; no network.
"""

import asyncio
import base64
import hashlib
import secrets
from urllib.parse import urlencode

import httpx
import pytest

from mcp_server import oauth
from mcp_server import oauth_store as store
from mcp_server.app import create_app
from mcp_server.settings import Settings

MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"


# ── Harness ────────────────────────────────────────────────────────────────


@pytest.fixture()
def oauth_env(tmp_path, monkeypatch):
    db = tmp_path / "mcp_oauth.db"
    monkeypatch.setattr(store, "db_path", lambda: str(db), raising=False)
    store.reset_schema_cache()
    oauth.reset_dcr_rate_limit()  # the in-memory DCR limiter is process-global
    yield store
    store.reset_schema_cache()
    oauth.reset_dcr_rate_limit()


def _settings(**kw):
    base = {"dev_mode": False, "public_base_url": "https://sightline.test"}
    base.update(kw)
    return Settings(**base)


def _run(settings, steps):
    """Run `steps(client)` inside one lifespan-scoped ASGI client."""
    app = create_app(settings or _settings())
    inner = app.inner_asgi_app()
    transport = httpx.ASGITransport(app=app.streamable_http_app())

    async def driver():
        async with inner.router.lifespan_context(inner):
            async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
                return await steps(client)

    return asyncio.run(driver())


def _pkce_pair():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


async def _register(client, redirect_uri=CLAUDE_CB):
    return await client.post(
        "/oauth/register",
        json={"client_name": "Claude", "redirect_uris": [redirect_uri]},
    )


async def _authorize(client, client_id, challenge, redirect_uri=CLAUDE_CB):
    return await client.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": "sightline:read",
        },
        follow_redirects=False,
    )


def _authorize_request_id(response):
    from urllib.parse import parse_qs, urlparse

    location = response.headers["location"]
    assert urlparse(location).path == "/app/consent"
    return parse_qs(urlparse(location).query)["req"][0]


# ── Metadata ───────────────────────────────────────────────────────────────


def test_protected_resource_metadata(oauth_env):
    r = _run(None, lambda c: c.get("/.well-known/oauth-protected-resource"))
    assert r.status_code == 200
    body = r.json()
    assert body["resource"].endswith("/mcp")
    assert body["scopes_supported"] == ["sightline:read"]
    assert body["bearer_methods_supported"] == ["header"]


def test_authorization_server_metadata(oauth_env):
    body = _run(None, lambda c: c.get("/.well-known/oauth-authorization-server")).json()
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["response_types_supported"] == ["code"]
    assert body["token_endpoint_auth_methods_supported"] == [
        "none",
        "client_secret_post",
        "client_secret_basic",
    ]
    assert body["revocation_endpoint"].endswith("/oauth/revoke")


# ── Dynamic client registration ────────────────────────────────────────────


def test_dcr_registers_allowed_callback(oauth_env):
    r = _run(None, lambda c: _register(c))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["client_id"].startswith("sl_")
    assert body["token_endpoint_auth_method"] == "none"


def test_dcr_rejects_unknown_callback(oauth_env):
    r = _run(None, lambda c: _register(c, redirect_uri="https://evil.example/cb"))
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


def test_static_client_authorize_and_token(oauth_env, monkeypatch):
    """Gemini cannot do DCR: it pastes a pre-registered client id + secret.
    The static client reaches the consent page and exchanges a code with PKCE."""
    import base64

    monkeypatch.setenv("MCP_OAUTH_STATIC_CLIENT_SECRET", "s3cret-value")
    monkeypatch.setenv("MCP_OAUTH_STATIC_CLIENT_ID", "sightline-gemini")
    monkeypatch.setenv("MCP_OAUTH_STATIC_REDIRECT_HOSTS", "googleusercontent.com,google.com")

    def run(client):
        q = urlencode(
            {
                "response_type": "code",
                "client_id": "sightline-gemini",
                "redirect_uri": "https://oauth-redirect.googleusercontent.com/r/sightline",
                "code_challenge": "challenge123",
                "code_challenge_method": "S256",
                "state": "st",
            }
        )
        return client.get(f"/oauth/authorize?{q}", follow_redirects=False)

    r = _run(None, run)
    assert r.status_code == 302
    assert "/app/consent?req=" in r.headers["location"]

    # Wrong host must be rejected for the static client.
    def bad_host(client):
        q = urlencode(
            {
                "response_type": "code",
                "client_id": "sightline-gemini",
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": "challenge123",
                "code_challenge_method": "S256",
            }
        )
        return client.get(f"/oauth/authorize?{q}", follow_redirects=False)

    assert _run(None, bad_host).status_code == 400

    # Token endpoint: wrong secret rejected, correct secret accepted (Basic auth).
    def token_exchange(client, secret, basic=False):
        if basic:
            raw = base64.b64encode(f"sightline-gemini:{secret}".encode()).decode()
            headers = {"Authorization": f"Basic {raw}"}
            data = {"grant_type": "authorization_code", "code": "nope", "redirect_uri": "x", "code_verifier": "v"}
        else:
            headers = {}
            data = {
                "grant_type": "authorization_code",
                "client_id": "sightline-gemini",
                "client_secret": secret,
                "code": "nope",
                "redirect_uri": "x",
                "code_verifier": "v",
            }
        return client.post("/oauth/token", data=data, headers=headers)

    assert _run(None, lambda c: token_exchange(c, "wrong")).status_code == 401
    # Correct secret passes authentication and then fails on the bogus code.
    ok = _run(None, lambda c: token_exchange(c, "s3cret-value"))
    assert ok.status_code == 400  # invalid_grant, not invalid_client
    assert "invalid_grant" in ok.text


def test_dcr_accepts_chatgpt_and_claude_hosts(oauth_env):
    """ChatGPT/Claude callback paths change between releases; hosts are allowlisted."""
    for uri in (
        "https://chatgpt.com/connector/oauth/abc123",
        "https://chat.openai.com/aip/g-xyz/oauth/callback",
        "https://claude.ai/api/mcp/auth_callback",
    ):
        r = _run(None, lambda c, u=uri: _register(c, redirect_uri=u))
        assert r.status_code == 201, (uri, r.text)


def test_dcr_still_rejects_foreign_hosts(oauth_env):
    r = _run(None, lambda c: _register(c, redirect_uri="https://evil.example/cb"))
    assert r.status_code == 400


def test_dcr_requires_https(oauth_env):
    r = _run(None, lambda c: _register(c, redirect_uri="http://claude.ai/api/mcp/auth_callback"))
    assert r.status_code == 400


def test_dcr_rate_limits_per_ip(oauth_env, monkeypatch):
    """DCR is unauthenticated: after N registrations in the window, 429."""
    monkeypatch.setattr(oauth, "DCR_RATE_LIMIT", 2)

    r1 = _run(None, lambda c: _register(c))
    r2 = _run(None, lambda c: _register(c))
    r3 = _run(None, lambda c: _register(c))
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r3.status_code == 429
    assert r3.json()["error"] == "rate_limited"


def test_stale_dcr_clients_are_purged_before_cap(oauth_env, monkeypatch):
    """The client cap cannot be exhausted: unused old clients are purged first."""
    import sqlite3

    monkeypatch.setattr(store, "MAX_CLIENTS", 2)
    old = store.register_client("Old", [CLAUDE_CB]).client_id
    kept = store.register_client("Fresh", [CLAUDE_CB]).client_id
    # Backdate the first client: older than 30 days and no live tokens.
    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE oauth_clients SET created_at = ? WHERE client_id = ?", (store.now() - 60 * 60 * 24 * 31, old))
    conn.commit()
    conn.close()

    third = store.register_client("Third", [CLAUDE_CB])
    assert third.client_id
    assert store.get_client(old) is None
    assert store.get_client(kept) is not None


# ── Authorize ──────────────────────────────────────────────────────────────


def test_authorize_redirects_to_consent_with_request_id(oauth_env):
    async def steps(client):
        reg = await _register(client)
        client_id = reg.json()["client_id"]
        _, challenge = _pkce_pair()
        return await _authorize(client, client_id, challenge)

    r = _run(None, steps)
    assert r.status_code == 302
    request_id = _authorize_request_id(r)
    assert oauth_env.get_request(request_id) is not None


def test_authorize_requires_pkce(oauth_env):
    async def steps(client):
        reg = await _register(client)
        return await client.get(
            "/oauth/authorize",
            params={
                "client_id": reg.json()["client_id"],
                "redirect_uri": CLAUDE_CB,
                "response_type": "code",
            },
            follow_redirects=False,
        )

    r = _run(None, steps)
    assert r.status_code == 302
    assert "invalid_request" in r.headers["location"]


def test_authorize_rejects_unregistered_redirect(oauth_env):
    async def steps(client):
        reg = await _register(client)
        return await client.get(
            "/oauth/authorize",
            params={
                "client_id": reg.json()["client_id"],
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

    r = _run(None, steps)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


# ── Token exchange ─────────────────────────────────────────────────────────


def test_code_exchange_issues_tokens(oauth_env):
    async def steps(client):
        reg = await _register(client)
        client_id = reg.json()["client_id"]
        verifier, challenge = _pkce_pair()
        auth = await _authorize(client, client_id, challenge)
        code = oauth_env.mint_code(_authorize_request_id(auth), uid="firebase-uid-123")
        return await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": CLAUDE_CB,
                "code_verifier": verifier,
            },
        )

    r = _run(None, steps)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] <= 3600
    assert body["scope"] == "sightline:read"
    ctx = store.verify_access_token(body["access_token"])
    assert ctx is not None and ctx.uid == "firebase-uid-123"


def test_unsupported_grant_type(oauth_env):
    r = _run(
        None,
        lambda c: c.post("/oauth/token", data={"grant_type": "password", "client_id": "x"}),
    )
    assert r.status_code == 400
    assert r.json()["error"] == "unsupported_grant_type"


# ── Store-level semantics ──────────────────────────────────────────────────


def _issue_code_pair(oauth_env, uid="firebase-uid-123"):
    """Create a client + request + code through the public API surface."""
    client = store.register_client("Claude", [CLAUDE_CB])
    _, challenge = _pkce_pair()
    request_id = store.create_request(client.client_id, CLAUDE_CB, ["sightline:read"], challenge, "state")
    code = store.mint_code(request_id, uid=uid)
    return client.client_id, code, challenge


def test_code_is_single_use(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")

    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    assert pair.access_token
    with pytest.raises(store.OAuthError):
        store.exchange_code(code, client_id, CLAUDE_CB, verifier)


def test_failed_pkce_does_not_consume_code(oauth_env):
    """A wrong verifier must not burn the code (that would be a DoS vector)."""
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")

    with pytest.raises(store.OAuthError):
        store.exchange_code(code, client_id, CLAUDE_CB, "wrong-verifier")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    assert pair.access_token


def test_wrong_verifier_rejected(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    _verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    with pytest.raises(store.OAuthError) as exc:
        store.exchange_code(code, client_id, CLAUDE_CB, "wrong-verifier")
    assert exc.value.code == "invalid_grant"


def test_wrong_redirect_rejected(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    with pytest.raises(store.OAuthError):
        store.exchange_code(code, client_id, "https://claude.ai/other", verifier)


def test_expired_code_rejected(oauth_env, monkeypatch):
    import time

    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    monkeypatch.setattr(store, "now", lambda: int(time.time()) + 10_000)
    with pytest.raises(store.OAuthError):
        store.exchange_code(code, client_id, CLAUDE_CB, verifier)


def test_refresh_rotates_and_revokes_old(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)

    new_pair = store.refresh(pair.refresh_token, client_id)
    assert new_pair.refresh_token != pair.refresh_token
    with pytest.raises(store.OAuthError):
        store.refresh(pair.refresh_token, client_id)


def test_refresh_replay_revokes_family(oauth_env):
    """OAuth BCP: replaying a rotated refresh token must kill the whole family."""
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    second = store.refresh(pair.refresh_token, client_id)  # rotate once

    with pytest.raises(store.OAuthError):
        store.refresh(pair.refresh_token, client_id)  # replay of the old token

    # Every descendant of the replayed token is dead: the second-generation
    # refresh token no longer rotates and its access token no longer verifies.
    with pytest.raises(store.OAuthError):
        store.refresh(second.refresh_token, client_id)
    assert store.verify_access_token(second.access_token) is None
    assert store.verify_access_token(pair.access_token) is None


def test_code_replay_revokes_family(oauth_env):
    """OAuth BCP: replaying a used authorization code revokes its token family."""
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    assert store.verify_access_token(pair.access_token) is not None

    with pytest.raises(store.OAuthError):
        store.exchange_code(code, client_id, CLAUDE_CB, verifier)

    # Tokens issued from the first exchange share the refresh chain parented to
    # the code hash; the replay must have revoked all of them.
    assert store.verify_access_token(pair.access_token) is None
    with pytest.raises(store.OAuthError):
        store.refresh(pair.refresh_token, client_id)


def test_purge_expired_rows_clears_dead_rows(oauth_env, monkeypatch):
    """Lazy housekeeping deletes expired requests/codes and grace-expired tokens."""
    import time as _time

    monkeypatch.setattr(store, "PURGE_INTERVAL_S", 0)
    monkeypatch.setattr(store, "PURGE_GRACE_S", 0)
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    store.revoke(pair.refresh_token)
    monkeypatch.setattr(store, "now", lambda: int(_time.time()) + 10_000)

    store._LAST_PURGE = 0.0
    store._purge_expired_rows()

    conn = store._connect()
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM oauth_requests").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM oauth_codes").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM oauth_tokens").fetchone()["c"] == 0
    finally:
        conn.close()


def test_refresh_rejects_other_client(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    with pytest.raises(store.OAuthError):
        store.refresh(pair.refresh_token, "some-other-client")


def test_revoke_kills_access_and_children(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)

    assert store.verify_access_token(pair.access_token) is not None
    assert store.revoke(pair.refresh_token) is True
    assert store.verify_access_token(pair.access_token) is None
    with pytest.raises(store.OAuthError):
        store.refresh(pair.refresh_token, client_id)


def test_revoke_unknown_token_is_not_an_oracle(oauth_env):
    r = _run(None, lambda c: c.post("/oauth/revoke", data={"token": "nope"}))
    assert r.status_code == 200


def test_tokens_are_stored_hashed(oauth_env):
    import sqlite3

    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)

    conn = sqlite3.connect(store.db_path())
    stored = {r[0] for r in conn.execute("SELECT token_hash FROM oauth_tokens").fetchall()}
    conn.close()
    assert pair.access_token not in stored
    assert pair.refresh_token not in stored
    assert store._hash(pair.access_token) in stored


# ── Bearer protection of /mcp ──────────────────────────────────────────────


def test_mcp_requires_bearer_and_advertises_metadata(oauth_env):
    r = _run(
        None,
        lambda c: c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=MCP_HEADERS),
    )
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert "resource_metadata=" in challenge
    assert "/.well-known/oauth-protected-resource" in challenge


def test_mcp_accepts_valid_token(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)

    r = _run(
        None,
        lambda c: c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {pair.access_token}"},
        ),
    )
    assert r.status_code == 200
    assert "get_quota_status" in r.text


def test_revoked_token_loses_access_immediately(oauth_env):
    client_id = store.register_client("Claude", [CLAUDE_CB]).client_id
    verifier, challenge = _pkce_pair()
    request_id = store.create_request(client_id, CLAUDE_CB, ["sightline:read"], challenge, None)
    code = store.mint_code(request_id, uid="u1")
    pair = store.exchange_code(code, client_id, CLAUDE_CB, verifier)
    store.revoke(pair.access_token)

    r = _run(
        None,
        lambda c: c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {pair.access_token}"},
        ),
    )
    assert r.status_code == 401
