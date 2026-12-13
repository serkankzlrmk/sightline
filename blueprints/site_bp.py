"""
blueprints/site_bp.py — the core public surface after the content-product pivot.

The editorial/SEO publications (crisis, countries, sitreps, bulletins, digest,
deep dives, solutions, demo, map) were removed from `main` and preserved on
`archive/v1.3-content-products`. This blueprint keeps only what the core product
needs publicly:

    /sitemap.xml   landing, app, connect (hub + per-assistant guides), privacy, terms
    /robots.txt    allow the core pages, keep the SPA out of the index
    /llms.txt      plain-text summary for AI agents (llmstxt.org)

Every removed path answers **410 Gone** with a short pointer, so search engines
drop them cleanly instead of retrying 404s.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from html import escape

from flask import Blueprint, Response, current_app, request

from blueprints.connect_pages import ASSISTANT_ORDER, llms_txt
from config import SITE_URL

site_bp = Blueprint("site", __name__)

_SITEMAP_PATHS = (
    ("/", "1.0"),
    ("/app", "0.9"),
    ("/connect", "0.8"),
    *((f"/connect/{_a}", "0.8") for _a in ASSISTANT_ORDER),
    ("/privacy", "0.3"),
    ("/terms", "0.3"),
)

_GONE_MESSAGE = (
    "This page was part of Sightline's editorial publication surface, which has been "
    "retired while the product focuses on its situation-report engine and data services. "
    "Open https://sightlinehumanitarian.com/app for the application, or /connect to use "
    "Sightline from your own AI assistant."
)


@site_bp.route("/sitemap.xml", methods=["GET"])
def sitemap() -> Response:
    base = SITE_URL.rstrip("/")
    urls = "".join(
        f"  <url><loc>{base}{path}</loc><changefreq>weekly</changefreq><priority>{priority}</priority></url>\n"
        for path, priority in _SITEMAP_PATHS
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}</urlset>\n"
    )
    return Response(xml, mimetype="application/xml", headers={"Cache-Control": "public, max-age=3600"})


@site_bp.route("/.well-known/openai-apps-challenge", methods=["GET"])
def openai_apps_challenge() -> Response:
    """Ownership proof token for the OpenAI Apps challenge (exact body)."""
    proof = "EM1d8ka1ozdHWMEARSourBxFHQopP3at64JrEUHUMAo"
    return Response(
        proof,
        status=200,
        mimetype="text/plain",
        headers={"Cache-Control": "no-store"},
    )


@site_bp.route("/.well-known/security.txt", methods=["GET"])
def security_txt() -> Response:
    """RFC 9116 security contact (required by reviewers of public connectors)."""
    base = SITE_URL.rstrip("/")
    body = (
        "Contact: mailto:security@sightlinehumanitarian.com\n"
        "Contact: mailto:support@sightlinehumanitarian.com\n"
        f"Expires: {(datetime.now(UTC) + timedelta(days=365)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"Policy: {base}/privacy\n"
        f"Preferred-Languages: en, tr\n"
        f"Canonical: {base}/.well-known/security.txt\n"
    )
    return Response(body, mimetype="text/plain", headers={"Cache-Control": "public, max-age=86400"})


def _format_age(age_s: int | None) -> str:
    if age_s is None:
        return "—"
    if age_s < 3600:
        return "<1 h"
    if age_s < 172800:
        return f"{age_s / 3600:.1f} h"
    return f"{age_s // 86400} d"


def _freshness_section(base: str) -> str:
    """'Data freshness' table from the cached snapshot; degrades to a notice, never raises."""
    from datasources import freshness

    intro = f'<p>JSON: <a href="{base}/api/status/sources">{base}/api/status/sources</a></p>'
    try:
        snapshot = freshness.cached_snapshot()
    except Exception:  # noqa: BLE001 — the status page must always render
        return f"<h2>Data freshness</h2>\n{intro}\n<p>Freshness unavailable.</p>"
    rows = []
    for entry in snapshot.get("sources", []):
        age = "—" if not entry.get("fetched_at") else _format_age(entry.get("age_s"))
        cells = (
            entry.get("label", ""),
            entry.get("tier", ""),
            entry.get("status", ""),
            age,
            entry.get("latest_observation") or "—",
        )
        rows.append("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in cells) + "</tr>")
    table = (
        "<table>\n<thead><tr><th>Source</th><th>Tier</th><th>Status</th>"
        "<th>Last fetched</th><th>Latest observation</th></tr></thead>\n"
        "<tbody>" + "".join(rows) + "</tbody>\n</table>"
    )
    return f"<h2>Data freshness</h2>\n{intro}\n{table}"


@site_bp.route("/status", methods=["GET"])
def status_page() -> Response:
    """Small human status page: what the platform is, how to check liveness."""
    base = SITE_URL.rstrip("/")
    freshness_html = _freshness_section(base)
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Sightline status</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font:15px/1.6 system-ui,sans-serif;max-width:640px;margin:10vh auto;padding:0 20px;color:#17141a;background:#fcf9f8}}
h1{{font-size:22px}} code{{background:#f6f1f0;border:1px solid #e7dcda;border-radius:6px;padding:2px 6px}}
a{{color:#e8364e}} table{{border-collapse:collapse;width:100%;font-size:14px}}
th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #e7dcda}}</style></head>
<body>
<h1>Sightline status</h1>
<p>Humanitarian evidence service for AI assistants. MCP endpoint:
<code>{base}/mcp</code>.</p>
<ul>
  <li>Application health (JSON): <a href="{base}/api/health">{base}/api/health</a></li>
  <li>MCP liveness: <a href="{base}/mcp/healthz">{base}/mcp/healthz</a></li>
  <li>OAuth metadata: <a href="{base}/.well-known/oauth-authorization-server">{base}/.well-known/oauth-authorization-server</a></li>
  <li>Security contact: <a href="{base}/.well-known/security.txt">{base}/.well-known/security.txt</a></li>
  <li>Onboarding: <a href="{base}/connect">{base}/connect</a></li>
</ul>
{freshness_html}
<p>Data quality is published in the quality scorecard; per-source freshness is in the table
above and at /api/status/sources; incidents are
recorded in the audit log and reflected in the health payload.</p>
</body></html>"""
    return Response(body, mimetype="text/html")


