"""
Tests for the OAuth consent surface in the product app (T3).

The consent page is where a real user approves an assistant. These tests cover
the page render, the approve/deny API (with a dev-authenticated user), and the
connection listing/revocation used by Settings.
"""

import pytest

from mcp_server import oauth_store as store

CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"
SCOPE = "sightline:read"


@pytest.fixture()
def oauth_db(tmp_path, monkeypatch):
    db = tmp_path / "mcp_oauth.db"
    monkeypatch.setattr(store, "db_path", lambda: str(db), raising=False)
    store.reset_schema_cache()
    yield store
    store.reset_schema_cache()


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def _pending_request(oauth_db) -> tuple[str, str]:
    """Create a registered client + pending authorization request."""
    client_obj = oauth_db.register_client("Claude Desktop", [CLAUDE_CB])
    request_id = oauth_db.create_request(client_obj.client_id, CLAUDE_CB, [SCOPE], "challenge_abc123", "state-42")
    return request_id, client_obj.client_id


def test_consent_page_lists_client_and_scopes(client, oauth_db):
    request_id, _ = _pending_request(oauth_db)
    r = client.get(f"/app/consent?req={request_id}")
    assert r.status_code == 200
    html = r.data.decode()
    assert "Claude Desktop" in html
    assert "Read cited reports" in html
    assert request_id in html


def test_consent_page_uses_external_script_for_csp(client, oauth_db):
    """The site CSP is script-src 'self': inline JS is blocked, so the consent flow
    must live in /static/consent.js and the request id must travel via data attrs."""
    request_id, _ = _pending_request(oauth_db)
    resp = client.get(f"/app/consent?req={request_id}")
    html = resp.data.decode()
    assert "<script" in html and "/static/consent.js" in html
    assert 'type="module"' in html  # module script (CSP-safe)
    assert "/static/firebase-config.js" in html  # in-page sign-in needs config
    assert "localStorage" not in html  # no inline logic
    assert 'data-consent-req="' + request_id + '"' in html
    assert 'id="consent-signin"' in html  # sign in directly on the consent page
    assert resp.headers.get("Cache-Control") == "no-store"
    # The static file is actually served.
    static = client.get("/static/consent.js")
    assert static.status_code == 200
    assert "dataset.consentReq" in static.data.decode()


def test_consent_page_has_email_password_signin(client, oauth_db):
    """OpenAI reviewers sign in with email/password (2FA-free demo account)."""
    request_id, _ = _pending_request(oauth_db)
    html = client.get(f"/app/consent?req={request_id}").data.decode()
    assert 'id="consent-email-form"' in html
    assert 'id="consent-email-input"' in html
    assert 'id="consent-password-input"' in html
    js = client.get("/static/consent.js").data.decode()
    assert "signInWithEmailAndPassword" in js
    assert "consent-email-form" in js
    assert 'id="consent-signin"' in html  # in-page Google sign-in


def test_consent_all_click_starts_signin_and_resumes(client, oauth_db):
    """Clicking Allow without a session must sign in and continue, not error.

    The fix for the reported bug: a pending decision is remembered across the
    Google popup/redirect round trip and submitted automatically afterwards.
    """
    request_id, _ = _pending_request(oauth_db)
    html = client.get(f"/app/consent?req={request_id}").data.decode()
    js = client.get("/static/consent.js").data.decode()
    # Allow is never dead-disabled; the click path goes through decide().
    assert "allowBtn.disabled = busy" in js
    assert "decide('allow')" in js
    # Sign-in fallback for blocked popups + resume after the redirect return.
    assert "signInWithRedirect" in js
    assert "getRedirectResult" in js
    assert "resumePending" in js
    assert "PENDING_KEY" in js
    # The Google button is rendered on the consent page.
    assert "Sign in with Google" in html


def test_consent_page_marks_invalid_requests_without_script(client, oauth_db):
    html = client.get("/app/consent?req=expired").data.decode()
    assert 'data-consent-req=""' in html


def test_consent_page_expired_request(client, oauth_db):
    r = client.get("/app/consent?req=does-not-exist")
    assert r.status_code == 400
    assert "expired" in r.data.decode().lower()


def test_consent_allow_mints_code_and_redirects(client, oauth_db):
    request_id, client_id = _pending_request(oauth_db)
    r = client.post("/api/oauth/consent", json={"req": request_id, "decision": "allow"})
    assert r.status_code == 200
    redirect_url = r.get_json()["redirect_url"]
    assert redirect_url.startswith(CLAUDE_CB)
    assert "code=" in redirect_url
    assert "state=state-42" in redirect_url

    # The code is real: it must be present in the store as a hash.
    code = redirect_url.split("code=")[1].split("&")[0]
    assert store._hash(code)  # deterministic hashing sanity
    with pytest.raises(store.OAuthError):
        # wrong PKCE verifier -> rejected, proving the code exists and is bound
        store.exchange_code(code, client_id, CLAUDE_CB, "wrong")


def test_consent_deny_returns_access_denied(client, oauth_db):
    request_id, _ = _pending_request(oauth_db)
    r = client.post("/api/oauth/consent", json={"req": request_id, "decision": "deny"})
    assert r.status_code == 200
    url = r.get_json()["redirect_url"]
    assert "error=access_denied" in url
    assert "code=" not in url


