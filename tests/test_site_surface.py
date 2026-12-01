"""
Tests for the slimmed public surface (roadmap Phase 3).

Only landing, the app, connect, legal, sitemap and robots remain public; every
retired publication path answers 410 Gone so search engines drop it cleanly.
"""

import pytest


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


CORE_PAGES = ["/", "/app", "/connect", "/privacy", "/terms"]


@pytest.mark.parametrize("path", CORE_PAGES)
def test_core_pages_are_public(client, path):
    resp = client.get(path)
    assert resp.status_code == 200, (path, resp.status_code)


RETIRED_PATHS = [
    "/crisis",
    "/crisis/sudan",
    "/countries",
    "/country/sudan",
    "/sitreps",
    "/sitrep/sudan-2026",
    "/bulletins",
    "/bulletin/2026-W47",
    "/digest",
    "/digest/2026-11-30",
    "/digest/2026-11-30/sudan",
    "/deep-dive/2026-W47/sudan",
    "/solutions/sitrep",
    "/demo",
    "/map",
    "/llms.txt",
    "/ads.txt",
]


@pytest.mark.parametrize("path", RETIRED_PATHS)
def test_retired_paths_return_410(client, path):
    resp = client.get(path)
    assert resp.status_code == 410, (path, resp.status_code)
    body = resp.data.decode().lower()
    assert "retired" in body or "no longer" in body or "focuses" in body


def test_sitemap_lists_core_pages(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert resp.mimetype == "application/xml"
    xml = resp.data.decode()
    assert "<urlset" in xml
    for path in ("/", "/app", "/connect", "/privacy", "/terms"):
        assert path in xml
    # Retired surfaces must not be advertised.
    for gone in ("/crisis", "/digest", "/bulletins", "/countries"):
        assert gone not in xml


def test_robots_keeps_spa_out_of_index(client):
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "Disallow: /app" in body
    assert "Sitemap:" in body


def test_landing_has_no_newsletter_or_ads(client):
    """AdSense and the newsletter signup were removed from the landing page."""
    html = client.get("/").data.decode()
    assert "adsense" not in html.lower()
    assert "newsletter" not in html.lower()
    assert 'href="/connect"' in html


def test_legal_has_no_advertising_section(client):
    html = client.get("/privacy").data.decode()
    assert "Advertising" not in html
    # MCP disclosure must remain.
    assert "AI assistant connections (MCP)" in html


def test_removed_endpoints_are_gone(client):
    """Newsletter signup and the old admin newsletter/GSC routes are removed."""
    assert client.post("/api/newsletter/signup", json={}).status_code in (404, 405)
    assert client.get("/api/admin/newsletter/stats").status_code in (401, 404)
    assert client.get("/api/admin/growth/search-console").status_code in (401, 404)


def test_health_and_app_api_unaffected(client):
    assert client.get("/api/health").status_code in (200, 503)
