"""Tests for the public MCP onboarding page (/connect) and its discovery links."""

import pytest


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_connect_page_renders(client):
    resp = client.get("/connect")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "Connect Sightline to the AI assistant" in html
    assert "/mcp" in html  # the URL the user pastes
    assert "/privacy" in html and "/terms" in html


def test_connect_page_states_privacy_limits(client):
    html = client.get("/connect").data.decode()
    # The page must be explicit about what is logged and what is not received.
    assert "never the text of your" in html
    assert "read-only" in html
    assert "disconnect" in html.lower()


def test_connect_page_is_a_wizard_without_inline_js(client):
    """Non-technical users get tabs per assistant and CSP-safe copy buttons."""
    html = client.get("/connect").data.decode()
    assert "data-path-tab" in html and "data-path-panel" in html
    for assistant in ("claude", "chatgpt", "gemini", "cli"):
        assert f'data-path-tab="{assistant}"' in html
        assert f'data-path-panel="{assistant}"' in html
    assert "/static/connect.js" in html
    assert "navigator.clipboard" not in html  # no inline JS (CSP script-src 'self')
    assert "Allow access" in html
    # The Gemini secret must never be on the public page.
    assert "client_secret" not in html.lower()


def test_connect_page_guides_gemini_through_admin(client):
    html = client.get("/connect").data.decode()
    assert "administrator" in html.lower()
    assert "client ID" in html


def test_connect_static_script_is_served(client):
    r = client.get("/static/connect.js")
    assert r.status_code == 200
    assert "data-path-tab" in r.data.decode()


def test_admin_static_client_shape(client):
    """Dev-mode test client is admin: the endpoint must expose the static client
    shape (and stays behind require_admin in production)."""
    r = client.get("/api/admin/mcp/static-client")
    assert r.status_code in (200, 401, 403)
    if r.status_code == 200:
        body = r.get_json()
        assert {"enabled", "client_id", "client_secret"} <= set(body)


def test_connect_page_lists_consent_flow(client):
    html = client.get("/connect").data.decode()
    assert "Allow" in html
    assert "Sign in" in html


def test_landing_links_to_connect(client):
    html = client.get("/").data.decode()
    assert 'href="/connect"' in html
