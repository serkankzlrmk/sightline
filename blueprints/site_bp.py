"""
blueprints/site_bp.py — the core public surface after the content-product pivot.

The editorial/SEO publications (crisis, countries, sitreps, bulletins, digest,
deep dives, solutions, demo, map) were removed from `main` and preserved on
`archive/v1.3-content-products`. This blueprint keeps only what the core product
needs publicly:

    /sitemap.xml   landing, app, connect, privacy, terms
    /robots.txt    allow the core pages, keep the SPA out of the index

Every removed path answers **410 Gone** with a short pointer, so search engines
drop them cleanly instead of retrying 404s.
"""

from __future__ import annotations

from flask import Blueprint, Response, current_app, request

from config import SITE_URL

site_bp = Blueprint("site", __name__)

_SITEMAP_PATHS = (
    ("/", "1.0"),
    ("/app", "0.9"),
    ("/connect", "0.8"),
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
    ("/llms.txt",),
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
