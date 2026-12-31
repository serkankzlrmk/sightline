"""
Tests for the slimmed public surface (roadmap Phase 3).

Only landing, the app, connect (hub + one guide per assistant), legal, llms.txt,
sitemap and robots remain public; every retired publication path answers 410
Gone so search engines drop it cleanly.
"""

import json
import re
from pathlib import Path

import pytest


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


ASSISTANTS = ["claude", "chatgpt", "copilot", "gemini"]
ASSISTANT_PAGES = [f"/connect/{a}" for a in ASSISTANTS]
CORE_PAGES = ["/", "/app", "/connect", "/privacy", "/terms", *ASSISTANT_PAGES]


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
    for path in ("/", "/app", "/connect", "/privacy", "/terms", *ASSISTANT_PAGES):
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


# ── AI-assistant discovery surface ─────────────────────────────────────────

ASSISTANT_NAMES = {"claude": "Claude", "chatgpt": "ChatGPT", "copilot": "Copilot", "gemini": "Gemini"}


def _json_ld(html: str) -> list[dict]:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return [json.loads(b) for b in blocks]


@pytest.mark.parametrize("assistant", ASSISTANTS)
def test_assistant_guide_is_its_own_page(client, assistant):
    html = client.get(f"/connect/{assistant}").data.decode()
    name = ASSISTANT_NAMES[assistant]
    title = re.search(r"<title>(.*?)</title>", html, re.S).group(1)
    h1 = re.search(r"<h1>(.*?)</h1>", html, re.S).group(1)
    assert name in title and "humanitarian" in title.lower()
    assert name in h1
    assert f'<link rel="canonical" href="https://sightlinehumanitarian.com/connect/{assistant}">' in html
    # The assistant's steps are visible without JavaScript; the hub default is not forced.
    assert f'<section class="panel is-active" data-path-panel="{assistant}">' in html
    assert f'data-initial-tab="{assistant}"' in html


@pytest.mark.parametrize("assistant", ASSISTANTS)
def test_assistant_guide_has_howto_and_faq_structured_data(client, assistant):
    html = client.get(f"/connect/{assistant}").data.decode()
    types = {block.get("@type") for block in _json_ld(html)}
    assert {"HowTo", "FAQPage"} <= types
    howto = next(b for b in _json_ld(html) if b["@type"] == "HowTo")
    assert len(howto["step"]) == 3
    faq = next(b for b in _json_ld(html) if b["@type"] == "FAQPage")
    assert len(faq["mainEntity"]) >= 3


def test_assistant_titles_are_unique(client):
    titles = {
        re.search(r"<title>(.*?)</title>", client.get(p).data.decode(), re.S).group(1)
        for p in ["/connect", *ASSISTANT_PAGES]
    }
    assert len(titles) == len(ASSISTANT_PAGES) + 1


def test_unknown_assistant_guide_is_404(client):
    assert client.get("/connect/notareal-assistant").status_code == 404


def test_connect_hub_links_every_assistant_guide(client):
    html = client.get("/connect").data.decode()
    for path in ASSISTANT_PAGES:
        assert f'href="{path}"' in html


def test_llms_txt_describes_the_service(client):
    resp = client.get("/llms.txt")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    body = resp.data.decode()
    assert body.startswith("# Sightline")
    assert "\n> " in body  # llmstxt.org summary blockquote
    assert "https://sightlinehumanitarian.com/mcp" in body
    for term in ("ReliefWeb", "OCHA FTS", "IOM DTM", "UNHCR", "situation report"):
        assert term in body, term
    for path in ASSISTANT_PAGES:
        assert f"https://sightlinehumanitarian.com{path}" in body


def test_llms_txt_tools_exist_in_the_mcp_server(client):
    """Every tool llms.txt advertises must really be registered by the MCP server."""
    body = client.get("/llms.txt").data.decode()
    advertised = re.findall(r"^- `([a-z_]+)`", body, re.M)
    assert len(advertised) >= 8
    source = "".join(p.read_text() for p in Path("mcp_server/tools").glob("*.py"))
    for tool in advertised:
        assert re.search(rf"\b{tool}\b", source), tool


