"""Public trust surfaces required by connector reviewers."""

import pytest


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_security_txt_is_rfc9116_shaped(client):
    resp = client.get("/.well-known/security.txt")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "Contact: mailto:" in body
    assert "Expires:" in body
    assert "Policy:" in body
    assert resp.mimetype == "text/plain"


def test_status_page_links_health_and_endpoints(client):
    resp = client.get("/status")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "/api/health" in html
    assert "/mcp" in html
    assert "/connect" in html


def test_registry_manifest_matches_endpoint():
    import json
    from pathlib import Path

    manifest = json.loads((Path(__file__).resolve().parents[1] / "server.json").read_text())
    assert manifest["name"].startswith("io.github.")
    assert manifest["remotes"][0]["type"] == "streamable-http"
    assert manifest["remotes"][0]["url"].endswith("/mcp")


def test_openai_apps_challenge_serves_exact_token(client):
    """Ownership proof for the OpenAI Apps challenge: exact body, text/plain, 200."""
    resp = client.get("/.well-known/openai-apps-challenge")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    assert resp.data.decode() == "EM1d8ka1ozdHWMEARSourBxFHQopP3at64JrEUHUMAo"


def test_registry_manifest_is_synced_with_the_registry():
    import json
    from pathlib import Path

    manifest = json.loads((Path(__file__).resolve().parents[1] / "server.json").read_text())
    assert manifest["$schema"].endswith("schemas/2025-12-11/server.schema.json")
    assert len(manifest["description"]) <= 100
    # The registry also expects a human-readable display title.
    assert manifest.get("title") and len(manifest["title"]) <= 100
