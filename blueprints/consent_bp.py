"""
blueprints/consent_bp.py — the OAuth consent screen for the public MCP server.

Why this lives in the product app: the user is already signed in here (Firebase
ID token in localStorage / Authorization header), so consent is a one-click
decision instead of a second login. The MCP service never handles credentials —
it only mints codes from an approved request (see mcp_server/oauth_store.py).

Routes:
    GET  /app/consent            consent page (server-rendered, reads ?req=)
    POST /api/oauth/consent      {req, decision} -> {redirect_url}
    GET  /api/oauth/connections  the user's active MCP connections
    POST /api/oauth/disconnect   {client_id} -> revoke that client's tokens
"""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, make_response, render_template, request

from auth import current_uid, require_auth

logger = logging.getLogger(__name__)

consent_bp = Blueprint("consent", __name__)


def _store():
    """Lazy import so the product app runs even when MCP deps are absent."""
    from mcp_server import oauth_store as store

    return store


@consent_bp.route("/app/consent", methods=["GET"])
def consent_page():
    """Render the consent screen for an MCP authorization request.

    The response is never cached: an assistant may open this page repeatedly and
    a stale copy (e.g. the old inline-script version) would show dead buttons.
    """
    req_id = request.args.get("req", "")
    store = _store()
    auth_request = store.get_request(req_id) if req_id else None
    if not auth_request:
        response = make_response(
            render_template(
                "consent.html",
                valid=False,
                client_name="",
                scopes=[],
                req_id="",
                message="This authorization request has expired. Please start the connection again from your AI assistant.",
            ),
            400,
        )
        response.headers["Cache-Control"] = "no-store"
        return response
    client = store.get_client(auth_request["client_id"])
    response = make_response(
        render_template(
            "consent.html",
            valid=True,
            client_name=(client.client_name if client else "an AI assistant"),
            scopes=auth_request["scopes"].split(),
            req_id=req_id,
            message="",
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@consent_bp.route("/api/oauth/consent", methods=["POST"])
@require_auth
def api_oauth_consent():
    """Approve or deny a pending authorization request for the signed-in user."""
    uid = current_uid()
    body = request.get_json(silent=True) or {}
    req_id = str(body.get("req") or "")
    decision = str(body.get("decision") or "").lower()
    store = _store()

    auth_request = store.get_request(req_id)
    if not auth_request:
        return jsonify({"error": "request_expired"}), 400
    if decision not in ("allow", "deny"):
        return jsonify({"error": "invalid_decision"}), 400

    redirect_uri = auth_request["redirect_uri"]
    state = auth_request.get("state")
    sep = "&" if "?" in redirect_uri else "?"

    if decision == "deny":
        from urllib.parse import urlencode

        query = {"error": "access_denied"}
        if state:
            query["state"] = state
        return jsonify({"redirect_url": f"{redirect_uri}{sep}{urlencode(query)}"})

    # Mirror the product role onto the MCP tier so an admin/premium user is not
    # metered like a free account. Tokens carry no role, so this is the moment
    # where the role is trusted (the user is signed in here).
    try:
        import os

        from auth import current_role
        from mcp_server import quota as mcp_quota

        mcp_quota.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
        role = (current_role() or "free").strip().lower()
        mapped = {"admin": "admin", "premium": "premium", "verified_org": "verified_org"}.get(role)
        if mapped and mcp_quota.user_tier(uid) != mapped:
            mcp_quota.set_user_tier(uid, mapped)
            logger.info("MCP tier %s recorded for uid=%s (role=%s)", mapped, uid, role)
    except Exception as exc:  # noqa: BLE001 — tier mirroring must not block consent
        logger.warning("could not record MCP tier for uid=%s: %s", uid, exc)

    code = store.mint_code(req_id, uid=uid)
    from urllib.parse import urlencode

    query = {"code": code}
    if state:
        query["state"] = state
    logger.info("MCP consent granted by uid=%s for client=%s", uid, auth_request["client_id"])
    return jsonify({"redirect_url": f"{redirect_uri}{sep}{urlencode(query)}"})


@consent_bp.route("/api/oauth/connections", methods=["GET"])
@require_auth
def api_oauth_connections():
    return jsonify({"connections": _store().list_user_connections(current_uid())})


@consent_bp.route("/api/oauth/disconnect", methods=["POST"])
@require_auth
def api_oauth_disconnect():
    body = request.get_json(silent=True) or {}
    client_id = str(body.get("client_id") or "")
    if not client_id:
        return jsonify({"error": "client_id required"}), 400
    revoked = _store().revoke_user_client(current_uid(), client_id)
    logger.info("MCP connection revoked by uid=%s client=%s (%d tokens)", current_uid(), client_id, revoked)
    return jsonify({"ok": True, "revoked": revoked})
