"""
mcp_server.settings — environment-driven configuration for the MCP service.

Everything is explicit and overridable so operations never need a code change
(spec §6.1: "configurable via env/config, not hardcoded").
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if raw in ("", "none"):
        return default
    return raw in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_list(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the MCP service."""

    # Public identity
    public_base_url: str = field(default_factory=lambda: os.getenv("SITE_URL", "https://sightlinehumanitarian.com"))
    server_name: str = "Sightline Humanitarian"

    # Transport
    host: str = field(default_factory=lambda: os.getenv("MCP_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("MCP_PORT", 8000))
    path: str = field(default_factory=lambda: os.getenv("MCP_PATH", "/mcp"))
    # Optional pre-registered OAuth client for assistants that cannot perform
    # dynamic client registration (Google Gemini asks the user for a client id
    # and secret instead). Enabling requires the secret env var.
    static_client_id: str = field(default_factory=lambda: os.getenv("MCP_OAUTH_STATIC_CLIENT_ID", "sightline-gemini"))
    static_client_name: str = field(default_factory=lambda: os.getenv("MCP_OAUTH_STATIC_CLIENT_NAME", "Google Gemini"))
    static_client_secret: str = field(default_factory=lambda: os.getenv("MCP_OAUTH_STATIC_CLIENT_SECRET", ""))
    static_redirect_hosts: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            h.strip().lower()
            for h in os.getenv(
                "MCP_OAUTH_STATIC_REDIRECT_HOSTS", "googleusercontent.com,google.com,azure-apim.net"
            ).split(",")
            if h.strip()
        )
    )

    # Plain JSON responses for POSTs instead of SSE. Required for clients that
    # send `Accept: application/json` only (ChatGPT connectors, some SDKs); the
    # MCP SDK's SSE mode rejects those with 406.
    json_response: bool = field(default_factory=lambda: _env_bool("MCP_JSON_RESPONSE", True))

    # Dev mode: allows a static bearer token so MCP Inspector / local clients
    # can exercise tools before OAuth is live. NEVER enable in production.
    dev_mode: bool = field(default_factory=lambda: _env_bool("MCP_DEV_MODE", False))
    dev_token: str = field(default_factory=lambda: os.getenv("MCP_DEV_TOKEN", "dev-token"))
    dev_uid: str = field(default_factory=lambda: os.getenv("MCP_DEV_UID", "dev-user"))

    # Auth/authorization
    resource_metadata_url: str = ""
    authorization_server_url: str = ""
    scopes: tuple[str, ...] = ("sightline:read",)
    # Where the product app hosts the consent screen (user is logged in there).
    consent_url: str = field(default_factory=lambda: os.getenv("MCP_CONSENT_URL", ""))
    # Extra redirect-URI patterns accepted by dynamic client registration.
    oauth_redirect_patterns: list[str] = field(default_factory=lambda: _env_list("MCP_OAUTH_REDIRECT_PATTERNS", ""))

    # Origins allowed to call the HTTP transport (browser-facing guidance).
    allowed_origins: list[str] = field(
        default_factory=lambda: _env_list(
            "MCP_ALLOWED_ORIGINS",
            "https://claude.ai,https://chatgpt.com,https://chat.openai.com",
        )
    )

    # Host headers allowed by the MCP SDK's DNS-rebinding protection. Must
    # include the public domain (or the proxy host) and localhost for tests.
    allowed_hosts: list[str] = field(
        default_factory=lambda: _env_list(
            "MCP_ALLOWED_HOSTS",
            "sightlinehumanitarian.com,www.sightlinehumanitarian.com,"
            "sightline-mcp:8000,localhost:8000,127.0.0.1:8000,testserver,testserver:80,mcp",
        )
    )

    # Response shaping (spec §4: ~6000 tokens per call, truncated + cursor).
    max_response_chars: int = field(default_factory=lambda: _env_int("MCP_MAX_RESPONSE_CHARS", 24_000))
    max_snippet_chars: int = field(default_factory=lambda: _env_int("MCP_MAX_SNIPPET_CHARS", 400))

    # Read-only data locations (mounted read-only in the container). Instance-time
    # env reads so per-test/per-deployment overrides actually apply.
    corpus_db_path: str = field(
        default_factory=lambda: os.getenv("MCP_CORPUS_DB_PATH", os.getenv("DB_PATH", "reliefweb.db"))
    )
    indicators_db_path: str = field(
        default_factory=lambda: os.getenv("MCP_INDICATORS_DB_PATH", os.getenv("INDICATORS_DB_PATH", "indicators.db"))
    )
    output_dir: str = field(default_factory=lambda: os.getenv("MCP_OUTPUT_DIR", "output"))

    # MCP-owned state (never evidence): OAuth tokens/codes and usage/audit.
    # Deliberately NOT read through the product config — this service must boot
    # even when the product's production guards would abort config import.
    oauth_db_path: str = field(default_factory=lambda: os.getenv("MCP_OAUTH_DB_PATH", "mcp_oauth.db"))
    events_db_path: str = field(default_factory=lambda: os.getenv("MCP_EVENTS_DB_PATH", "mcp_events.db"))

    def __post_init__(self) -> None:
        base = self.public_base_url.rstrip("/")
        # Well-known URLs are derived, never hand-typed (spec §3).
        object.__setattr__(self, "resource_metadata_url", f"{base}/.well-known/oauth-protected-resource")
        object.__setattr__(self, "authorization_server_url", f"{base}/.well-known/oauth-authorization-server")
        if not self.consent_url:
            # The consent screen lives in the product app, where the user is
            # already signed in (Firebase). MCP_CONSENT_URL can override it.
            object.__setattr__(self, "consent_url", f"{base}/app/consent")
        if self.dev_mode and (not self.dev_token or self.dev_token == "dev-token"):  # noqa: S105 — comparing against the well-known default, not a secret
            # Fail closed: dev mode accepts bearer tokens, so booting with the
            # well-known default would hand every caller a valid credential.
            raise ValueError(
                "MCP_DEV_MODE=1 requires an explicit non-default MCP_DEV_TOKEN "
                "(the default 'dev-token' is refused at startup)."
            )

    @property
    def mcp_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}{self.path}"

    def ensure_data_paths(self) -> list[str]:
        """Warn (not fail) about missing data files — a fresh checkout has none."""
        missing = [str(p) for p in (Path(self.corpus_db_path), Path(self.indicators_db_path)) if not Path(p).exists()]
        return missing
