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
    assert "Connect Sightline to your AI assistant" in html
    assert "/mcp" in html  # the URL the user pastes
    assert "/privacy" in html and "/terms" in html


def test_connect_page_states_privacy_limits(client):
    html = client.get("/connect").data.decode()
    # The page must be explicit about what is logged and what is not received.
    assert "never receives your conversation" in html
    assert "read-only" in html
    assert "disconnect" in html.lower()


def test_connect_page_lists_consent_flow(client):
    html = client.get("/connect").data.decode()
    assert "Allow" in html
    assert "Sign in" in html


def test_landing_links_to_connect(client):
    html = client.get("/").data.decode()
    assert 'href="/connect"' in html