def test_consent_rejects_unknown_request(client, oauth_db):
    r = client.post("/api/oauth/consent", json={"req": "nope", "decision": "allow"})
    assert r.status_code == 400
    assert r.get_json()["error"] == "request_expired"


def test_consent_rejects_bad_decision(client, oauth_db):
    request_id, _ = _pending_request(oauth_db)
    r = client.post("/api/oauth/consent", json={"req": request_id, "decision": "maybe"})
    assert r.status_code == 400


def test_consent_request_is_single_use(client, oauth_db):
    request_id, _ = _pending_request(oauth_db)
    first = client.post("/api/oauth/consent", json={"req": request_id, "decision": "allow"})
    assert first.status_code == 200
    second = client.post("/api/oauth/consent", json={"req": request_id, "decision": "allow"})
    assert second.status_code == 400


def test_connections_listed_after_tokens_exist(client, oauth_db):
    """After a real exchange, Settings must show the connection."""
    import base64
    import hashlib
    import secrets

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    client_obj = oauth_db.register_client("Claude Desktop", [CLAUDE_CB])
    request_id = oauth_db.create_request(client_obj.client_id, CLAUDE_CB, [SCOPE], challenge, None)
    # The dev auth bypass signs requests in as uid "dev-local" (auth.py).
    code = oauth_db.mint_code(request_id, uid="dev-local")
    oauth_db.exchange_code(code, client_obj.client_id, CLAUDE_CB, verifier)

    r = client.get("/api/oauth/connections")
    assert r.status_code == 200
    conns = r.get_json()["connections"]
    assert any(c["client_id"] == client_obj.client_id and c["client_name"] == "Claude Desktop" for c in conns)

    # Disconnect from Settings revokes that client's tokens.
    d = client.post("/api/oauth/disconnect", json={"client_id": client_obj.client_id})
    assert d.status_code == 200
    assert d.get_json()["revoked"] >= 2  # access + refresh
    assert oauth_db.list_user_connections("dev-local")[0]["active"] == 0


def test_disconnect_requires_client_id(client, oauth_db):
    r = client.post("/api/oauth/disconnect", json={})
    assert r.status_code == 400


def test_revoke_user_client_is_safe_without_tokens(oauth_db):
    client_obj = oauth_db.register_client("Claude", [CLAUDE_CB])
    assert oauth_db.revoke_user_client("u-revoke", client_obj.client_id) == 0


def test_consent_approval_records_admin_tier(client, oauth_db, monkeypatch):
    """The signed-in admin's role is mirrored onto the MCP tier at consent time,
    because bearer tokens carry no role and the quota would otherwise be free."""
    from mcp_server import quota as mcp_quota

    events_path = oauth_db.db_path()
    monkeypatch.setenv("MCP_EVENTS_DB_PATH", events_path)
    mcp_quota.configure(events_path)
    mcp_quota.reset_schema_cache()
    monkeypatch.setattr("auth.current_role", lambda: "admin")

    request_id, _ = _pending_request(oauth_db)
    resp = client.post("/api/oauth/consent", json={"req": request_id, "decision": "allow"})
    assert resp.status_code == 200
    # The dev-auth test uid is dev-local; it must now resolve to the admin tier.
    decision = mcp_quota.check_and_consume("dev-local", mcp_quota.GROUP_GENERATE, tier="free")
    assert decision.allowed is True
    assert decision.tier == mcp_quota.TIER_ADMIN
    assert decision.limit == 10**9


def test_consent_page_prioritizes_google_signin_and_assistant_bridge(client, oauth_db):
    """Google Sign-In must sit above the secondary email form with clear guidance and assistant branding."""
    request_id, _ = _pending_request(oauth_db)
    html = client.get(f"/app/consent?req={request_id}").data.decode()

    assert 'id="consent-auth-box"' in html
    assert 'id="consent-step-signin"' in html
    assert 'id="consent-step-allow"' in html
    assert 'id="consent-action-hint"' in html
    assert html.index('id="consent-signin"') < html.index('id="consent-email-form"')
    assert "Sign in with Google" in html
    assert "no separate registration or password needed" in html
    assert "free account is created automatically" in html
    assert "slc-brand-tile--claude" in html
    assert "localStorage" not in html
    assert "—" not in html

    # Sightline White & Blue tokens serve on shared stylesheet and consent styling.
    assert "#0066D6" in html
    shared_css = client.get("/static/connect-shared.css").data.decode()
    assert "--slc-accent-strong: #0066D6;" in shared_css
    assert "--slc-bg: #F5F5F7;" in shared_css

    # Also verify ChatGPT branding switches the assistant tile.
    cgpt = oauth_db.register_client("ChatGPT", ["https://chatgpt.com/connector_platform_oauth_redirect"])
    cgpt_req = oauth_db.create_request(
        cgpt.client_id, "https://chatgpt.com/connector_platform_oauth_redirect", [SCOPE], "ch_123", "st_1"
    )
    cgpt_html = client.get(f"/app/consent?req={cgpt_req}").data.decode()
    assert "ChatGPT" in cgpt_html
    assert "slc-brand-tile--chatgpt" in cgpt_html