@site_bp.route("/llms.txt", methods=["GET"])
def llms() -> Response:
    """What Sightline is and how an AI agent connects to it (https://llmstxt.org)."""
    return Response(
        llms_txt(SITE_URL.rstrip("/")),
        mimetype="text/plain",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# IndexNow (https://www.indexnow.org): lets Bing, which ChatGPT search and
# Copilot rely on, recrawl changed pages immediately. The key is public by
# design: it only proves we control this host. scripts/indexnow_submit.py
# pings the API with the sitemap URLs after a deploy.
INDEXNOW_KEY = "5d36e4afda9f1bb4cb29183882f3eec8"


@site_bp.route(f"/{INDEXNOW_KEY}.txt", methods=["GET"])
def indexnow_key() -> Response:
    return Response(INDEXNOW_KEY, mimetype="text/plain", headers={"Cache-Control": "public, max-age=86400"})


@site_bp.route("/robots.txt", methods=["GET"])
def robots() -> Response:
    base = SITE_URL.rstrip("/")
    body = f"User-agent: *\nAllow: /\nDisallow: /app\nDisallow: /api/\nSitemap: {base}/sitemap.xml\n"
    return Response(body, mimetype="text/plain", headers={"Cache-Control": "public, max-age=3600"})


# ── Retired publication paths → 410 Gone ───────────────────────────────────
# Explicit route rules (not a catch-all) so real typos still 404 and nothing
# unrelated is swallowed by the retirement notice.

_GONE_RULES = (
    ("/crisis",),
    ("/crisis/<path:slug>",),
    ("/countries",),
    ("/country/<path:slug>",),
    ("/sitreps",),
    ("/sitrep/<path:slug>",),
    ("/bulletins",),
    ("/bulletin/<path:slug>",),
    ("/digest",),
    ("/digest/<path:date_str>",),
    ("/digest/<path:date_str>/<path:country_stem>",),
    ("/deep-dive/<path:week>/<path:slug>",),
    ("/solutions/<path:slug>",),
    ("/demo",),
    ("/map",),
    ("/newsletter/confirm/<path:token>",),
    ("/newsletter/unsubscribe/<path:token>",),
    ("/ads.txt",),
)


def _gone(**_path_params):
    accept = request.headers.get("Accept", "")
    if "text/html" in accept:
        body = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            "<title>Page retired — Sightline</title>"
            '<meta name="robots" content="noindex"></head>'
            '<body style="font:16px/1.6 system-ui,sans-serif;max-width:640px;'
            'margin:12vh auto;padding:0 20px;color:#e7eefc;background:#0b1220">'
            '<h1 style="font-size:22px">This page has been retired</h1>'
            f'<p style="color:#a9bbd8">{_GONE_MESSAGE}</p>'
            '<p><a style="color:#7fb0ff" href="/app">Open the app</a> · '
            '<a style="color:#7fb0ff" href="/connect">Connect an AI assistant</a></p>'
            "</body></html>"
        )
        return Response(body, status=410, mimetype="text/html")
    return Response(_GONE_MESSAGE, status=410, mimetype="text/plain")


for _idx, _rule in enumerate(_GONE_RULES):
    site_bp.add_url_rule(
        _rule[0],
        endpoint=f"gone_{_idx}",
        view_func=_gone,
        methods=["GET"],
    )


@site_bp.errorhandler(410)
def _handle_410(error):  # pragma: no cover - defensive
    return Response(_GONE_MESSAGE, status=410, mimetype="text/plain")


def retired_path_count() -> int:
    """Number of retired paths kept at 410 (ops/diagnostics helper)."""
    return len(_GONE_RULES)


def app_name() -> str:
    return current_app.name
