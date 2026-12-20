"""
blueprints/keys_bp.py — per-user API keys for programmatic MCP access.

The user signs in with their normal Sightline account, creates a key once
(plaintext shown once), and points a CLI/agent at /mcp with
`Authorization: Bearer sk_sl_...`. OAuth remains the path for Claude/ChatGPT
connectors; keys cover scripts and non-browser clients.

Routes:
    GET    /api/keys           list keys (prefix only, never the secret)
    POST   /api/keys           create a key  -> {"key": "sk_sl_...", ...} once
    DELETE /api/keys/<id>      revoke
    GET    /api/keys/scopes    available scopes (for the settings UI)
"""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from auth import current_uid, require_auth

logger = logging.getLogger(__name__)
keys_bp = Blueprint("keys", __name__)


@keys_bp.after_request
def prevent_key_response_caching(response):
    """Key creation responses include a one-time secret; never cache them."""
    response.headers["Cache-Control"] = "no-store"
    return response


def _store():
    from mcp_server import api_keys

    return api_keys


@keys_bp.route("/api/keys", methods=["GET"])
@require_auth
def list_keys():
    return jsonify({"keys": _store().list_keys(current_uid())})


@keys_bp.route("/api/keys", methods=["POST"])
@require_auth
def create_key():
    body = request.get_json(silent=True) or {}
    label = str(body.get("label") or "")[:80]
    scopes = body.get("scopes")
    try:
        issued = _store().issue_key(current_uid(), label=label, scopes=scopes)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    logger.info("API key created by uid=%s id=%s", current_uid(), issued.key_id)
    return (
        jsonify(
            {
                "key": issued.key,  # shown once; not stored in plaintext
                "id": issued.key_id,
                "prefix": issued.prefix,
                "scopes": list(issued.scopes),
                "usage": {
                    "endpoint": "/mcp",
                    "header": "Authorization: Bearer <key>",
                    "note": "Store this key now — it cannot be shown again.",
                },
            }
        ),
        201,
    )


@keys_bp.route("/api/keys/<int:key_id>", methods=["DELETE"])
@require_auth
def revoke_key(key_id: int):
    ok = _store().revoke_key(current_uid(), key_id)
    if not ok:
        return jsonify({"error": "key not found"}), 404
    logger.info("API key revoked by uid=%s id=%s", current_uid(), key_id)
    return jsonify({"ok": True})


@keys_bp.route("/api/keys/scopes", methods=["GET"])
@require_auth
def list_scopes():
    store = _store()
    # Only offer scopes a user may actually hold; reserved scopes
    # (sightline:write) are never issuable.
    return jsonify({"scopes": [{"id": sid, "description": store.SCOPES[sid]} for sid in sorted(store.ISSUABLE_SCOPES)]})
