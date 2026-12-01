"""
mcp_server.identity — resolve the caller identity for a tool invocation.

The bearer token (verified by BearerAuth) puts `sightline_uid` / `sightline_tier`
on the ASGI scope; that is the ONLY trusted source of identity. Tool arguments
never carry a user id (spec §3).

Dev mode has no token, so it falls back to the configured dev uid — and only
when `MCP_DEV_MODE=1`, which is refused for public deployments by docs.
"""

from __future__ import annotations

from mcp.server.fastmcp import Context

from mcp_server.settings import Settings


def context_identity(ctx: Context | None, settings: Settings) -> tuple[str, str, str, bool]:
    """Return (uid, client_id, tier, byok) for the current tool call."""
    uid = ""
    client = ""
    tier = "free"
    byok = False
    try:
        scope = ctx.request_context.request.scope  # type: ignore[union-attr]
        uid = str(scope.get("sightline_uid") or "")
        client = str(scope.get("sightline_client") or "")
        tier = str(scope.get("sightline_tier") or "free")
        byok = bool(scope.get("sightline_byok"))
    except Exception:  # noqa: BLE001 — no request context (tests, stdio) -> dev fallback
        pass
    if not uid and settings.dev_mode:
        uid = settings.dev_uid
    return uid, client, tier, byok
