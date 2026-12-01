#!/usr/bin/env python
"""
scripts/mcp_e2e_smoke.py — end-to-end OAuth + MCP check against running services.

Drives the real browserless flow:

  1. dynamic client registration            (MCP service)
  2. /oauth/authorize                       (MCP service -> product consent URL)
  3. consent approval                       (product app, dev-auth in local runs)
  4. authorization code + PKCE verification (MCP service /oauth/token)
  5. authenticated tools/list               (MCP service /mcp)
  6. refresh rotation + revocation          (MCP service)

Usage (local):
    # terminal 1 — product app with dev auth (loopback only)
    SERVER_HOST=127.0.0.1 DESKTOP_MODE=true SERVER_DEBUG=true \
      MCP_OAUTH_DB_PATH=/tmp/mcp_oauth.db .venv/bin/python server.py
    # terminal 2 — MCP service pointing at the same OAuth DB
    SITE_URL=http://127.0.0.1:8000 MCP_CONSENT_URL=http://127.0.0.1:5001/app/consent \
      MCP_OAUTH_DB_PATH=/tmp/mcp_oauth.db uvicorn --factory mcp_server.app:create_app --port 8000
    # terminal 3
    .venv/bin/python scripts/mcp_e2e_smoke.py

Exit code 0 means every step passed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import secrets
import sys
from urllib.parse import parse_qs, urlparse

import httpx

CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def sse_json(text: str) -> dict:
    for line in text.splitlines():
        if line.startswith("data: "):
            import json

            return json.loads(line[6:])
    import json

    return json.loads(text)


def step(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'✓' if ok else '✗'} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        sys.exit(1)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--mcp", default="http://127.0.0.1:8000", help="MCP service base URL")
    p.add_argument("--app", default="http://127.0.0.1:5001", help="product app base URL")
    p.add_argument("--api-key", default="", help="verify API-key auth instead of the OAuth flow")
    args = p.parse_args()

    if args.api_key:
        with httpx.Client(timeout=30) as c:
            anon = c.post(
                f"{args.mcp}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers=MCP_HEADERS,
            )
            step(
                "unauthenticated rejected",
                anon.status_code == 401 and "resource_metadata=" in anon.headers.get("www-authenticate", ""),
            )
            authed = c.post(
                f"{args.mcp}/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={**MCP_HEADERS, "Authorization": f"Bearer {args.api_key}"},
            )
            step("api key accepted", authed.status_code == 200, authed.text[:80])
            names = [t["name"] for t in sse_json(authed.text)["result"]["tools"]]
            step("tools/list", "search_evidence" in names, ", ".join(names[:6]))
        print("\nAPI-key smoke passed.")
        return 0

    with httpx.Client(timeout=30) as c:
        # 0. liveness
        h = c.get(f"{args.mcp}/healthz")
        step("healthz", h.status_code == 200, h.text[:60])
        a = c.get(f"{args.app}/api/health")
        # Locally the app runs without LLM keys, so health is 503 "degraded" —
        # that is expected; we only need the app to be answering.
        step(
            "product health",
            a.status_code in (200, 503) and a.json().get("status") in ("ok", "degraded"),
            a.json().get("status", ""),
        )

        # 0b. discovery documents
        md = c.get(f"{args.mcp}/.well-known/oauth-authorization-server").json()
        step("AS metadata", md["code_challenge_methods_supported"] == ["S256"])

        # 1. dynamic registration
        reg = c.post(
            f"{args.mcp}/oauth/register",
            json={"client_name": "Sightline Smoke", "redirect_uris": [CLAUDE_CB]},
        )
        step("dynamic client registration", reg.status_code == 201, reg.text[:80])
        client_id = reg.json()["client_id"]

        # 2. authorization request (PKCE S256)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        auth = c.get(
            f"{args.mcp}/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": CLAUDE_CB,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "smoke-state",
                "scope": "sightline:read",
            },
            follow_redirects=False,
        )
        step("authorize redirect", auth.status_code == 302, auth.headers.get("location", "")[:80])
        consent_url = auth.headers["location"]
        req_id = parse_qs(urlparse(consent_url).query)["req"][0]

        # 3. consent page + approval (dev auth: loopback bypass signs the user in)
        page = c.get(consent_url)
        step("consent page", page.status_code == 200 and "Sightline Smoke" in page.text)
        decide = c.post(f"{args.app}/api/oauth/consent", json={"req": req_id, "decision": "allow"})
        step("consent approval", decide.status_code == 200, decide.text[:80])
        redirect_url = decide.json()["redirect_url"]
        code = parse_qs(urlparse(redirect_url).query)["code"][0]

        # 4. token exchange with PKCE verification
        tok = c.post(
            f"{args.mcp}/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": CLAUDE_CB,
                "code_verifier": verifier,
            },
        )
        step("token exchange", tok.status_code == 200, tok.text[:80])
        tokens = tok.json()
        step("access token issued", bool(tokens.get("access_token")))

        # 5. authenticated MCP call
        init = c.post(
            f"{args.mcp}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "0"},
                },
            },
            headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"},
        )
        step("authenticated initialize", init.status_code == 200, init.text[:60])
        tools = c.post(
            f"{args.mcp}/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"},
        )
        names = [t["name"] for t in sse_json(tools.text)["result"]["tools"]]
        step("tools/list", "get_quota_status" in names, ", ".join(names))

        # 5b. unauthenticated call is rejected with a metadata challenge
        anon = c.post(
            f"{args.mcp}/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            headers=MCP_HEADERS,
        )
        step(
            "unauthenticated rejected",
            anon.status_code == 401 and "resource_metadata=" in anon.headers.get("www-authenticate", ""),
        )

        # 6. refresh rotation
        ref = c.post(
            f"{args.mcp}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
            },
        )
        step("refresh rotation", ref.status_code == 200, ref.text[:60])
        new_pair = ref.json()
        reused = c.post(
            f"{args.mcp}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
            },
        )
        step("old refresh rejected", reused.status_code == 400)

        # 7. revocation is immediate
        rev = c.post(f"{args.mcp}/oauth/revoke", data={"token": new_pair["access_token"]})
        step("revocation endpoint", rev.status_code == 200)
        after = c.post(
            f"{args.mcp}/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {new_pair['access_token']}"},
        )
        step("revoked token rejected", after.status_code == 401)

    print("\nAll OAuth + MCP smoke steps passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
