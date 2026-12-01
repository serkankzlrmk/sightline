"""
mcp_server — Sightline's public MCP server (ASGI, sibling service).

The product app is Flask/WSGI with sync gunicorn workers; the official MCP
Python SDK is ASGI. Rather than re-architecting the product, this service runs
alongside it behind Caddy:

    Claude / ChatGPT ──HTTPS──► Caddy ──/mcp──► sightline-mcp (this service)
                                       └──/───► sightline (Flask, unchanged)

Design rules (docs/MCP_SERVER_PLAN.md):
* Thin layer only — all real work lives in `sightline_read` and existing
  modules (`datasources`, `sitrep`, `reliefweb_api`). No business logic here.
* Read-only: v1 exposes no write/delete tool.
* Stateless handlers; auth context (uid, scopes) arrives per request.
* Every tool result is wrapped as untrusted source material (prompt-injection
  defence) and capped in size with cursor pagination.
"""

from mcp_server.app import create_app  # noqa: F401
from mcp_server.settings import Settings  # noqa: F401

__all__ = ["Settings", "create_app"]
