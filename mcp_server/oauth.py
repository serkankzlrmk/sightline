"""
mcp_server.oauth — OAuth 2.1 authorization-server routes for the MCP transport.

Spec references: RFC 9728 (protected resource metadata), RFC 8414 (AS metadata),
RFC 7591 (dynamic client registration), RFC 7636 (PKCE S256), RFC 7009
(revocation), MCP authorization guidance.

Identity is the EXISTING Sightline login: the user is authenticated by the
product app (Firebase). The browser is sent to the product's consent page, and
after approval the product mints the code through `oauth_store.mint_code`.
This service never sees a password and never issues identities of its own.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from collections import deque
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from mcp_server import oauth_store as store
from mcp_server.settings import Settings

logger = logging.getLogger(__name__)

# Vendor callbacks that may self-register (spec §3). Exact URIs are validated
# against the client's own registration; these patterns only gate DCR.
DEFAULT_REDIRECT_PATTERNS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.ai/api/organizations/custom-connectors/oauth/callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chat.openai.com/aip/g-*/oauth/callback",
)

# Hosts whose exact callback paths change between product releases (ChatGPT
# connectors and Claude custom connectors). PKCE still protects the code
# exchange, and a client can only register URIs it can actually receive.
_ALLOWED_REDIRECT_HOSTS = (
    "chatgpt.com",
    "chat.openai.com",
    "claude.ai",
    "claude.com",
)


def _static_client(settings: Settings) -> dict | None:
    """The optional pre-registered client (for clients without DCR support)."""
    if not settings.static_client_secret:
        return None
    return {
        "client_id": settings.static_client_id,
        "client_name": settings.static_client_name,
        "hosts": settings.static_redirect_hosts,
    }


def _static_redirect_ok(uri: str, client: dict) -> bool:
    from urllib.parse import urlparse

    if not uri.startswith("https://"):
        return False
    host = (urlparse(uri).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in client.get("hosts", ()))


def _static_secret_ok(settings: Settings, presented: str) -> bool:
    expected = settings.static_client_secret or ""
    return bool(expected) and hmac.compare_digest(presented or "", expected)


def _redirect_patterns(settings: Settings) -> list[str]:
    patterns = settings.oauth_redirect_patterns or list(DEFAULT_REDIRECT_PATTERNS)
    return patterns


def _err(error: str, description: str = "", status: int = 400) -> JSONResponse:
    body = {"error": error}
    if description:
        body["error_description"] = description
    return JSONResponse(body, status_code=status)


# ── DCR rate limiting ──────────────────────────────────────────────────────
# POST /oauth/register is unauthenticated (RFC 7591), so a per-IP sliding
# window is the only thing keeping an attacker from flooding the client table.

DCR_RATE_LIMIT = int(os.getenv("MCP_DCR_RATE_LIMIT", "5"))
DCR_RATE_WINDOW_S = int(os.getenv("MCP_DCR_RATE_WINDOW", "600"))

_DCR_LOCK = threading.Lock()
_DCR_HITS: dict[str, deque] = {}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _dcr_rate_limited(ip: str) -> bool:
    """Record one DCR attempt for `ip`; True when over the sliding-window limit."""
    now_ts = time.time()
    with _DCR_LOCK:
        hits = _DCR_HITS.setdefault(ip, deque())
        while hits and hits[0] <= now_ts - DCR_RATE_WINDOW_S:
            hits.popleft()
        if len(hits) >= DCR_RATE_LIMIT:
            return True
        hits.append(now_ts)
        return False


def reset_dcr_rate_limit() -> None:
    """Clear the in-memory DCR rate limiter (test hook)."""
    with _DCR_LOCK:
        _DCR_HITS.clear()


async def protected_resource_metadata(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    return JSONResponse(
        {
            "resource": settings.mcp_url,
            "authorization_servers": [settings.public_base_url.rstrip("/")],
            "scopes_supported": list(settings.scopes),
            "bearer_methods_supported": ["header"],
            "resource_documentation": f"{settings.public_base_url.rstrip('/')}/mcp-docs",
        }
    )


async def authorization_server_metadata(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    base = settings.public_base_url.rstrip("/")
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "scopes_supported": list(settings.scopes),
        }
    )


async def register_client(request: Request) -> JSONResponse:
    """RFC 7591 dynamic client registration (public clients, PKCE only)."""
    settings: Settings = request.app.state.settings
    # Unauthenticated endpoint: throttle per client IP before touching the DB.
    ip = _client_ip(request)
    if _dcr_rate_limited(ip):
        logger.warning("oauth: DCR rate limited for ip=%s", ip[:64])
        return _err("rate_limited", "too many registrations from this address, try again later", 429)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _err("invalid_client_metadata", "body must be JSON")
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _err("invalid_redirect_uri", "redirect_uris is required")
    patterns = _redirect_patterns(settings)
    from urllib.parse import urlparse

    for uri in redirect_uris:
        if not isinstance(uri, str) or not uri.startswith("https://"):
            return _err("invalid_redirect_uri", "redirect URIs must be absolute https URLs")
        host = (urlparse(uri).hostname or "").lower()
        if host in _ALLOWED_REDIRECT_HOSTS:
            continue
        if not any(uri == p or (p.endswith("*") and uri.startswith(p[:-1])) for p in patterns):
            return _err("invalid_redirect_uri", f"redirect URI not allowed: {uri}")
    try:
        client = store.register_client(str(body.get("client_name") or "")[:120], redirect_uris)
    except store.OAuthError as exc:
        return _err(exc.code, exc.description, exc.status)
    return JSONResponse(
        {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        status_code=201,
    )


async def authorize(request: Request) -> RedirectResponse:
    """Validate the authorization request and hand the user to the consent page."""
    settings: Settings = request.app.state.settings
    params = request.query_params
    client_id = params.get("client_id", "")
    redirect_uri = params.get("redirect_uri", "")
    challenge = params.get("code_challenge", "")
    method = params.get("code_challenge_method", "")
    state = params.get("state")
    scope = params.get("scope", "sightline:read")

    client = store.get_client(client_id)
    static = _static_client(settings)
    is_static = client is None and static is not None and client_id == static["client_id"]
    if client is None and not is_static:
        logger.warning("oauth: unknown client_id=%r", client_id[:40])
        return _err("invalid_client", "unknown client_id", 400)
    if is_static:
        if not _static_redirect_ok(redirect_uri, static):
            from urllib.parse import urlparse

            logger.warning(
                "oauth: static client redirect rejected (host=%s)",
                (urlparse(redirect_uri).hostname or "")[:80],
            )
            return _err("invalid_redirect_uri", "redirect_uri is not allowed for this client")
    elif not store.redirect_allowed(client, redirect_uri, _redirect_patterns(settings)):
        from urllib.parse import urlparse

        logger.warning(
            "oauth: redirect rejected for client=%s host=%s",
            client_id[:30],
            (urlparse(redirect_uri).hostname or "")[:80],
        )
        return _err("invalid_redirect_uri", "redirect_uri is not registered")
    if not challenge or method != "S256":
        return _redirect_with_error(redirect_uri, "invalid_request", "PKCE S256 is required", state)

    requested = [s for s in scope.split() if s]
    allowed = [s for s in requested if s in settings.scopes]
    if not allowed:
        return _redirect_with_error(redirect_uri, "invalid_scope", "no supported scopes", state)

    request_id = store.create_request(client_id, redirect_uri, allowed, challenge, state)
    consent_url = f"{settings.consent_url}?{urlencode({'req': request_id})}"
    return RedirectResponse(consent_url, status_code=302)


def _redirect_with_error(redirect_uri: str, error: str, description: str, state: str | None):
    sep = "&" if "?" in redirect_uri else "?"
    query = {"error": error, "error_description": description}
    if state:
        query["state"] = state
    return RedirectResponse(f"{redirect_uri}{sep}{urlencode(query)}", status_code=302)


async def token(request: Request) -> JSONResponse:
    """Token endpoint: authorization_code + refresh_token grants."""
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        form = {}
    grant_type = str(form.get("grant_type", ""))
    client_id = str(form.get("client_id", ""))
    settings: Settings = request.app.state.settings

    # Static (pre-registered) client authenticates with its secret, which may
    # arrive as client_secret_post or HTTP Basic (client_secret_basic).
    if settings.static_client_secret and client_id == settings.static_client_id:
        secret = str(form.get("client_secret", ""))
        if not secret:
            auth = request.headers.get("Authorization", "")
            if auth.lower().startswith("basic "):
                import base64

                try:
                    raw = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8", "replace")
                    basic_id, _, basic_secret = raw.partition(":")
                    client_id = client_id or basic_id
                    secret = basic_secret
                except Exception:  # noqa: BLE001
                    secret = ""
        if not _static_secret_ok(settings, secret):
            logger.warning("oauth: static client secret rejected for %r", client_id[:30])
            return _err("invalid_client", "invalid client credentials", 401)
    try:
        if grant_type == "authorization_code":
            pair = store.exchange_code(
                code=str(form.get("code", "")),
                client_id=client_id,
                redirect_uri=str(form.get("redirect_uri", "")),
                code_verifier=str(form.get("code_verifier", "")),
            )
        elif grant_type == "refresh_token":
            pair = store.refresh(str(form.get("refresh_token", "")), client_id)
        else:
            return _err("unsupported_grant_type", grant_type or "missing grant_type")
    except store.OAuthError as exc:
        return _err(exc.code, exc.description, exc.status)
    return JSONResponse(
        {
            "access_token": pair.access_token,
            "token_type": "Bearer",
            "expires_in": pair.expires_in,
            "refresh_token": pair.refresh_token,
            "scope": pair.scopes,
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


async def revoke(request: Request) -> JSONResponse:
    """RFC 7009 revocation. Unknown tokens return 200 (no oracle)."""
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        form = {}
    store.revoke(str(form.get("token", "")))
    return JSONResponse({}, headers={"Cache-Control": "no-store"})


def _require_bearer(request: Request) -> store.AuthContext | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    return store.verify_access_token(header[7:].strip())


def bearer_challenge(settings: Settings) -> dict:
    return {
        "WWW-Authenticate": (
            f'Bearer resource_metadata="{settings.resource_metadata_url}", scope="{" ".join(settings.scopes)}"'
        )
    }


def oauth_routes() -> list[Route]:
    return [
        Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", authorization_server_metadata, methods=["GET"]),
        Route("/oauth/register", register_client, methods=["POST"]),
        Route("/oauth/authorize", authorize, methods=["GET"]),
        Route("/oauth/token", token, methods=["POST"]),
        Route("/oauth/revoke", revoke, methods=["POST"]),
    ]


def dumps_error(error: str, description: str = "") -> str:
    return json.dumps({"error": error, "error_description": description})
