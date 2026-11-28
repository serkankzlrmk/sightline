"""
blueprints/credentials_bp.py — /api/credentials/* (BYOK key management).

Phase 1 of the BYOK roadmap (docs/BYOK_ROADMAP_TR.md). Registered users can
store their own LLM API key (OpenRouter / OpenAI / Gemini). Keys are validated
against the provider before being stored AES-256-GCM encrypted; they are never
returned by any endpoint and never logged.
"""

import logging
import time

from flask import Blueprint, jsonify, request

from agent import credentials as creds
from auth import current_uid, require_auth
from blueprints.helpers import log_event

logger = logging.getLogger(__name__)

credentials_bp = Blueprint("credentials_bp", __name__)

# Re-authenticate the stored key if it has not been checked this long (seconds).
_RECHECK_INTERVAL = 24 * 3600


def _row_info(row):
    """Public (key-free) view of a stored credential row."""
    return {
        "provider": row["provider"],
        "provider_label": creds.PROVIDERS.get(row["provider"], {}).get("label", row["provider"]),
        "key_last4": row["key_last4"],
        "created_at": row["created_at"],
        "last_validated_at": row["last_validated_at"],
    }


@credentials_bp.route("/api/credentials", methods=["GET"])
@require_auth
def api_get_credentials():
    uid = current_uid()
    row = creds.get_user_credential_row(uid)
    return jsonify(
        {
            "credential": _row_info(row) if row is not None else None,
            "providers": {key: {"label": spec["label"]} for key, spec in creds.PROVIDERS.items()},
        }
    )


@credentials_bp.route("/api/credentials", methods=["POST"])
@require_auth
def api_set_credential():
    uid = current_uid()
    data = request.get_json(silent=True) or {}
    provider = (data.get("provider") or "").strip().lower()
    api_key = (data.get("api_key") or "").strip()

    if not provider or not api_key:
        return jsonify({"error": "provider and api_key are required"}), 400
    if len(api_key) > 4096:
        return jsonify({"error": "api_key too long"}), 400
    if provider not in creds.PROVIDERS:
        return jsonify({"error": "Unsupported provider", "supported": sorted(creds.PROVIDERS)}), 400

    try:
        info = creds.set_user_credential(uid, provider, api_key)
    except KeyError as exc:
        # Validation failed: provider rejected the key (invalid_key,
        # rate_limited, network_error, ...) — tell the user which.
        code = str(exc.args[0]) if exc.args else "validation_failed"
        log_event(uid, "credential_add_failed", {"provider": provider, "reason": code})
        return jsonify({"error": f"Key rejected by {creds.PROVIDERS[provider]['label']}", "code": code}), 401
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    log_event(uid, "credential_added", {"provider": provider, "key_last4": info["key_last4"]})
    return jsonify({"credential": {"provider": provider, "key_last4": info["key_last4"]}}), 201


@credentials_bp.route("/api/credentials", methods=["DELETE"])
@require_auth
def api_delete_credential():
    uid = current_uid()
    deleted = creds.delete_user_credential(uid)
    if deleted:
        log_event(uid, "credential_removed", {})
    return jsonify({"deleted": deleted})


@credentials_bp.route("/api/credentials/validate", methods=["POST"])
@require_auth
def api_validate_credential():
    uid = current_uid()
    row = creds.get_user_credential_row(uid)
    if row is None:
        return jsonify({"valid": False, "error": "no_stored_credential"}), 404

    ctx = creds.resolve_credential(uid)
    if ctx is None:
        # Stored but undecryptable (e.g. master key rotated) — user must re-enter.
        return jsonify({"valid": False, "error": "undecryptable"}), 409

    fresh = time.time() - row["last_validated_at"] < _RECHECK_INTERVAL
    if fresh:
        return jsonify({"valid": True, "checked_now": False})

    ok, err = creds.validate_key(ctx.provider, ctx.api_key)
    if ok:
        creds.touch_validated(uid)
        return jsonify({"valid": True, "checked_now": True})
    log_event(uid, "credential_validation_failed", {"provider": ctx.provider, "reason": err})
    return jsonify({"valid": False, "error": err, "checked_now": True})