def test_discovery_manifests_name_the_sources_people_search_for():
    """Directory search matches on these descriptions (length limit: test_security_surface)."""
    for manifest_path in ("server.json", "gemini-extension.json"):
        desc = json.loads(Path(manifest_path).read_text())["description"]
        for term in ("humanitarian", "ReliefWeb", "OCHA FTS", "IOM DTM"):
            assert term in desc, (manifest_path, term)


def test_landing_links_each_assistant_guide_and_no_retired_page(client):
    html = client.get("/").data.decode()
    for path in ASSISTANT_PAGES:
        assert f'href="{path}"' in html
    hrefs = re.findall(r'href="(/[^"#?]*)', html)
    retired = [h for h in hrefs if client.get(h).status_code == 410]
    assert not retired, retired


def test_indexnow_key_file_is_served(client):
    from blueprints.site_bp import INDEXNOW_KEY

    assert re.fullmatch(r"[0-9a-f]{32}", INDEXNOW_KEY)
    resp = client.get(f"/{INDEXNOW_KEY}.txt")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    assert resp.data.decode() == INDEXNOW_KEY


def test_indexnow_payload_points_at_the_key_file():
    from scripts.indexnow_submit import payload

    body = payload("https://sightlinehumanitarian.com", ["https://sightlinehumanitarian.com/connect/claude"])
    assert body["host"] == "sightlinehumanitarian.com"
    assert body["keyLocation"] == f"https://sightlinehumanitarian.com/{body['key']}.txt"
    assert body["urlList"] == ["https://sightlinehumanitarian.com/connect/claude"]


def test_post_deploy_verifier_matches_the_app(client):
    """The deploy gate rolls production back on a mismatch, so its lists must match the app."""
    from scripts import post_deploy_verify as verify

    for path in verify.CORE:
        assert client.get(path).status_code == 200, path
    for path in verify.RETIRED:
        assert client.get(path).status_code == 410, path
    assert set(CORE_PAGES) <= set(verify.CORE)
    assert "/llms.txt" not in verify.RETIRED


GLAMA_LISTING = "https://glama.ai/mcp/connectors/io.github.serkankzlrmk/sightline"


@pytest.mark.parametrize("path", ["/", "/connect", "/connect/claude"])
def test_site_links_back_to_the_glama_listing(client, path):
    """awesome-remote-mcp-servers only lists servers whose site links to their Glama page."""
    assert GLAMA_LISTING in client.get(path).get_data(as_text=True)


def test_landing_does_not_advertise_usaid_proposals(client):
    """USAID was wound down in 2025: the landing page must not sell USAID/BHA proposals."""
    html = client.get("/").get_data(as_text=True)
    assert "USAID" not in html
    assert "OCHA CBPF" in html


def test_public_pages_do_not_claim_verified_data(client):
    """Figures are sourced and traceable, not independently verified: the copy must say so."""
    for path in ("/", "/connect"):
        html = client.get(path).get_data(as_text=True)
        assert "Verified" not in html, path
        assert "verified evidence" not in html.lower(), path


def test_privacy_policy_discloses_retention_and_required_sections(client):
    """App-store reviews require categories, purposes, recipients, retention and controls."""
    html = client.get("/privacy").data.decode()
    for heading in (
        "Information you provide",
        "How we use personal data",
        "Who receives personal data",
        "How long we keep data",
        "Your choices and controls",
    ):
        assert heading in html
    import config

    # The periods shown come from the same settings the deletion jobs enforce.
    assert f"{config.MCP_EVENTS_RETENTION_DAYS} days" in html
    assert f"{config.OBS_RETENTION_DAYS} days" in html
    assert "{{" not in html


def test_llms_txt_lists_verify_claims(client):
    body = client.get("/llms.txt").get_data(as_text=True)
    assert "verify_claims" in body


def test_llms_txt_lists_add_external_context(client):
    body = client.get("/llms.txt").get_data(as_text=True)
    assert "- `add_external_context`" in body


def test_landing_tool_counts_match_registered_tools(client, monkeypatch):
    import asyncio

    from mcp_server.app import create_app
    from mcp_server.settings import Settings

    monkeypatch.setenv("MCP_DEV_TOKEN", "test-dev-token-for-site-surface")
    tools = asyncio.run(create_app(Settings(dev_mode=True)).list_tools())
    html = client.get("/").get_data(as_text=True)
    counts = {int(n) for n in re.findall(r"(\d+)(?: read-only)? tools\b", html)}
    assert counts == {len(tools)}, (counts, len(tools))
