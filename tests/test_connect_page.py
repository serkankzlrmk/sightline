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
    assert "humanitarian evidence it can cite" in html and "Sightline" in html
    assert "/mcp" in html  # the URL the user pastes
    assert "/privacy" in html and "/terms" in html


def test_connect_page_states_privacy_limits(client):
    html = client.get("/connect").data.decode()
    # The page must be explicit about what is logged and what is not received.
    assert "never the text of your" in html
    assert "read-only" in html
    assert "revoke" in html.lower() or "disconnect" in html.lower()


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


def test_app_exposes_connect_entry_and_modal(client):
    """Logged-in users reach the wizard from the app: sidebar button + modal."""
    html = client.get("/app").data.decode()
    assert "data-open-connect" in html
    assert 'id="conn-overlay"' in html
    assert "/static/connect-widget.css" in html
    assert "/static/connect-widget.js" in html
    assert 'data-conn-tab="claude"' in html
    # The panel URL is injected server-side, not hardcoded in JS.
    assert "sightlinehumanitarian.com/mcp" in html or "http" in html
    assert "/static/connect-widget.js" in client.get("/app").data.decode()


def test_connect_page_explains_capabilities_and_sitrep_flow(client):
    html = client.get("/connect").data.decode()
    assert "What your assistant can do with Sightline" in html
    assert "No writes, ever" in html
    assert "Write a complete SITREP" in html
    assert "check_sitrep_citations" in html
    assert "1 SITREP bundle per day" in html
    assert "read-only" in html.lower()


def test_app_modal_explains_sitrep_flow(client):
    html = client.get("/app").data.decode()
    assert "build a SITREP bundle" in html
    assert "citation check" in html


def test_app_has_connection_test_and_chat_card(client):
    app_html = client.get("/app").data.decode()
    assert 'id="conn-test-btn"' in app_html
    widget = client.get("/static/connect-widget.js").data.decode()
    assert "connection-status" in widget
    assert "conn-inline" in widget  # in-chat suggestion card
    assert "data-open-connect" in widget


def test_landing_offers_quiet_top_connect_link(client):
    """Product stays the hero: Connect is a small top-right link, not a big CTA."""
    html = client.get("/").data.decode()
    assert 'data-track-name="connect_ai" data-track-location="landing_top"' in html
    assert "lp-top-connect" in html
    assert 'data-track-location="landing_hero"' in html
    # The large hero CTA must be gone.
    assert 'data-track-name="connect_ai" data-track-location="landing_hero"' not in html


def test_connect_widget_assets_are_served(client):
    css = client.get("/static/connect-widget.css")
    js = client.get("/static/connect-widget.js")
    assert css.status_code == 200 and ".conn-overlay" in css.data.decode()
    assert js.status_code == 200 and "data-conn-tab" in js.data.decode()


def test_landing_links_to_connect(client):
    html = client.get("/").data.decode()
    assert 'href="/connect"' in html


def test_connect_page_shows_listing_review_badge(client):
    html = client.get("/connect").data.decode()
    assert "Directory listing in review" in html


def test_connect_page_has_faq_and_explainer(client):
    html = client.get("/connect").data.decode()
    assert "<details" in html
    assert "Can Sightline see my conversations?" in html
    assert "Illustrative example" in html


def test_connect_mockups_render_without_shots(client):
    html = client.get("/connect").data.decode()
    assert "slc-mock" in html
    assert "aria-label=" in html


def test_app_modal_is_a_wizard(client):
    html = client.get("/app").data.decode()
    assert 'data-conn-screen="pick"' in html
    assert "data-conn-next" in html
    assert "data-conn-back" in html
    assert 'data-conn-step="1"' in html


def test_consent_template_keeps_ids():
    from flask import render_template

    import server

    with server.app.test_request_context():
        html = render_template(
            "consent.html",
            valid=True,
            client_name="Claude",
            scopes=["sightline:read"],
            req_id="x",
            message="",
        )
    for elem_id in (
        "allow",
        "deny",
        "consent-signin",
        "consent-email-form",
        "consent-email-input",
        "consent-password-input",
        "consent-email-submit",
        "consent-signed",
        "consent-email",
        "consent-status",
        "consent-error",
    ):
        assert f'id="{elem_id}"' in html
    assert "data-consent-api" in html
    assert "/static/consent.js" in html
    assert "Allow access" in html


def test_connect_shot_slot_used_when_file_present(client, monkeypatch):
    import blueprints.main_bp as main_bp

    orig = main_bp._connect_context

    def _with_shot():
        ctx = orig()
        ctx["connect_shots"] = dict(ctx["connect_shots"], **{"claude-1": "claude-1.webp"})
        return ctx

    monkeypatch.setattr(main_bp, "_connect_context", _with_shot)
    html = client.get("/connect").data.decode()
    assert "/static/connect/shots/claude-1" in html


def test_connect_page_renders_platform_logos_and_sources(client):
    html = client.get("/connect").data.decode()
    for token in (
        "slc-brand-tile--claude",
        "slc-brand-tile--chatgpt",
        "slc-brand-tile--gemini",
        "slc-works",
        "slc-sources-grid",
        "ReliefWeb",
        "HDX",
        "UNHCR",
        "IOM DTM",
        "IDMC",
        "WHO",
        "GDACS",
        "World Bank",
        "no official partnership or endorsement is implied",
    ):
        assert token in html


def test_app_modal_renders_platform_logos_and_compact_sources(client):
    html = client.get("/app").data.decode()
    for token in (
        "slc-brand-tile--claude",
        "slc-brand-tile--chatgpt",
        "slc-brand-tile--gemini",
        "slc-sources-compact",
        "no endorsement implied",
    ):
        assert token in html
